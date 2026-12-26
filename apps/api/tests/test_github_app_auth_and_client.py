"""Offline unit tests for GitHub App RS256 auth, token caching, and typed REST client."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from pydantic import ValidationError

from repomedic.core.config import AppSettings
from repomedic.modules.github import (
    GITHUB_ACCEPT_HEADER,
    GITHUB_API_VERSION,
    GITHUB_USER_AGENT,
    FakeGitHubClient,
    GitHubAPIError,
    GitHubAuthError,
    GitHubBranchRef,
    GitHubCheckRun,
    GitHubClient,
    GitHubCommit,
    GitHubConfigurationError,
    GitHubConflictError,
    GitHubNotFoundError,
    GitHubPullRequest,
    GitHubRateLimitError,
    GitHubTreeEntry,
    HttpxGitHubClient,
    InstallationToken,
    InstallationTokenManager,
    build_github_client,
    generate_app_jwt,
    load_github_app_private_key,
    redact_secret,
)
from repomedic.modules.indexing.snapshot_store import InvalidCommitShaError

_SHA_1 = "1" * 40
_SHA_2 = "2" * 40
_SHA_3 = "a" * 40
_SHA_4 = "b" * 40


def _assert_conforms_to_protocol(client: GitHubClient) -> GitHubClient:
    return client


@pytest.fixture(scope="module")
def rsa_keypair_pem() -> tuple[str, str]:
    """Generate an ephemeral RSA-2048 key pair purely in memory for offline tests."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return private_pem, public_pem


@pytest.fixture(scope="module")
def ec_private_key_pem() -> str:
    """Generate an ephemeral non-RSA EC private key for negative validation tests."""
    ec_key = ec.generate_private_key(ec.SECP256R1())
    return ec_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def _make_manager(
    private_pem: str,
    handler: Any,
    *,
    now_ref: list[datetime] | None = None,
    refresh_margin_seconds: int = 120,
    client: httpx.AsyncClient | None = None,
) -> InstallationTokenManager:
    clock_ref = now_ref or [datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)]
    return InstallationTokenManager(
        app_id=424242,
        private_key_pem=private_pem,
        refresh_margin_seconds=refresh_margin_seconds,
        clock=lambda: clock_ref[0],
        transport=httpx.MockTransport(handler) if client is None else None,
        client=client,
    )


def _assert_standard_headers(request: httpx.Request, *, expected_token: str) -> None:
    assert request.headers["Accept"] == GITHUB_ACCEPT_HEADER
    assert request.headers["X-GitHub-Api-Version"] == GITHUB_API_VERSION
    assert request.headers["User-Agent"] == GITHUB_USER_AGENT
    assert request.headers["Authorization"] == f"Bearer {expected_token}"


def test_generate_app_jwt_rs256_claims_and_verification(
    rsa_keypair_pem: tuple[str, str],
) -> None:
    private_pem, public_pem = rsa_keypair_pem
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    token = generate_app_jwt(12345, private_pem, now=now)

    header = jwt.get_unverified_header(token)
    assert header["alg"] == "RS256"

    decoded = jwt.decode(
        token,
        public_pem,
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    expected_ts = int(now.timestamp())
    assert decoded["iss"] == "12345"
    assert decoded["iat"] == expected_ts - 60
    assert decoded["exp"] == expected_ts + 540
    assert decoded["exp"] <= expected_ts + 540


def test_load_github_app_private_key_env_file_and_precedence(
    rsa_keypair_pem: tuple[str, str],
    tmp_path: Path,
) -> None:
    private_pem, _ = rsa_keypair_pem
    escaped_pem = private_pem.replace("\n", "\\n")

    # Inline PEM with literal \n escapes takes precedence even if path is missing.
    settings_inline = AppSettings(
        github_app_private_key_pem=escaped_pem,
        github_app_private_key_path=str(tmp_path / "does_not_exist.pem"),
    )
    loaded_inline = load_github_app_private_key(settings_inline)
    assert "BEGIN PRIVATE KEY" in loaded_inline
    assert "\\n" not in loaded_inline

    # File fallback when inline PEM is absent or blank.
    key_file = tmp_path / "app.pem"
    key_file.write_text(private_pem, encoding="utf-8", newline="\n")
    settings_file = AppSettings(
        github_app_private_key_pem="   ",
        github_app_private_key_path=str(key_file),
    )
    loaded_file = load_github_app_private_key(settings_file)
    assert loaded_file == private_pem


def test_redact_secret_replaces_longest_first() -> None:
    assert redact_secret("err ghs_abc123 and ghs_abc", "ghs_abc", "ghs_abc123") == (
        "err [REDACTED] and [REDACTED]"
    )


async def test_token_manager_caching_proactive_refresh_coalescing_and_redaction(
    rsa_keypair_pem: tuple[str, str],
) -> None:
    private_pem, public_pem = rsa_keypair_pem
    now_ref = [datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)]
    mint_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal mint_calls
        mint_calls += 1
        assert request.method == "POST"
        assert request.url.path == "/app/installations/99/access_tokens"
        auth_header = request.headers["Authorization"]
        assert auth_header.startswith("Bearer ")
        decoded = jwt.decode(
            auth_header.removeprefix("Bearer "),
            public_pem,
            algorithms=["RS256"],
            options={"verify_exp": False, "verify_iat": False},
        )
        assert decoded["iss"] == "424242"
        await asyncio.sleep(0)
        expires = now_ref[0] + timedelta(minutes=10)
        return httpx.Response(
            201,
            json={
                "token": f"ghs_secret_token_{mint_calls}",
                "expires_at": expires.isoformat().replace("+00:00", "Z"),
                "permissions": {"contents": "write", "pull_requests": "write"},
            },
        )

    manager = _make_manager(private_pem, handler, now_ref=now_ref, refresh_margin_seconds=120)
    try:
        # Concurrent calls coalesce to a single HTTP mint.
        results = await asyncio.gather(*(manager.get_token(99) for _ in range(5)))
        assert mint_calls == 1
        assert {item.token for item in results} == {"ghs_secret_token_1"}
        assert "ghs_secret_token_1" not in repr(results[0])
        assert "ghs_secret_token_1" not in str(results[0])
        assert "[REDACTED]" in repr(results[0])
        assert results[0].expires_at.tzinfo == UTC

        # Cache hit before refresh margin.
        now_ref[0] = now_ref[0] + timedelta(minutes=7, seconds=59)
        cached = await manager.get_token(99)
        assert cached.token == "ghs_secret_token_1"
        assert mint_calls == 1

        # Inside refresh margin (exactly 120s remaining) triggers proactive refresh.
        now_ref[0] = now_ref[0] + timedelta(seconds=1)
        refreshed = await manager.get_token(99)
        assert refreshed.token == "ghs_secret_token_2"
        assert mint_calls == 2

        # Explicit invalidate forces fresh mint on next call.
        await manager.invalidate(99)
        after_invalidate = await manager.get_token(99)
        assert after_invalidate.token == "ghs_secret_token_3"
        assert mint_calls == 3
    finally:
        await manager.aclose()


async def test_httpx_github_client_all_methods_happy_path(
    rsa_keypair_pem: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair_pem
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    seen_requests: list[tuple[str, str, dict[str, str], Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app/installations/7/access_tokens":
            return httpx.Response(
                201,
                json={
                    "token": "ghs_happy_token",
                    "expires_at": (now + timedelta(hours=1)).isoformat(),
                },
            )

        _assert_standard_headers(request, expected_token="ghs_happy_token")
        parsed_url = urlsplit(str(request.url))
        query = {k: v[0] for k, v in parse_qs(parsed_url.query).items()}
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen_requests.append((request.method, parsed_url.path, query, body))

        if request.method == "GET" and parsed_url.path == "/repos/octo/demo/branches/feat%2Ffix":
            return httpx.Response(200, json={"name": "feat/fix", "commit": {"sha": _SHA_1.upper()}})
        if request.method == "GET" and parsed_url.path == f"/repos/octo/demo/git/commits/{_SHA_1}":
            return httpx.Response(
                200,
                json={
                    "sha": _SHA_1,
                    "tree": {"sha": _SHA_2},
                    "message": "base commit",
                    "parents": [],
                },
            )
        if request.method == "POST" and parsed_url.path == "/repos/octo/demo/git/blobs":
            return httpx.Response(201, json={"sha": _SHA_3})
        if request.method == "POST" and parsed_url.path == "/repos/octo/demo/git/trees":
            assert body == {
                "base_tree": _SHA_2,
                "tree": [
                    {"path": "pkg/mod.py", "mode": "100644", "type": "blob", "sha": _SHA_3},
                    {"path": "pkg/old.py", "mode": "100644", "type": "blob", "sha": None},
                ],
            }
            return httpx.Response(201, json={"sha": _SHA_4})
        if request.method == "POST" and parsed_url.path == "/repos/octo/demo/git/commits":
            return httpx.Response(
                201,
                json={
                    "sha": _SHA_4,
                    "tree": {"sha": _SHA_4},
                    "message": "fix bug",
                    "parents": [{"sha": _SHA_1}],
                },
            )
        if (
            request.method == "GET"
            and parsed_url.path == "/repos/octo/demo/git/ref/heads/repomedic/issue-1"
        ):
            return httpx.Response(
                200,
                json={"ref": "refs/heads/repomedic/issue-1", "object": {"sha": _SHA_4}},
            )
        if request.method == "POST" and parsed_url.path == "/repos/octo/demo/git/refs":
            return httpx.Response(
                201,
                json={"ref": "refs/heads/repomedic/issue-1", "object": {"sha": _SHA_4}},
            )
        if (
            request.method == "PATCH"
            and parsed_url.path == "/repos/octo/demo/git/refs/heads/repomedic/issue-1"
        ):
            return httpx.Response(
                200,
                json={"ref": "refs/heads/repomedic/issue-1", "object": {"sha": _SHA_3}},
            )
        if request.method == "POST" and parsed_url.path == "/repos/octo/demo/pulls":
            return httpx.Response(
                201,
                json={
                    "number": 12,
                    "url": "https://api.github.com/repos/octo/demo/pulls/12",
                    "html_url": "https://github.com/octo/demo/pull/12",
                    "state": "open",
                    "merged": False,
                    "head": {"ref": "repomedic/issue-1", "sha": _SHA_4},
                    "base": {"ref": "main"},
                    "title": "Fix bug #1",
                    "draft": True,
                },
            )
        if request.method == "GET" and parsed_url.path == "/repos/octo/demo/pulls":
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 12,
                        "url": "https://api.github.com/repos/octo/demo/pulls/12",
                        "html_url": "https://github.com/octo/demo/pull/12",
                        "state": "open",
                        "merged_at": None,
                        "head": {"ref": "repomedic/issue-1", "sha": _SHA_4},
                        "base": {"ref": "main"},
                        "title": "Fix bug #1",
                        "draft": False,
                    }
                ],
            )
        if request.method == "GET" and parsed_url.path == "/repos/octo/demo/pulls/12":
            return httpx.Response(
                200,
                json={
                    "number": 12,
                    "url": "https://api.github.com/repos/octo/demo/pulls/12",
                    "html_url": "https://github.com/octo/demo/pull/12",
                    "state": "closed",
                    "merged": True,
                    "head": {"ref": "repomedic/issue-1", "sha": _SHA_4},
                    "base": {"ref": "main"},
                    "title": "Fix bug #1",
                    "draft": False,
                },
            )
        if (
            request.method == "GET"
            and parsed_url.path == f"/repos/octo/demo/commits/{_SHA_4}/check-runs"
        ):
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 501,
                            "name": "pytest",
                            "status": "completed",
                            "conclusion": "success",
                            "html_url": "https://github.com/octo/demo/runs/501",
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    manager = _make_manager(private_pem, handler, now_ref=[now])
    client = _assert_conforms_to_protocol(
        HttpxGitHubClient(
            token_manager=manager,
            transport=httpx.MockTransport(handler),
            owns_token_manager=True,
        )
    )
    assert isinstance(client, HttpxGitHubClient)
    try:
        tok = await client.get_installation_token(7)
        assert isinstance(tok, InstallationToken)
        assert (
            await client.get_branch_head_sha(
                installation_id=7, owner="octo", repo="demo", branch="feat/fix"
            )
            == _SHA_1
        )
        commit = await client.get_commit(
            installation_id=7, owner="octo", repo="demo", commit_sha=_SHA_1.upper()
        )
        assert commit == GitHubCommit(sha=_SHA_1, tree_sha=_SHA_2, message="base commit")

        blob_sha = await client.create_blob(
            installation_id=7, owner="octo", repo="demo", content="print('hi')\n"
        )
        assert blob_sha == _SHA_3

        tree_sha = await client.create_tree(
            installation_id=7,
            owner="octo",
            repo="demo",
            base_tree_sha=_SHA_2,
            entries=[
                GitHubTreeEntry(path="pkg/mod.py", sha=blob_sha),
                GitHubTreeEntry(path="pkg/old.py", sha=None),
            ],
        )
        assert tree_sha == _SHA_4

        new_commit = await client.create_commit(
            installation_id=7,
            owner="octo",
            repo="demo",
            message="fix bug",
            tree_sha=tree_sha,
            parent_shas=[_SHA_1],
        )
        assert new_commit.parents == (_SHA_1,)

        ref = await client.get_ref(
            installation_id=7, owner="octo", repo="demo", ref="refs/heads/repomedic/issue-1"
        )
        assert ref == GitHubBranchRef(name="repomedic/issue-1", commit_sha=_SHA_4)

        created_ref = await client.create_ref(
            installation_id=7,
            owner="octo",
            repo="demo",
            ref="heads/repomedic/issue-1",
            sha=_SHA_4,
        )
        assert created_ref.commit_sha == _SHA_4

        updated_ref = await client.update_ref(
            installation_id=7,
            owner="octo",
            repo="demo",
            ref="refs/heads/repomedic/issue-1",
            sha=_SHA_3,
            force=True,
        )
        assert updated_ref.commit_sha == _SHA_3

        pr = await client.create_pull_request(
            installation_id=7,
            owner="octo",
            repo="demo",
            title="Fix bug #1",
            body="evidence body",
            head="repomedic/issue-1",
            base="main",
            draft=True,
        )
        assert pr.draft is True
        assert pr.number == 12

        open_prs = await client.list_open_pull_requests_for_head(
            installation_id=7,
            owner="octo",
            repo="demo",
            head="repomedic/issue-1",
            base="main",
        )
        assert len(open_prs) == 1
        assert open_prs[0].merged is False

        fetched_pr = await client.get_pull_request(
            installation_id=7, owner="octo", repo="demo", pr_number=12
        )
        assert fetched_pr.state == "closed"
        assert fetched_pr.merged is True

        checks = await client.list_check_runs_for_ref(
            installation_id=7, owner="octo", repo="demo", ref=_SHA_4
        )
        assert checks == [
            GitHubCheckRun(
                id=501,
                name="pytest",
                status="completed",
                conclusion="success",
                html_url="https://github.com/octo/demo/runs/501",
            )
        ]

        # Verify query params and JSON bodies for critical calls.
        assert seen_requests[6] == (
            "POST",
            "/repos/octo/demo/git/refs",
            {},
            {"ref": "refs/heads/repomedic/issue-1", "sha": _SHA_4},
        )
        assert seen_requests[7] == (
            "PATCH",
            "/repos/octo/demo/git/refs/heads/repomedic/issue-1",
            {},
            {"sha": _SHA_3, "force": True},
        )
        assert seen_requests[9] == (
            "GET",
            "/repos/octo/demo/pulls",
            {"state": "open", "head": "octo:repomedic/issue-1", "base": "main"},
            None,
        )
    finally:
        await client.aclose()


async def test_fake_github_client_round_trip_and_protocol_conformance() -> None:
    fake = FakeGitHubClient()
    client = _assert_conforms_to_protocol(fake)

    base = fake.seed_branch(owner="octo", repo="demo", branch="main", commit_sha=_SHA_1)
    assert (
        await client.get_branch_head_sha(
            installation_id=1, owner="octo", repo="demo", branch="main"
        )
        == base.sha
    )
    assert (
        await client.get_ref(
            installation_id=1, owner="octo", repo="demo", ref="heads/repomedic/fix-1"
        )
        is None
    )

    blob_sha = await client.create_blob(
        installation_id=1, owner="octo", repo="demo", content="x = 1\n"
    )
    tree_sha = await client.create_tree(
        installation_id=1,
        owner="octo",
        repo="demo",
        base_tree_sha=base.tree_sha,
        entries=[
            GitHubTreeEntry(path="a.py", sha=blob_sha),
            GitHubTreeEntry(path="deleted.py", sha=None),
        ],
    )
    commit = await client.create_commit(
        installation_id=1,
        owner="octo",
        repo="demo",
        message="apply fix",
        tree_sha=tree_sha,
        parent_shas=[base.sha],
    )
    assert commit.parents == (base.sha,)

    created = await client.create_ref(
        installation_id=1,
        owner="octo",
        repo="demo",
        ref="refs/heads/repomedic/fix-1",
        sha=commit.sha,
    )
    assert created.commit_sha == commit.sha
    with pytest.raises(GitHubConflictError):
        await client.create_ref(
            installation_id=1,
            owner="octo",
            repo="demo",
            ref="heads/repomedic/fix-1",
            sha=commit.sha,
        )

    pr = await client.create_pull_request(
        installation_id=1,
        owner="octo",
        repo="demo",
        title="Fix #1",
        body="Evidence",
        head="repomedic/fix-1",
        base="main",
    )
    assert isinstance(pr, GitHubPullRequest)
    assert (
        await client.list_open_pull_requests_for_head(
            installation_id=1,
            owner="octo",
            repo="demo",
            head="octo:repomedic/fix-1",
            base="main",
        )
        == [pr]
    )
    assert await client.get_pull_request(
        installation_id=1, owner="octo", repo="demo", pr_number=pr.number
    ) == pr

    fake.seed_check_runs(
        owner="octo",
        repo="demo",
        ref=commit.sha,
        runs=[GitHubCheckRun(id=1, name="ci", status="completed", conclusion="success")],
    )
    assert len(
        await client.list_check_runs_for_ref(
            installation_id=1, owner="octo", repo="demo", ref=commit.sha
        )
    ) == 1


async def test_build_github_client_factory_and_missing_app_id(
    rsa_keypair_pem: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair_pem
    settings = AppSettings(
        github_app_id=9876,
        github_app_private_key_pem=private_pem.replace("\n", "\\n"),
        github_api_base_url="https://api.github.example/",
    )
    client = build_github_client(settings)
    try:
        assert isinstance(client, HttpxGitHubClient)
        assert "https://api.github.example" in repr(client)
        assert "BEGIN PRIVATE KEY" not in repr(client)
    finally:
        await client.aclose()

    missing_settings = AppSettings(github_app_id=None, github_app_private_key_pem=private_pem)
    with pytest.raises(GitHubConfigurationError):
        build_github_client(missing_settings)


def test_auth_config_validation_and_no_pem_leak(
    rsa_keypair_pem: tuple[str, str],
    ec_private_key_pem: str,
    tmp_path: Path,
) -> None:
    private_pem, _ = rsa_keypair_pem

    for bad_app_id in (0, -5, True):
        with pytest.raises(GitHubConfigurationError):
            generate_app_jwt(bad_app_id, private_pem)

    for bad_ttl in (0, -1, 601):
        with pytest.raises(GitHubConfigurationError):
            generate_app_jwt(123, private_pem, ttl_seconds=bad_ttl)

    sentinel = "SUPER_SECRET_PEM_BODY_12345"
    bad_pem = f"-----BEGIN PRIVATE KEY-----\n{sentinel}\n-----END PRIVATE KEY-----\n"
    with pytest.raises(GitHubConfigurationError) as exc_info:
        generate_app_jwt(123, bad_pem)
    assert sentinel not in str(exc_info.value)

    with pytest.raises(GitHubConfigurationError) as ec_exc:
        load_github_app_private_key(AppSettings(github_app_private_key_pem=ec_private_key_pem))
    assert "BEGIN PRIVATE KEY" not in str(ec_exc.value)

    with pytest.raises(GitHubConfigurationError):
        load_github_app_private_key(
            AppSettings(
                github_app_private_key_pem=None,
                github_app_private_key_path=str(tmp_path / "missing.pem"),
            )
        )

    with pytest.raises(GitHubConfigurationError):
        load_github_app_private_key(
            AppSettings(github_app_private_key_pem=None, github_app_private_key_path=None)
        )


async def test_token_mint_errors_and_jwt_redaction(
    rsa_keypair_pem: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair_pem
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)

    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        echoed_jwt = request.headers["Authorization"].removeprefix("Bearer ")
        return httpx.Response(401, text=f"bad jwt: {echoed_jwt}")

    mgr_401 = _make_manager(private_pem, auth_fail_handler, now_ref=[now])
    try:
        with pytest.raises(GitHubAuthError) as exc_info:
            await mgr_401.get_token(1)
        assert "[REDACTED]" in str(exc_info.value)
        assert "eyJ" not in str(exc_info.value)
    finally:
        await mgr_401.aclose()

    def rate_limit_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "9"}, text="slow down")

    mgr_429 = _make_manager(private_pem, rate_limit_handler, now_ref=[now])
    try:
        with pytest.raises(GitHubRateLimitError) as rl_exc:
            await mgr_429.get_token(1)
        assert rl_exc.value.retry_after_seconds == 9.0
    finally:
        await mgr_429.aclose()

    def transport_fail_handler(request: httpx.Request) -> httpx.Response:
        echoed_jwt = request.headers["Authorization"].removeprefix("Bearer ")
        raise httpx.ConnectError(f"failed with {echoed_jwt}")

    mgr_err = _make_manager(private_pem, transport_fail_handler, now_ref=[now])
    try:
        with pytest.raises(GitHubAPIError) as api_exc:
            await mgr_err.get_token(1)
        assert "[REDACTED]" in str(api_exc.value)
        assert "eyJ" not in str(api_exc.value)
        assert api_exc.value.__cause__ is None
    finally:
        await mgr_err.aclose()


async def test_httpx_client_401_single_refresh_retry_and_persistent_401(
    rsa_keypair_pem: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair_pem
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    mint_count = 0
    api_tokens_seen: list[str] = []

    def mint_handler(request: httpx.Request) -> httpx.Response:
        nonlocal mint_count
        mint_count += 1
        return httpx.Response(
            201,
            json={
                "token": f"ghs_tok_{mint_count}",
                "expires_at": (now + timedelta(hours=1)).isoformat(),
            },
        )

    def api_recover_handler(request: httpx.Request) -> httpx.Response:
        tok = request.headers["Authorization"].removeprefix("Bearer ")
        api_tokens_seen.append(tok)
        if tok == "ghs_tok_1":
            return httpx.Response(401, text=f"expired {tok}")
        return httpx.Response(200, json={"name": "main", "commit": {"sha": _SHA_1}})

    manager = _make_manager(private_pem, mint_handler, now_ref=[now])
    client = HttpxGitHubClient(
        token_manager=manager,
        transport=httpx.MockTransport(api_recover_handler),
        owns_token_manager=True,
    )
    try:
        sha = await client.get_branch_head_sha(
            installation_id=5, owner="octo", repo="demo", branch="main"
        )
        assert sha == _SHA_1
        assert mint_count == 2
        assert api_tokens_seen == ["ghs_tok_1", "ghs_tok_2"]
    finally:
        await client.aclose()

    # Persistent 401 must retry ONLY once (no infinite loop) and redact tokens.
    mint_count_2 = 0
    api_tokens_seen_2: list[str] = []

    def mint_handler_2(request: httpx.Request) -> httpx.Response:
        nonlocal mint_count_2
        mint_count_2 += 1
        return httpx.Response(
            201,
            json={
                "token": f"ghs_bad_{mint_count_2}",
                "expires_at": (now + timedelta(hours=1)).isoformat(),
            },
        )

    def api_always_401(request: httpx.Request) -> httpx.Response:
        tok = request.headers["Authorization"].removeprefix("Bearer ")
        api_tokens_seen_2.append(tok)
        return httpx.Response(401, text=f"rejected {tok}")

    manager_2 = _make_manager(private_pem, mint_handler_2, now_ref=[now])
    client_2 = HttpxGitHubClient(
        token_manager=manager_2,
        transport=httpx.MockTransport(api_always_401),
        owns_token_manager=True,
    )
    try:
        with pytest.raises(GitHubAuthError) as exc_info:
            await client_2.get_branch_head_sha(
                installation_id=5, owner="octo", repo="demo", branch="main"
            )
        assert mint_count_2 == 2
        assert api_tokens_seen_2 == ["ghs_bad_1", "ghs_bad_2"]
        assert "ghs_bad_1" not in str(exc_info.value)
        assert "ghs_bad_2" not in str(exc_info.value)
    finally:
        await client_2.aclose()


async def test_httpx_client_error_mapping_404_409_422_and_rate_limits(
    rsa_keypair_pem: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair_pem
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)

    def mint_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={"token": "ghs_err_tok", "expires_at": (now + timedelta(hours=1)).isoformat()},
        )

    responses: list[httpx.Response] = [
        httpx.Response(404, text="not found"),
        httpx.Response(404, text="ref missing"),
        httpx.Response(409, text="ref exists"),
        httpx.Response(422, text="validation failed"),
        httpx.Response(429, headers={"Retry-After": "12"}, text="too many"),
        httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0", "Retry-After": "30"},
            text="primary rate limit",
        ),
        httpx.Response(403, text="forbidden"),
    ]
    idx = 0

    def api_handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return resp

    manager = _make_manager(private_pem, mint_handler, now_ref=[now])
    client = HttpxGitHubClient(
        token_manager=manager,
        transport=httpx.MockTransport(api_handler),
        owns_token_manager=True,
    )
    try:
        with pytest.raises(GitHubNotFoundError):
            await client.get_commit(
                installation_id=1, owner="octo", repo="demo", commit_sha=_SHA_1
            )
        assert (
            await client.get_ref(installation_id=1, owner="octo", repo="demo", ref="heads/missing")
            is None
        )
        with pytest.raises(GitHubConflictError):
            await client.create_ref(
                installation_id=1, owner="octo", repo="demo", ref="heads/dup", sha=_SHA_1
            )
        with pytest.raises(GitHubConflictError):
            await client.create_pull_request(
                installation_id=1,
                owner="octo",
                repo="demo",
                title="t",
                body="b",
                head="h",
                base="main",
            )
        with pytest.raises(GitHubRateLimitError) as rl_429:
            await client.get_pull_request(installation_id=1, owner="octo", repo="demo", pr_number=1)
        assert rl_429.value.retry_after_seconds == 12.0

        with pytest.raises(GitHubRateLimitError) as rl_403:
            await client.get_pull_request(installation_id=1, owner="octo", repo="demo", pr_number=1)
        assert rl_403.value.retry_after_seconds == 30.0

        with pytest.raises(GitHubAuthError):
            await client.get_pull_request(installation_id=1, owner="octo", repo="demo", pr_number=1)
    finally:
        await client.aclose()


async def test_httpx_client_transient_5xx_and_connect_error_retries_and_redaction(
    rsa_keypair_pem: tuple[str, str],
) -> None:
    private_pem, _ = rsa_keypair_pem
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
    recorded_sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded_sleeps.append(delay)

    def mint_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={
                "token": "ghs_retry_secret",
                "expires_at": (now + timedelta(hours=1)).isoformat(),
            },
        )

    attempt = 0

    def transient_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return httpx.Response(502, text="bad gateway")
        if attempt == 2:
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(200, json={"name": "main", "commit": {"sha": _SHA_1}})

    manager = _make_manager(private_pem, mint_handler, now_ref=[now])
    client = HttpxGitHubClient(
        token_manager=manager,
        max_retries=2,
        base_backoff_seconds=0.5,
        sleep=fake_sleep,
        transport=httpx.MockTransport(transient_handler),
        owns_token_manager=True,
    )
    try:
        sha = await client.get_branch_head_sha(
            installation_id=1, owner="octo", repo="demo", branch="main"
        )
        assert sha == _SHA_1
        assert recorded_sleeps == [0.5, 1.0]
    finally:
        await client.aclose()

    recorded_sleeps_2: list[float] = []

    async def fake_sleep_2(delay: float) -> None:
        recorded_sleeps_2.append(delay)

    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom ghs_retry_secret")

    manager_2 = _make_manager(private_pem, mint_handler, now_ref=[now])
    client_2 = HttpxGitHubClient(
        token_manager=manager_2,
        max_retries=2,
        base_backoff_seconds=0.25,
        sleep=fake_sleep_2,
        transport=httpx.MockTransport(connect_error_handler),
        owns_token_manager=True,
    )
    try:
        with pytest.raises(GitHubAPIError) as exc_info:
            await client_2.get_branch_head_sha(
                installation_id=1, owner="octo", repo="demo", branch="main"
            )
        assert recorded_sleeps_2 == [0.25, 0.5]
        assert "ghs_retry_secret" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
    finally:
        await client_2.aclose()

    def echo_503_handler(request: httpx.Request) -> httpx.Response:
        padding = "x" * 290
        return httpx.Response(503, text=f"{padding} ghs_retry_secret")

    manager_3 = _make_manager(private_pem, mint_handler, now_ref=[now])
    client_3 = HttpxGitHubClient(
        token_manager=manager_3,
        max_retries=0,
        sleep=fake_sleep_2,
        transport=httpx.MockTransport(echo_503_handler),
        owns_token_manager=True,
    )
    try:
        with pytest.raises(GitHubAPIError) as exc_503:
            await client_3.get_branch_head_sha(
                installation_id=1, owner="octo", repo="demo", branch="main"
            )
        assert exc_503.value.status_code == 503
        assert "ghs_retry_secret" not in str(exc_503.value)
        assert "ghs_retry" not in str(exc_503.value)
    finally:
        await client_3.aclose()


@pytest.mark.parametrize(
    "unsafe_value",
    ["../evil", "bad\r\nheader", "null\x00byte", "has space", "", "a..b"],
)
async def test_httpx_client_rejects_unsafe_paths_refs_and_shas_before_http(
    rsa_keypair_pem: tuple[str, str],
    unsafe_value: str,
) -> None:
    private_pem, _ = rsa_keypair_pem
    http_calls = 0

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        raise AssertionError(f"HTTP must not be called for unsafe input: {request.url}")

    manager = _make_manager(private_pem, fail_if_called)
    client = HttpxGitHubClient(
        token_manager=manager,
        transport=httpx.MockTransport(fail_if_called),
        owns_token_manager=True,
    )
    try:
        with pytest.raises(ValueError):
            await client.get_branch_head_sha(
                installation_id=1, owner=unsafe_value, repo="demo", branch="main"
            )
        with pytest.raises(ValueError):
            await client.get_branch_head_sha(
                installation_id=1, owner="octo", repo=unsafe_value, branch="main"
            )
        with pytest.raises(ValueError):
            await client.get_branch_head_sha(
                installation_id=1, owner="octo", repo="demo", branch=unsafe_value
            )
        with pytest.raises(ValueError):
            await client.get_ref(
                installation_id=1, owner="octo", repo="demo", ref=unsafe_value
            )
        assert http_calls == 0

        with pytest.raises(InvalidCommitShaError):
            await client.get_commit(
                installation_id=1, owner="octo", repo="demo", commit_sha="not-a-sha"
            )
        with pytest.raises(ValidationError):
            GitHubTreeEntry(path="../secret.py", sha=_SHA_1)
        assert http_calls == 0
    finally:
        await client.aclose()


async def test_aclose_respects_client_ownership(rsa_keypair_pem: tuple[str, str]) -> None:
    private_pem, _ = rsa_keypair_pem

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        mgr_borrowed = _make_manager(private_pem, handler, client=shared_client)
        await mgr_borrowed.aclose()
        assert not shared_client.is_closed

        client_borrowed = HttpxGitHubClient(token_manager=mgr_borrowed, client=shared_client)
        await client_borrowed.aclose()
        assert not shared_client.is_closed
    finally:
        await shared_client.aclose()
    assert shared_client.is_closed

    mgr_owned = _make_manager(private_pem, handler)
    client_owned = HttpxGitHubClient(
        token_manager=mgr_owned,
        transport=httpx.MockTransport(handler),
        owns_token_manager=True,
    )
    await client_owned.aclose()
    assert client_owned._client.is_closed
    assert mgr_owned._client.is_closed
