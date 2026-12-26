"""Typed GitHub REST API client, frozen DTOs, and deterministic offline fake."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal, Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from repomedic.core.config import AppSettings
from repomedic.modules.github.auth import (
    GITHUB_ACCEPT_HEADER,
    GITHUB_API_VERSION,
    GITHUB_USER_AGENT,
    InstallationToken,
    InstallationTokenManager,
    _validate_api_base_url,
    is_rate_limit_response,
    load_github_app_private_key,
    parse_retry_after_seconds,
    redact_secret,
)
from repomedic.modules.github.errors import (
    GitHubAPIError,
    GitHubAuthError,
    GitHubConfigurationError,
    GitHubConflictError,
    GitHubNotFoundError,
    GitHubRateLimitError,
)
from repomedic.modules.indexing.snapshot_store import InvalidCommitShaError, validate_commit_sha

_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({500, 502, 503, 504})


def _has_unsafe_chars(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _normalize_sha_for_model(value: str) -> str:
    try:
        return validate_commit_sha(value)
    except InvalidCommitShaError as exc:
        raise ValueError(str(exc)) from None


def _validate_repo_segment(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not value or _has_unsafe_chars(value):
        raise ValueError(f"Unsafe or empty {field_name}: {value!r}")
    if value in (".", "..") or ".." in value or "/" in value or "\\" in value:
        raise ValueError(f"Unsafe path segment in {field_name}: {value!r}")
    return value


def _validate_branch_name(value: str, *, field_name: str = "branch") -> str:
    if not isinstance(value, str) or not value or _has_unsafe_chars(value):
        raise ValueError(f"Unsafe or empty {field_name}: {value!r}")
    if "\\" in value or ".." in value or value.startswith("/") or value.endswith("/"):
        raise ValueError(f"Unsafe {field_name}: {value!r}")
    for segment in value.split("/"):
        if not segment or segment in (".", ".."):
            raise ValueError(f"Unsafe path segment in {field_name}: {value!r}")
    return value


def _normalize_git_ref(ref: str) -> tuple[str, str]:
    """Validate and return `(short_ref, full_ref)` e.g. `('heads/main', 'refs/heads/main')`."""
    validated = _validate_branch_name(ref, field_name="ref")
    short_ref = validated.removeprefix("refs/") if validated.startswith("refs/") else validated
    if "/" not in short_ref:
        raise ValueError(f"Invalid git ref {ref!r}: expected namespace like 'heads/<branch>'")
    return short_ref, f"refs/{short_ref}"


def _short_ref_display_name(raw_ref: str) -> str:
    if raw_ref.startswith("refs/heads/"):
        return raw_ref.removeprefix("refs/heads/")
    if raw_ref.startswith("refs/"):
        return raw_ref.removeprefix("refs/")
    return raw_ref


def _validate_tree_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"Unsafe empty or NUL-containing tree path: {value!r}")
    if "\\" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"Unsafe characters in tree path: {value!r}")
    if (
        value.startswith("/")
        or value.endswith("/")
        or PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).is_absolute()
    ):
        raise ValueError(f"Absolute or trailing-slash tree path is not allowed: {value!r}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe segment in tree path: {value!r}")
    return value


def _encode_segment(value: str) -> str:
    return quote(value, safe="")


def _encode_ref_path(short_ref: str) -> str:
    return "/".join(quote(part, safe="") for part in short_ref.split("/"))


class GitHubBranchRef(BaseModel):
    """Frozen representation of a Git branch/ref pointer."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    commit_sha: str

    @field_validator("commit_sha")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        return _normalize_sha_for_model(value)


class GitHubCommit(BaseModel):
    """Frozen representation of a Git commit object."""

    model_config = ConfigDict(frozen=True)

    sha: str
    tree_sha: str
    message: str
    parents: tuple[str, ...] = ()

    @field_validator("sha", "tree_sha")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        return _normalize_sha_for_model(value)

    @field_validator("parents")
    @classmethod
    def _validate_parents(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_normalize_sha_for_model(parent) for parent in value)


class GitHubTreeEntry(BaseModel):
    """Frozen Git tree entry. `sha=None` represents file deletion in the Git Trees API."""

    model_config = ConfigDict(frozen=True)

    path: str
    mode: Literal["100644", "100755"] = "100644"
    type: Literal["blob"] = "blob"
    sha: str | None = None

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        return _validate_tree_path(value)

    @field_validator("sha")
    @classmethod
    def _validate_optional_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_sha_for_model(value)


class GitHubPullRequest(BaseModel):
    """Frozen representation of a GitHub pull request."""

    model_config = ConfigDict(frozen=True)

    number: int = Field(ge=1)
    url: str = Field(min_length=1)
    html_url: str = Field(min_length=1)
    state: Literal["open", "closed"]
    merged: bool
    head_ref: str = Field(min_length=1)
    head_sha: str
    base_ref: str = Field(min_length=1)
    title: str
    draft: bool = False

    @field_validator("head_sha")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        return _normalize_sha_for_model(value)


class GitHubCheckRun(BaseModel):
    """Frozen representation of a GitHub Check Run status entry."""

    model_config = ConfigDict(frozen=True)

    id: int = Field(ge=1)
    name: str = Field(min_length=1)
    status: str = Field(min_length=1)
    conclusion: str | None = None
    html_url: str | None = None


class GitHubClient(Protocol):
    """Typed protocol for GitHub App REST operations required by Phase 5."""

    async def get_installation_token(self, installation_id: int) -> InstallationToken: ...

    async def get_branch_head_sha(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
    ) -> str: ...

    async def get_commit(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        commit_sha: str,
    ) -> GitHubCommit: ...

    async def create_blob(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        content: str,
        encoding: Literal["utf-8", "base64"] = "utf-8",
    ) -> str: ...

    async def create_tree(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        base_tree_sha: str,
        entries: Sequence[GitHubTreeEntry],
    ) -> str: ...

    async def create_commit(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        message: str,
        tree_sha: str,
        parent_shas: Sequence[str],
    ) -> GitHubCommit: ...

    async def get_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
    ) -> GitHubBranchRef | None: ...

    async def create_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
        sha: str,
    ) -> GitHubBranchRef: ...

    async def update_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
        sha: str,
        force: bool = False,
    ) -> GitHubBranchRef: ...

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
    ) -> GitHubPullRequest: ...

    async def list_open_pull_requests_for_head(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        head: str,
        base: str | None = None,
    ) -> list[GitHubPullRequest]: ...

    async def get_pull_request(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        pr_number: int,
    ) -> GitHubPullRequest: ...

    async def list_check_runs_for_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
    ) -> list[GitHubCheckRun]: ...


def _parse_commit(data: object) -> GitHubCommit:
    if not isinstance(data, Mapping):
        raise GitHubAPIError("GitHub commit response must be a JSON object")
    sha = data.get("sha")
    tree = data.get("tree")
    message = data.get("message", "")
    raw_parents = data.get("parents", [])
    if not isinstance(sha, str) or not isinstance(tree, Mapping):
        raise GitHubAPIError("GitHub commit response missing 'sha' or 'tree'")
    tree_sha = tree.get("sha")
    if not isinstance(tree_sha, str) or not isinstance(message, str):
        raise GitHubAPIError("GitHub commit response missing 'tree.sha' or 'message'")
    if not isinstance(raw_parents, list):
        raise GitHubAPIError("GitHub commit response 'parents' must be a list")
    parents: list[str] = []
    for parent in raw_parents:
        if not isinstance(parent, Mapping) or not isinstance(parent.get("sha"), str):
            raise GitHubAPIError("GitHub commit parent entry missing 'sha'")
        parents.append(str(parent["sha"]))
    try:
        return GitHubCommit(sha=sha, tree_sha=tree_sha, message=message, parents=tuple(parents))
    except ValueError as exc:
        raise GitHubAPIError(f"Invalid GitHub commit payload: {exc}") from None


def _parse_branch_ref(data: object) -> GitHubBranchRef:
    if not isinstance(data, Mapping):
        raise GitHubAPIError("GitHub ref response must be a JSON object")
    raw_ref = data.get("ref")
    obj = data.get("object")
    if not isinstance(raw_ref, str) or not isinstance(obj, Mapping):
        raise GitHubAPIError("GitHub ref response missing 'ref' or 'object'")
    sha = obj.get("sha")
    if not isinstance(sha, str):
        raise GitHubAPIError("GitHub ref response missing 'object.sha'")
    try:
        return GitHubBranchRef(name=_short_ref_display_name(raw_ref), commit_sha=sha)
    except ValueError as exc:
        raise GitHubAPIError(f"Invalid GitHub ref payload: {exc}") from None


def _parse_pull_request(data: object) -> GitHubPullRequest:
    if not isinstance(data, Mapping):
        raise GitHubAPIError("GitHub pull request response must be a JSON object")
    number = data.get("number")
    url = data.get("url")
    html_url = data.get("html_url")
    state = data.get("state")
    head = data.get("head")
    base = data.get("base")
    title = data.get("title")
    if (
        isinstance(number, bool)
        or not isinstance(number, int)
        or not isinstance(url, str)
        or not isinstance(html_url, str)
        or state not in ("open", "closed")
        or not isinstance(head, Mapping)
        or not isinstance(base, Mapping)
        or not isinstance(title, str)
    ):
        raise GitHubAPIError("GitHub pull request response has unexpected shape")
    head_ref = head.get("ref")
    head_sha = head.get("sha")
    base_ref = base.get("ref")
    if (
        not isinstance(head_ref, str)
        or not isinstance(head_sha, str)
        or not isinstance(base_ref, str)
    ):
        raise GitHubAPIError("GitHub pull request missing head/base ref metadata")
    raw_merged = data.get("merged")
    merged = bool(raw_merged) if raw_merged is not None else data.get("merged_at") is not None
    draft = bool(data.get("draft", False))
    try:
        return GitHubPullRequest(
            number=number,
            url=url,
            html_url=html_url,
            state=state,
            merged=merged,
            head_ref=head_ref,
            head_sha=head_sha,
            base_ref=base_ref,
            title=title,
            draft=draft,
        )
    except ValueError as exc:
        raise GitHubAPIError(f"Invalid GitHub pull request payload: {exc}") from None


class HttpxGitHubClient:
    """Async httpx-backed implementation of `GitHubClient` with retries and token redaction."""

    def __init__(
        self,
        *,
        token_manager: InstallationTokenManager,
        api_base_url: str = "https://api.github.com",
        max_retries: int = 3,
        base_backoff_seconds: float = 0.5,
        timeout_seconds: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        owns_token_manager: bool = False,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if base_backoff_seconds < 0.0:
            raise ValueError("base_backoff_seconds must be non-negative")
        self._token_manager = token_manager
        self._api_base_url = _validate_api_base_url(api_base_url)
        self._max_retries = max_retries
        self._base_backoff_seconds = base_backoff_seconds
        self._sleep = sleep
        self._owns_token_manager = owns_token_manager
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(transport=transport, timeout=timeout_seconds)
            self._owns_client = True

    def __repr__(self) -> str:
        return f"HttpxGitHubClient(api_base_url={self._api_base_url!r})"

    async def aclose(self) -> None:
        """Close owned HTTP client (and owned token manager, if created by factory)."""
        if self._owns_client:
            await self._client.aclose()
        if self._owns_token_manager:
            await self._token_manager.aclose()

    async def get_installation_token(self, installation_id: int) -> InstallationToken:
        return await self._token_manager.get_token(installation_id)

    async def _request_json(
        self,
        *,
        installation_id: int,
        method: Literal["GET", "POST", "PATCH"],
        path: str,
        json_body: Mapping[str, object] | None = None,
        params: Mapping[str, str] | None = None,
        allow_404: bool = False,
    ) -> object:
        token_obj = await self._token_manager.get_token(installation_id)
        secrets_to_redact: list[str] = [token_obj.token]
        auth_retried = False
        transient_attempt = 0
        url = f"{self._api_base_url}{path}"

        while True:
            headers = {
                "Accept": GITHUB_ACCEPT_HEADER,
                "X-GitHub-Api-Version": GITHUB_API_VERSION,
                "User-Agent": GITHUB_USER_AGENT,
                "Authorization": f"Bearer {token_obj.token}",
            }
            if json_body is not None:
                headers["Content-Type"] = "application/json"

            try:
                response = await self._client.request(
                    method,
                    url,
                    headers=headers,
                    json=dict(json_body) if json_body is not None else None,
                    params=dict(params) if params is not None else None,
                )
            except httpx.TransportError as exc:
                detail = redact_secret(f"{type(exc).__name__}: {exc}", *secrets_to_redact)
                if transient_attempt < self._max_retries:
                    await self._sleep(self._base_backoff_seconds * (2**transient_attempt))
                    transient_attempt += 1
                    continue
                raise GitHubAPIError(
                    f"GitHub API transport failed for {method} {path} "
                    f"after {transient_attempt + 1} attempts: {detail}"
                ) from None

            if 200 <= response.status_code < 300:
                try:
                    return response.json()
                except ValueError:
                    raise GitHubAPIError(
                        f"GitHub API returned invalid JSON for {method} {path} "
                        f"(HTTP {response.status_code})",
                        status_code=response.status_code,
                    ) from None

            body_preview = redact_secret(response.text, *secrets_to_redact)[:300]

            if response.status_code == 401:
                if not auth_retried:
                    auth_retried = True
                    await self._token_manager.invalidate(installation_id)
                    token_obj = await self._token_manager.get_token(
                        installation_id,
                        force_refresh=True,
                    )
                    secrets_to_redact.append(token_obj.token)
                    continue
                raise GitHubAuthError(
                    f"GitHub API authentication failed for {method} {path} "
                    f"(HTTP 401): {body_preview}"
                )

            if is_rate_limit_response(response.status_code, response.headers):
                retry_after = parse_retry_after_seconds(response.headers)
                raise GitHubRateLimitError(
                    f"GitHub API rate limited for {method} {path} "
                    f"(HTTP {response.status_code}): {body_preview}",
                    retry_after_seconds=retry_after,
                )

            if response.status_code == 403:
                raise GitHubAuthError(
                    f"GitHub API forbidden for {method} {path} (HTTP 403): {body_preview}"
                )

            if response.status_code == 404:
                if allow_404:
                    return None
                raise GitHubNotFoundError(
                    f"GitHub resource not found for {method} {path} (HTTP 404): {body_preview}"
                )

            if response.status_code in (409, 422):
                raise GitHubConflictError(
                    f"GitHub API conflict/validation error for {method} {path} "
                    f"(HTTP {response.status_code}): {body_preview}"
                )

            if response.status_code in _RETRYABLE_STATUS_CODES and (
                transient_attempt < self._max_retries
            ):
                await self._sleep(self._base_backoff_seconds * (2**transient_attempt))
                transient_attempt += 1
                continue

            raise GitHubAPIError(
                f"GitHub API request failed for {method} {path} "
                f"(HTTP {response.status_code}): {body_preview}",
                status_code=response.status_code,
            )

    def _repo_prefix(self, owner: str, repo: str) -> str:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        return f"/repos/{_encode_segment(safe_owner)}/{_encode_segment(safe_repo)}"

    async def get_branch_head_sha(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
    ) -> str:
        prefix = self._repo_prefix(owner, repo)
        safe_branch = _validate_branch_name(branch, field_name="branch")
        data = await self._request_json(
            installation_id=installation_id,
            method="GET",
            path=f"{prefix}/branches/{_encode_segment(safe_branch)}",
        )
        if not isinstance(data, Mapping) or not isinstance(data.get("commit"), Mapping):
            raise GitHubAPIError("GitHub branch response missing 'commit' object")
        sha = data["commit"].get("sha")
        if not isinstance(sha, str):
            raise GitHubAPIError("GitHub branch response missing 'commit.sha'")
        return validate_commit_sha(sha)

    async def get_commit(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        commit_sha: str,
    ) -> GitHubCommit:
        prefix = self._repo_prefix(owner, repo)
        normalized_sha = validate_commit_sha(commit_sha)
        data = await self._request_json(
            installation_id=installation_id,
            method="GET",
            path=f"{prefix}/git/commits/{normalized_sha}",
        )
        return _parse_commit(data)

    async def create_blob(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        content: str,
        encoding: Literal["utf-8", "base64"] = "utf-8",
    ) -> str:
        prefix = self._repo_prefix(owner, repo)
        data = await self._request_json(
            installation_id=installation_id,
            method="POST",
            path=f"{prefix}/git/blobs",
            json_body={"content": content, "encoding": encoding},
        )
        if not isinstance(data, Mapping) or not isinstance(data.get("sha"), str):
            raise GitHubAPIError("GitHub blob response missing 'sha'")
        return validate_commit_sha(str(data["sha"]))

    async def create_tree(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        base_tree_sha: str,
        entries: Sequence[GitHubTreeEntry],
    ) -> str:
        prefix = self._repo_prefix(owner, repo)
        normalized_base = validate_commit_sha(base_tree_sha)
        tree_payload = [
            {
                "path": entry.path,
                "mode": entry.mode,
                "type": entry.type,
                "sha": entry.sha,
            }
            for entry in entries
        ]
        data = await self._request_json(
            installation_id=installation_id,
            method="POST",
            path=f"{prefix}/git/trees",
            json_body={"base_tree": normalized_base, "tree": tree_payload},
        )
        if not isinstance(data, Mapping) or not isinstance(data.get("sha"), str):
            raise GitHubAPIError("GitHub tree response missing 'sha'")
        return validate_commit_sha(str(data["sha"]))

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
        prefix = self._repo_prefix(owner, repo)
        normalized_tree = validate_commit_sha(tree_sha)
        normalized_parents = [validate_commit_sha(parent) for parent in parent_shas]
        data = await self._request_json(
            installation_id=installation_id,
            method="POST",
            path=f"{prefix}/git/commits",
            json_body={
                "message": message,
                "tree": normalized_tree,
                "parents": normalized_parents,
            },
        )
        return _parse_commit(data)

    async def get_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
    ) -> GitHubBranchRef | None:
        prefix = self._repo_prefix(owner, repo)
        short_ref, _ = _normalize_git_ref(ref)
        data = await self._request_json(
            installation_id=installation_id,
            method="GET",
            path=f"{prefix}/git/ref/{_encode_ref_path(short_ref)}",
            allow_404=True,
        )
        if data is None:
            return None
        return _parse_branch_ref(data)

    async def create_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
        sha: str,
    ) -> GitHubBranchRef:
        prefix = self._repo_prefix(owner, repo)
        _, full_ref = _normalize_git_ref(ref)
        normalized_sha = validate_commit_sha(sha)
        data = await self._request_json(
            installation_id=installation_id,
            method="POST",
            path=f"{prefix}/git/refs",
            json_body={"ref": full_ref, "sha": normalized_sha},
        )
        return _parse_branch_ref(data)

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
        prefix = self._repo_prefix(owner, repo)
        short_ref, _ = _normalize_git_ref(ref)
        normalized_sha = validate_commit_sha(sha)
        data = await self._request_json(
            installation_id=installation_id,
            method="PATCH",
            path=f"{prefix}/git/refs/{_encode_ref_path(short_ref)}",
            json_body={"sha": normalized_sha, "force": force},
        )
        return _parse_branch_ref(data)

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
        prefix = self._repo_prefix(owner, repo)
        safe_head = _validate_branch_name(head, field_name="head")
        safe_base = _validate_branch_name(base, field_name="base")
        data = await self._request_json(
            installation_id=installation_id,
            method="POST",
            path=f"{prefix}/pulls",
            json_body={
                "title": title,
                "body": body,
                "head": safe_head,
                "base": safe_base,
                "draft": draft,
            },
        )
        return _parse_pull_request(data)

    async def list_open_pull_requests_for_head(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        head: str,
        base: str | None = None,
    ) -> list[GitHubPullRequest]:
        prefix = self._repo_prefix(owner, repo)
        if ":" in head:
            head_owner, head_branch = head.split(":", 1)
            safe_head_owner = _validate_repo_segment(head_owner, field_name="head owner")
            safe_head_branch = _validate_branch_name(head_branch, field_name="head")
            head_param = f"{safe_head_owner}:{safe_head_branch}"
        else:
            safe_head_branch = _validate_branch_name(head, field_name="head")
            safe_owner = _validate_repo_segment(owner, field_name="owner")
            head_param = f"{safe_owner}:{safe_head_branch}"

        params: dict[str, str] = {"state": "open", "head": head_param}
        if base is not None:
            params["base"] = _validate_branch_name(base, field_name="base")

        data = await self._request_json(
            installation_id=installation_id,
            method="GET",
            path=f"{prefix}/pulls",
            params=params,
        )
        if not isinstance(data, list):
            raise GitHubAPIError("GitHub pull request list response must be a JSON list")
        return [_parse_pull_request(item) for item in data]

    async def get_pull_request(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        pr_number: int,
    ) -> GitHubPullRequest:
        prefix = self._repo_prefix(owner, repo)
        if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number < 1:
            raise ValueError("pr_number must be a positive integer")
        data = await self._request_json(
            installation_id=installation_id,
            method="GET",
            path=f"{prefix}/pulls/{pr_number}",
        )
        return _parse_pull_request(data)

    async def list_check_runs_for_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
    ) -> list[GitHubCheckRun]:
        prefix = self._repo_prefix(owner, repo)
        safe_ref = _validate_branch_name(ref, field_name="ref")
        data = await self._request_json(
            installation_id=installation_id,
            method="GET",
            path=f"{prefix}/commits/{_encode_segment(safe_ref)}/check-runs",
        )
        if not isinstance(data, Mapping) or not isinstance(data.get("check_runs"), list):
            raise GitHubAPIError("GitHub check-runs response missing 'check_runs' list")
        results: list[GitHubCheckRun] = []
        for item in data["check_runs"]:
            if not isinstance(item, Mapping):
                raise GitHubAPIError("GitHub check-run entry must be a JSON object")
            check_id = item.get("id")
            name = item.get("name")
            status = item.get("status")
            conclusion = item.get("conclusion")
            html_url = item.get("html_url")
            if (
                isinstance(check_id, bool)
                or not isinstance(check_id, int)
                or not isinstance(name, str)
                or not isinstance(status, str)
                or (conclusion is not None and not isinstance(conclusion, str))
                or (html_url is not None and not isinstance(html_url, str))
            ):
                raise GitHubAPIError("GitHub check-run entry has unexpected shape")
            results.append(
                GitHubCheckRun(
                    id=check_id,
                    name=name,
                    status=status,
                    conclusion=conclusion,
                    html_url=html_url,
                )
            )
        return results


def _deterministic_sha(payload: str) -> str:
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


class FakeGitHubClient:
    """Deterministic in-memory `GitHubClient` fake for offline Slice 5.2–5.4 tests."""

    def __init__(self, *, api_base_url: str = "https://api.github.com") -> None:
        self._api_base_url = api_base_url.rstrip("/")
        self.refs: dict[tuple[str, str, str], str] = {}
        self.blobs: dict[tuple[str, str, str], str] = {}
        self.trees: dict[tuple[str, str, str], dict[str, GitHubTreeEntry]] = {}
        self.commits: dict[tuple[str, str, str], GitHubCommit] = {}
        self.pull_requests: dict[tuple[str, str, int], GitHubPullRequest] = {}
        self.pr_bodies: dict[tuple[str, str, int], str] = {}
        self.check_runs: dict[tuple[str, str, str], list[GitHubCheckRun]] = {}
        self._next_pr_number: dict[tuple[str, str], int] = {}

    def seed_branch(
        self,
        *,
        owner: str,
        repo: str,
        branch: str,
        commit_sha: str,
        tree_sha: str | None = None,
        message: str = "initial commit",
    ) -> GitHubCommit:
        """Seed a branch ref and matching commit object in memory."""
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        safe_branch = _validate_branch_name(branch, field_name="branch")
        normalized_sha = validate_commit_sha(commit_sha)
        normalized_tree = (
            validate_commit_sha(tree_sha)
            if tree_sha is not None
            else _deterministic_sha(f"tree:{safe_owner}/{safe_repo}:{normalized_sha}")
        )
        commit = GitHubCommit(sha=normalized_sha, tree_sha=normalized_tree, message=message)
        self.commits[(safe_owner, safe_repo, normalized_sha)] = commit
        self.trees.setdefault((safe_owner, safe_repo, normalized_tree), {})
        self.refs[(safe_owner, safe_repo, f"refs/heads/{safe_branch}")] = normalized_sha
        return commit

    def seed_check_runs(
        self,
        *,
        owner: str,
        repo: str,
        ref: str,
        runs: Sequence[GitHubCheckRun],
    ) -> None:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        safe_ref = _validate_branch_name(ref, field_name="ref")
        self.check_runs[(safe_owner, safe_repo, safe_ref)] = list(runs)

    async def get_installation_token(self, installation_id: int) -> InstallationToken:
        if (
            isinstance(installation_id, bool)
            or not isinstance(installation_id, int)
            or installation_id < 1
        ):
            raise ValueError("installation_id must be a positive integer")
        return InstallationToken(
            installation_id=installation_id,
            token=f"ghs_fake_{installation_id}",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            permissions={"contents": "write", "pull_requests": "write"},
        )

    async def get_branch_head_sha(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
    ) -> str:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        safe_branch = _validate_branch_name(branch, field_name="branch")
        sha = self.refs.get((safe_owner, safe_repo, f"refs/heads/{safe_branch}"))
        if sha is None:
            raise GitHubNotFoundError(f"Branch {safe_owner}/{safe_repo}:{safe_branch} not found")
        return sha

    async def get_commit(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        commit_sha: str,
    ) -> GitHubCommit:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        normalized_sha = validate_commit_sha(commit_sha)
        commit = self.commits.get((safe_owner, safe_repo, normalized_sha))
        if commit is None:
            raise GitHubNotFoundError(f"Commit {normalized_sha} not found")
        return commit

    async def create_blob(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        content: str,
        encoding: Literal["utf-8", "base64"] = "utf-8",
    ) -> str:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        sha = _deterministic_sha(f"blob:{encoding}:{content}")
        self.blobs[(safe_owner, safe_repo, sha)] = content
        return sha

    async def create_tree(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        base_tree_sha: str,
        entries: Sequence[GitHubTreeEntry],
    ) -> str:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        normalized_base = validate_commit_sha(base_tree_sha)
        base_entries = dict(self.trees.get((safe_owner, safe_repo, normalized_base), {}))
        for entry in entries:
            if entry.sha is None:
                base_entries.pop(entry.path, None)
            else:
                base_entries[entry.path] = entry
        digest_parts = [f"tree:{normalized_base}"]
        for path in sorted(base_entries):
            item = base_entries[path]
            digest_parts.append(f"{item.path}:{item.mode}:{item.sha}")
        tree_sha = _deterministic_sha("\n".join(digest_parts))
        self.trees[(safe_owner, safe_repo, tree_sha)] = base_entries
        return tree_sha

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
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        normalized_tree = validate_commit_sha(tree_sha)
        normalized_parents = tuple(validate_commit_sha(parent) for parent in parent_shas)
        sha = _deterministic_sha(
            f"commit:{normalized_tree}:{','.join(normalized_parents)}:{message}"
        )
        commit = GitHubCommit(
            sha=sha,
            tree_sha=normalized_tree,
            message=message,
            parents=normalized_parents,
        )
        self.commits[(safe_owner, safe_repo, sha)] = commit
        return commit

    async def get_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
    ) -> GitHubBranchRef | None:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        _, full_ref = _normalize_git_ref(ref)
        sha = self.refs.get((safe_owner, safe_repo, full_ref))
        if sha is None:
            return None
        return GitHubBranchRef(name=_short_ref_display_name(full_ref), commit_sha=sha)

    async def create_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
        sha: str,
    ) -> GitHubBranchRef:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        _, full_ref = _normalize_git_ref(ref)
        normalized_sha = validate_commit_sha(sha)
        key = (safe_owner, safe_repo, full_ref)
        if key in self.refs:
            raise GitHubConflictError(f"Reference {full_ref} already exists")
        self.refs[key] = normalized_sha
        return GitHubBranchRef(name=_short_ref_display_name(full_ref), commit_sha=normalized_sha)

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
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        _, full_ref = _normalize_git_ref(ref)
        normalized_sha = validate_commit_sha(sha)
        key = (safe_owner, safe_repo, full_ref)
        if key not in self.refs:
            raise GitHubNotFoundError(f"Reference {full_ref} not found")
        self.refs[key] = normalized_sha
        return GitHubBranchRef(name=_short_ref_display_name(full_ref), commit_sha=normalized_sha)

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
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        safe_head = _validate_branch_name(head, field_name="head")
        safe_base = _validate_branch_name(base, field_name="base")
        head_sha = self.refs.get((safe_owner, safe_repo, f"refs/heads/{safe_head}"))
        if head_sha is None:
            raise GitHubConflictError(f"Head branch {safe_head!r} does not exist")
        for (pr_owner, pr_repo, _), existing in self.pull_requests.items():
            if (
                (pr_owner, pr_repo) == (safe_owner, safe_repo)
                and existing.state == "open"
                and existing.head_ref == safe_head
                and existing.base_ref == safe_base
            ):
                raise GitHubConflictError(
                    f"An open pull request already exists for {safe_owner}:{safe_head} -> "
                    f"{safe_base}"
                )
        repo_key = (safe_owner, safe_repo)
        pr_number = self._next_pr_number.get(repo_key, 1)
        self._next_pr_number[repo_key] = pr_number + 1
        pr = GitHubPullRequest(
            number=pr_number,
            url=f"{self._api_base_url}/repos/{safe_owner}/{safe_repo}/pulls/{pr_number}",
            html_url=f"https://github.com/{safe_owner}/{safe_repo}/pull/{pr_number}",
            state="open",
            merged=False,
            head_ref=safe_head,
            head_sha=head_sha,
            base_ref=safe_base,
            title=title,
            draft=draft,
        )
        self.pull_requests[(safe_owner, safe_repo, pr_number)] = pr
        self.pr_bodies[(safe_owner, safe_repo, pr_number)] = body
        return pr

    async def list_open_pull_requests_for_head(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        head: str,
        base: str | None = None,
    ) -> list[GitHubPullRequest]:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        branch = head.split(":", 1)[1] if ":" in head else head
        safe_head = _validate_branch_name(branch, field_name="head")
        safe_base = _validate_branch_name(base, field_name="base") if base is not None else None
        matches: list[GitHubPullRequest] = []
        for (pr_owner, pr_repo, _), pr in sorted(self.pull_requests.items()):
            if (pr_owner, pr_repo) != (safe_owner, safe_repo):
                continue
            if pr.state != "open" or pr.head_ref != safe_head:
                continue
            if safe_base is not None and pr.base_ref != safe_base:
                continue
            matches.append(pr)
        return matches

    async def get_pull_request(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        pr_number: int,
    ) -> GitHubPullRequest:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        pr = self.pull_requests.get((safe_owner, safe_repo, pr_number))
        if pr is None:
            raise GitHubNotFoundError(f"Pull request #{pr_number} not found")
        return pr

    async def list_check_runs_for_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
    ) -> list[GitHubCheckRun]:
        safe_owner = _validate_repo_segment(owner, field_name="owner")
        safe_repo = _validate_repo_segment(repo, field_name="repo")
        safe_ref = _validate_branch_name(ref, field_name="ref")
        return list(self.check_runs.get((safe_owner, safe_repo, safe_ref), []))


def build_github_client(settings: AppSettings) -> HttpxGitHubClient:
    """Build a configured `HttpxGitHubClient` owning its token manager and HTTP client."""
    if settings.github_app_id is None:
        raise GitHubConfigurationError("github_app_id must be configured")
    private_key_pem = load_github_app_private_key(settings)
    token_manager = InstallationTokenManager(
        app_id=settings.github_app_id,
        private_key_pem=private_key_pem,
        api_base_url=settings.github_api_base_url,
    )
    return HttpxGitHubClient(
        token_manager=token_manager,
        api_base_url=settings.github_api_base_url,
        owns_token_manager=True,
    )


def build_optional_github_client(settings: AppSettings) -> HttpxGitHubClient | None:
    """Return a configured `HttpxGitHubClient`, or `None` when App credentials are unset."""
    has_app_id = settings.github_app_id is not None
    has_key = bool(
        (settings.github_app_private_key_pem and settings.github_app_private_key_pem.strip())
        or (
            settings.github_app_private_key_path
            and settings.github_app_private_key_path.strip()
        )
    )
    if not has_app_id or not has_key:
        return None
    return build_github_client(settings)
