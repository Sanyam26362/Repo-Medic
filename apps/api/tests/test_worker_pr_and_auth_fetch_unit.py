"""Offline unit tests for authenticated HTTPS snapshot fetch and worker GitHub client wiring."""

from __future__ import annotations

import base64
import importlib.util
import sys
import uuid
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from repomedic.core.config import AppSettings
from repomedic.core.streams import RawStreamMessage
from repomedic.modules.github import (
    FakeGitHubClient,
    GitHubBranchRef,
    GitHubCheckRun,
    GitHubCommit,
    GitHubPullRequest,
    GitHubTreeEntry,
    HttpxGitHubClient,
    InstallationToken,
)
from repomedic.modules.indexing import (
    HashEmbeddingProvider,
    IndexSnapshotResult,
    handle_indexing_message,
)
from repomedic.modules.indexing.snapshot_store import (
    SnapshotCheckoutError,
    _build_git_env,
    _build_https_auth_env,
    _run_git,
)
from repomedic.modules.repos.models import Repository, SnapshotStatus
from repomedic.modules.runs.models import Run, RunState
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec

_COMMIT_SHA = "a" * 40


def _load_worker_module(filename: str) -> Any:
    worker_path = Path(__file__).resolve().parents[2] / "workers" / filename
    mod_name = f"repomedic_worker_unit_{filename[:-3]}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(mod_name, worker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
    return module


def _ephemeral_rsa_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


class _SpyGitHubClient:
    def __init__(self, inner: FakeGitHubClient) -> None:
        self._inner = inner
        self.minted_installations: list[int] = []
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True

    async def get_installation_token(self, installation_id: int) -> InstallationToken:
        self.minted_installations.append(installation_id)
        return await self._inner.get_installation_token(installation_id)

    async def get_branch_head_sha(
        self, *, installation_id: int, owner: str, repo: str, branch: str
    ) -> str:
        return await self._inner.get_branch_head_sha(
            installation_id=installation_id, owner=owner, repo=repo, branch=branch
        )

    async def get_commit(
        self, *, installation_id: int, owner: str, repo: str, commit_sha: str
    ) -> GitHubCommit:
        return await self._inner.get_commit(
            installation_id=installation_id, owner=owner, repo=repo, commit_sha=commit_sha
        )

    async def create_blob(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        content: str,
        encoding: Literal["utf-8", "base64"] = "utf-8",
    ) -> str:
        return await self._inner.create_blob(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            content=content,
            encoding=encoding,
        )

    async def create_tree(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        base_tree_sha: str,
        entries: Sequence[GitHubTreeEntry],
    ) -> str:
        return await self._inner.create_tree(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            base_tree_sha=base_tree_sha,
            entries=entries,
        )

    async def create_commit(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        message: str,
        tree_sha: str,
        parent_shas: Sequence[str],
    ) -> GitHubCommit:
        return await self._inner.create_commit(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            message=message,
            tree_sha=tree_sha,
            parent_shas=parent_shas,
        )

    async def get_ref(
        self, *, installation_id: int, owner: str, repo: str, ref: str
    ) -> GitHubBranchRef | None:
        return await self._inner.get_ref(
            installation_id=installation_id, owner=owner, repo=repo, ref=ref
        )

    async def create_ref(
        self, *, installation_id: int, owner: str, repo: str, ref: str, sha: str
    ) -> GitHubBranchRef:
        return await self._inner.create_ref(
            installation_id=installation_id, owner=owner, repo=repo, ref=ref, sha=sha
        )

    async def update_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
        sha: str,
        force: bool = False,
    ) -> GitHubBranchRef:
        return await self._inner.update_ref(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            ref=ref,
            sha=sha,
            force=force,
        )

    async def create_pull_request(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        title: str,
        body: str,
        head: str,
        base: str,
        draft: bool = False,
    ) -> GitHubPullRequest:
        return await self._inner.create_pull_request(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            title=title,
            body=body,
            head=head,
            base=base,
            draft=draft,
        )

    async def list_open_pull_requests_for_head(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        head: str,
        base: str | None = None,
    ) -> list[GitHubPullRequest]:
        return await self._inner.list_open_pull_requests_for_head(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            head=head,
            base=base,
        )

    async def get_pull_request(
        self, *, installation_id: int, owner: str, repo: str, pr_number: int
    ) -> GitHubPullRequest:
        return await self._inner.get_pull_request(
            installation_id=installation_id, owner=owner, repo=repo, pr_number=pr_number
        )

    async def list_check_runs_for_ref(
        self, *, installation_id: int, owner: str, repo: str, ref: str
    ) -> list[GitHubCheckRun]:
        return await self._inner.list_check_runs_for_ref(
            installation_id=installation_id, owner=owner, repo=repo, ref=ref
        )


def test_build_git_env_scopes_auth_header_strictly_to_https() -> None:
    token = "ghs_super_secret_fetch_token"
    expected_b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")

    env = _build_git_env(
        source_url_or_path="https://github.com/octo/demo.git",
        auth_token=token,
    )
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {expected_b64}"

    for non_https in (
        "http://github.com/octo/demo.git",
        "file:///tmp/demo",
        r"D:\repos\demo",
        "/tmp/local/repo",
    ):
        non_https_env = _build_git_env(source_url_or_path=non_https, auth_token=token)
        assert "GIT_CONFIG_COUNT" not in non_https_env
        assert "GIT_CONFIG_KEY_0" not in non_https_env
        assert "GIT_CONFIG_VALUE_0" not in non_https_env

    with pytest.raises(SnapshotCheckoutError):
        _build_https_auth_env("https://github.com/octo/demo.git", "bad\ntoken")


async def test_run_git_excludes_token_from_argv_and_redacts_errors(tmp_path: Path) -> None:
    token = "ghs_argv_secret_987654"
    auth_env, redact_secrets = _build_https_auth_env("https://github.com/octo/demo.git", token)
    basic_b64 = redact_secrets[1]
    captured_argv: list[str] = []
    captured_env: dict[str, str] = {}

    class _FakeProc:
        returncode = 128

        async def communicate(self) -> tuple[bytes, bytes]:
            msg = f"fatal: auth failed for {token} and {basic_b64}"
            return b"", msg.encode("utf-8")

    async def _fake_exec(*cmd: str, **kwargs: Any) -> _FakeProc:
        captured_argv.extend(cmd)
        captured_env.update(kwargs["env"])
        return _FakeProc()

    with patch(
        "repomedic.modules.indexing.snapshot_store.asyncio.create_subprocess_exec",
        side_effect=_fake_exec,
    ), pytest.raises(SnapshotCheckoutError) as exc_info:
        await _run_git(
            ["fetch", "--", "origin", _COMMIT_SHA],
            hooks_dir=tmp_path,
            timeout_seconds=10.0,
            auth_env=auth_env,
            redact_secrets=redact_secrets,
        )

    assert all(token not in arg and basic_b64 not in arg for arg in captured_argv)
    assert captured_env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {basic_b64}"
    err_text = str(exc_info.value)
    assert token not in err_text
    assert basic_b64 not in err_text
    assert "[REDACTED]" in err_text


async def test_handle_indexing_message_mints_token_for_https_only(tmp_path: Path) -> None:
    run_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    spec = WorkerStreamSpec(
        worker_name="indexer",
        stream="repomedic.indexing",
        group="indexer-workers",
        event_type="worker.indexing_completed",
    )

    def _make_session_factory() -> Any:
        run_obj = Run(
            id=run_id,
            repository_id=repo_id,
            issue_id=uuid.uuid4(),
            commit_sha=_COMMIT_SHA,
            state=RunState.INDEXING.value,
        )
        repo_obj = Repository(
            id=repo_id,
            owner="octo",
            name="demo",
            installation_id=777,
        )

        class _FakeSession:
            async def scalar(self, *_args: Any, **_kwargs: Any) -> Any:
                return run_obj

            async def get(self, model: Any, _ident: Any) -> Any:
                if model is Repository:
                    return repo_obj
                return None

            async def commit(self) -> None:
                return None

        @asynccontextmanager
        async def _factory() -> Any:
            yield _FakeSession()

        return _factory

    captured_tokens: list[str | None] = []

    async def _fake_index_snapshot(**kwargs: Any) -> IndexSnapshotResult:
        captured_tokens.append(kwargs.get("auth_token"))
        return IndexSnapshotResult(
            snapshot_id=snap_id,
            repository_id=repo_id,
            commit_sha=_COMMIT_SHA,
            status=SnapshotStatus.READY,
            chunks_count=1,
            symbols_count=1,
            files_parsed=1,
            files_skipped=0,
            reused_existing=False,
            embedding_model="hash-embedding-v1",
        )

    redis_mock = MagicMock()
    redis_mock.xack = AsyncMock(return_value=1)
    redis_mock.xpending_range = AsyncMock(return_value=[{"times_delivered": 1}])

    spy = _SpyGitHubClient(FakeGitHubClient())
    https_msg = RawStreamMessage(
        stream="repomedic.indexing",
        message_id="1-0",
        fields={
            "outbox_id": "1",
            "topic": "repomedic.indexing",
            "aggregate_type": "run",
            "aggregate_id": str(run_id),
            "created_at": "2026-12-26T12:00:00+00:00",
            "payload": (
                f'{{"run_id": "{run_id}", "repository_id": "{repo_id}", '
                f'"commit_sha": "{_COMMIT_SHA}"}}'
            ),
        },
    )
    local_msg = RawStreamMessage(
        stream="repomedic.indexing",
        message_id="2-0",
        fields={
            "outbox_id": "2",
            "topic": "repomedic.indexing",
            "aggregate_type": "run",
            "aggregate_id": str(run_id),
            "created_at": "2026-12-26T12:00:00+00:00",
            "payload": (
                f'{{"run_id": "{run_id}", "repository_id": "{repo_id}", '
                f'"commit_sha": "{_COMMIT_SHA}", "source_url": "/tmp/local-repo"}}'
            ),
        },
    )

    with (
        patch(
            "repomedic.modules.indexing.worker_handler.index_snapshot",
            side_effect=_fake_index_snapshot,
        ),
        patch(
            "repomedic.modules.indexing.worker_handler.transition_run_state",
            new=AsyncMock(),
        ),
        patch(
            "repomedic.modules.indexing.worker_handler.append_run_event",
            new=AsyncMock(),
        ),
        patch(
            "repomedic.modules.indexing.worker_handler.enqueue_outbox_event",
            new=AsyncMock(),
        ),
    ):
        ok_https = await handle_indexing_message(
            session_factory=_make_session_factory(),
            redis_client=redis_mock,
            raw_message=https_msg,
            spec=spec,
            consumer="c1",
            cache_root=tmp_path,
            embedding_provider=HashEmbeddingProvider(),
            github_client=spy,
        )
        ok_local = await handle_indexing_message(
            session_factory=_make_session_factory(),
            redis_client=redis_mock,
            raw_message=local_msg,
            spec=spec,
            consumer="c1",
            cache_root=tmp_path,
            embedding_provider=HashEmbeddingProvider(),
            github_client=spy,
        )

    assert ok_https is True
    assert ok_local is True
    assert spy.minted_installations == [777]
    assert captured_tokens == ["ghs_fake_777", None]


@pytest.mark.parametrize("worker_file", ["indexer_worker.py", "agent_worker.py"])
async def test_worker_optional_github_client_factory_and_ownership(worker_file: str) -> None:
    worker_mod = _load_worker_module(worker_file)

    assert worker_mod._build_optional_github_client(
        AppSettings(github_app_id=None, github_app_private_key_pem=None)
    ) is None

    pem = _ephemeral_rsa_pem()
    client = worker_mod._build_optional_github_client(
        AppSettings(github_app_id=12345, github_app_private_key_pem=pem)
    )
    assert isinstance(client, HttpxGitHubClient)
    await client.aclose()

    # Caller-injected github_client must NOT be closed by process_message().
    borrowed = _SpyGitHubClient(FakeGitHubClient())
    raw_msg = RawStreamMessage(stream="s", message_id="1-0", fields={})
    if worker_file == "indexer_worker.py":
        with patch.object(worker_mod, "handle_indexing_message", new=AsyncMock(return_value=True)):
            await worker_mod.process_message(
                MagicMock(),
                MagicMock(),
                raw_msg,
                embedding_provider=HashEmbeddingProvider(),
                github_client=borrowed,
            )
    else:
        with patch.object(worker_mod, "handle_agent_message", new=AsyncMock(return_value=True)):
            await worker_mod.process_message(
                MagicMock(),
                MagicMock(),
                raw_msg,
                llm_provider=MagicMock(),
                sandbox_adapter=MagicMock(),
                embedding_provider=HashEmbeddingProvider(),
                github_client=borrowed,
            )
    assert borrowed.closed is False

    # Worker-owned client IS closed in finally even if handler raises.
    owned_mock = _SpyGitHubClient(FakeGitHubClient())
    with patch.object(worker_mod, "_build_optional_github_client", return_value=owned_mock):
        if worker_file == "indexer_worker.py":
            with (
                patch.object(
                    worker_mod,
                    "handle_indexing_message",
                    new=AsyncMock(side_effect=RuntimeError("boom")),
                ),
                pytest.raises(RuntimeError, match="boom"),
            ):
                await worker_mod.process_message(
                    MagicMock(),
                    MagicMock(),
                    raw_msg,
                    embedding_provider=HashEmbeddingProvider(),
                )
        else:
            with (
                patch.object(
                    worker_mod,
                    "handle_agent_message",
                    new=AsyncMock(side_effect=RuntimeError("boom")),
                ),
                pytest.raises(RuntimeError, match="boom"),
            ):
                await worker_mod.process_message(
                    MagicMock(),
                    MagicMock(),
                    raw_msg,
                    llm_provider=MagicMock(),
                    sandbox_adapter=MagicMock(),
                    embedding_provider=HashEmbeddingProvider(),
                )
    assert owned_mock.closed is True
