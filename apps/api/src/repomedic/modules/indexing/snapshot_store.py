"""Hardened read-only commit-pinned repository snapshot materializer."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
import shutil
import stat
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

SNAPSHOT_COMPLETE_MARKER: str = ".snapshot_complete"
_COMMIT_SHA_RE: re.Pattern[str] = re.compile(r"[0-9a-fA-F]{40}")
_IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {".git", ".venv", "venv", "__pycache__", "node_modules"}
)


class SnapshotError(Exception):
    """Base exception for snapshot materialization and path validation errors."""


class InvalidCommitShaError(SnapshotError):
    """Raised when a commit SHA is not an exact 40-character hexadecimal string."""


class SnapshotCheckoutError(SnapshotError):
    """Raised when fetching, verifying, or finalizing a git snapshot fails."""


class PathEscapeError(SnapshotError):
    """Raised when a relative path attempts to escape a snapshot root directory."""


def validate_commit_sha(commit_sha: str) -> str:
    """Validate and normalize a commit SHA to exact 40-character lowercase hex."""
    if not isinstance(commit_sha, str) or _COMMIT_SHA_RE.fullmatch(commit_sha) is None:
        raise InvalidCommitShaError(
            f"Invalid commit_sha {commit_sha!r}: expected exact 40-char hexadecimal string"
        )
    return commit_sha.lower()


def resolve_safe_path(snapshot_root: Path, relative_path: str) -> Path:
    """Resolve a repository-relative path strictly inside snapshot_root."""
    if not relative_path or "\x00" in relative_path:
        raise PathEscapeError(f"Unsafe empty or NUL-containing path: {relative_path!r}")

    if (
        relative_path.startswith(("/", "\\"))
        or PurePosixPath(relative_path).is_absolute()
        or PureWindowsPath(relative_path).is_absolute()
        or Path(relative_path).is_absolute()
    ):
        raise PathEscapeError(f"Absolute path is not allowed: {relative_path!r}")

    posix_parts = PurePosixPath(relative_path.replace("\\", "/")).parts
    win_parts = PureWindowsPath(relative_path).parts
    if ".." in posix_parts or ".." in win_parts:
        raise PathEscapeError(f"Path traversal ('..') is not allowed: {relative_path!r}")

    root_resolved = snapshot_root.resolve()
    candidate = (root_resolved / relative_path).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise PathEscapeError(
            f"Resolved path escapes snapshot root {root_resolved}: {relative_path!r}"
        )
    return candidate


def _handle_rmtree_error(
    func: Any,
    path: str,
    exc: BaseException,
) -> None:
    """Clear read-only attributes (common in .git packfiles on Windows) and retry."""
    if isinstance(exc, PermissionError):
        os.chmod(path, stat.S_IWRITE)
        func(path)
        return
    raise exc


def _remove_tree(path: Path) -> None:
    """Remove a directory tree safely across POSIX and Windows read-only git files."""
    if path.exists() or path.is_symlink():
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path, onexc=_handle_rmtree_error)


def _is_local_source(source_url_or_path: str) -> bool:
    """Return True if source refers to a local filesystem path or file:// URI."""
    if source_url_or_path.lower().startswith("file://"):
        return True
    try:
        return Path(source_url_or_path).exists()
    except OSError:
        return False


_ALLOWED_GIT_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "TMPDIR",
    "PATHEXT",
    "COMSPEC",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "LANG",
    "LC_ALL",
)


def _redact_git_secrets(text: str, secrets: Sequence[str]) -> str:
    if not secrets:
        return text
    from repomedic.modules.github.auth import redact_secret

    return redact_secret(text, *secrets)


def _build_https_auth_env(
    source_url_or_path: str,
    auth_token: str | None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Build host-scoped git `extraheader` env config strictly for `https://` URLs."""
    if not auth_token or not auth_token.strip():
        return {}, ()
    parsed = urlsplit(source_url_or_path.strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return {}, ()
    token = auth_token.strip()
    origin = f"{parsed.scheme.lower()}://{parsed.netloc}"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in token) or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in origin
    ):
        raise SnapshotCheckoutError("Unsafe control characters in git HTTPS auth configuration")
    basic_b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    env_override = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{origin}/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic_b64}",
    }
    return env_override, (token, basic_b64)


def _build_git_env(
    *,
    source_url_or_path: str | None = None,
    auth_token: str | None = None,
) -> dict[str, str]:
    """Build a minimal allowlisted non-interactive environment for git subprocess calls."""
    env: dict[str, str] = {}
    for key in _ALLOWED_GIT_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    if source_url_or_path is not None and auth_token is not None:
        auth_env, _ = _build_https_auth_env(source_url_or_path, auth_token)
        env.update(auth_env)
    return env


async def _run_git(
    args: list[str],
    *,
    hooks_dir: Path,
    timeout_seconds: float,
    allow_file_protocol: bool = False,
    auth_env: Mapping[str, str] | None = None,
    redact_secrets: Sequence[str] = (),
) -> str:
    """Execute git via create_subprocess_exec with hardened config and enforced timeout."""
    cmd: list[str] = [
        "git",
        "-c",
        f"core.hooksPath={hooks_dir}",
        "-c",
        "core.symlinks=false",
        "-c",
        "core.autocrlf=false",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.longpaths=true",
    ]
    if allow_file_protocol:
        cmd.extend(["-c", "protocol.file.allow=always"])
    cmd.extend(args)

    git_env = _build_git_env()
    if auth_env:
        git_env.update(auth_env)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=git_env,
        )
    except OSError as exc:
        raise SnapshotCheckoutError(
            _redact_git_secrets(f"Failed to launch git: {exc}", redact_secrets)
        ) from None

    try:
        async with asyncio.timeout(timeout_seconds):
            stdout_bytes, stderr_bytes = await proc.communicate()
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise SnapshotCheckoutError(
            f"Git command timed out after {timeout_seconds}s: {' '.join(args[:3])}"
        ) from None

    stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        detail = _redact_git_secrets(stderr or stdout, redact_secrets)
        raise SnapshotCheckoutError(f"Git command failed (exit {proc.returncode}): {detail}")
    return stdout


def _has_complete_marker(snapshot_dir: Path) -> bool:
    return (snapshot_dir / SNAPSHOT_COMPLETE_MARKER).is_file()


async def materialize_snapshot(
    *,
    source_url_or_path: str,
    repository_id: uuid.UUID,
    commit_sha: str,
    cache_root: Path,
    timeout_seconds: float = 120.0,
    auth_token: str | None = None,
) -> Path:
    """Materialize an immutable, read-only, commit-pinned snapshot without .git metadata.

    Returns immediately on idempotent cache hit when `.snapshot_complete` is present.
    Never executes any code from the target repository.
    """
    normalized_sha = validate_commit_sha(commit_sha)
    if not source_url_or_path or "\x00" in source_url_or_path:
        raise SnapshotCheckoutError("source_url_or_path must be a non-empty valid URL or path")

    repo_cache_dir = cache_root / str(repository_id)
    target_dir = repo_cache_dir / normalized_sha
    if _has_complete_marker(target_dir):
        return target_dir

    repo_cache_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = repo_cache_dir / f".staging-{uuid.uuid4().hex[:8]}"
    allow_file = _is_local_source(source_url_or_path)
    auth_env, redact_secrets = _build_https_auth_env(source_url_or_path, auth_token)

    staging_dir.mkdir(parents=True, exist_ok=False)
    swapped = False
    try:
        with tempfile.TemporaryDirectory(prefix="repomedic-empty-hooks-") as empty_hooks:
            hooks_dir = Path(empty_hooks)
            await _run_git(
                ["init", "--quiet", str(staging_dir)],
                hooks_dir=hooks_dir,
                timeout_seconds=timeout_seconds,
                allow_file_protocol=allow_file,
            )
            await _run_git(
                ["-C", str(staging_dir), "remote", "add", "--", "origin", source_url_or_path],
                hooks_dir=hooks_dir,
                timeout_seconds=timeout_seconds,
                allow_file_protocol=allow_file,
            )
            try:
                await _run_git(
                    [
                        "-C",
                        str(staging_dir),
                        "fetch",
                        "--no-tags",
                        "--depth",
                        "1",
                        "--",
                        "origin",
                        normalized_sha,
                    ],
                    hooks_dir=hooks_dir,
                    timeout_seconds=timeout_seconds,
                    allow_file_protocol=allow_file,
                    auth_env=auth_env,
                    redact_secrets=redact_secrets,
                )
            except SnapshotCheckoutError:
                await _run_git(
                    [
                        "-C",
                        str(staging_dir),
                        "fetch",
                        "--no-tags",
                        "--",
                        "origin",
                        normalized_sha,
                    ],
                    hooks_dir=hooks_dir,
                    timeout_seconds=timeout_seconds,
                    allow_file_protocol=allow_file,
                    auth_env=auth_env,
                    redact_secrets=redact_secrets,
                )

            await _run_git(
                ["-C", str(staging_dir), "checkout", "--quiet", "--detach", normalized_sha],
                hooks_dir=hooks_dir,
                timeout_seconds=timeout_seconds,
                allow_file_protocol=allow_file,
            )
            checked_out_sha = await _run_git(
                ["-C", str(staging_dir), "rev-parse", "HEAD"],
                hooks_dir=hooks_dir,
                timeout_seconds=timeout_seconds,
                allow_file_protocol=allow_file,
            )

        if checked_out_sha.lower() != normalized_sha:
            raise SnapshotCheckoutError(
                f"Checked-out HEAD mismatch: expected {normalized_sha}, got {checked_out_sha!r}"
            )

        _remove_tree(staging_dir / ".git")
        (staging_dir / SNAPSHOT_COMPLETE_MARKER).write_text(
            f"{normalized_sha}\n",
            encoding="utf-8",
            newline="\n",
        )

        try:
            os.rename(staging_dir, target_dir)
            swapped = True
        except OSError as exc:
            if _has_complete_marker(target_dir):
                return target_dir
            raise SnapshotCheckoutError(
                f"Failed to finalize snapshot directory {target_dir}: {exc}"
            ) from exc

        return target_dir
    finally:
        if not swapped:
            _remove_tree(staging_dir)


def iter_python_files(snapshot_root: Path) -> list[str]:
    """Return sorted repo-relative POSIX paths for all non-symlink `.py` files."""
    root_resolved = snapshot_root.resolve()
    python_files: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root_resolved, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in _IGNORED_DIR_NAMES and not (current_dir / name).is_symlink()
        )
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            candidate = current_dir / filename
            if candidate.is_symlink():
                continue
            resolved_candidate = candidate.resolve()
            if not resolved_candidate.is_relative_to(root_resolved):
                raise PathEscapeError(
                    f"Python file escapes snapshot root {root_resolved}: {candidate}"
                )
            python_files.append(candidate.relative_to(root_resolved).as_posix())

    python_files.sort()
    return python_files
