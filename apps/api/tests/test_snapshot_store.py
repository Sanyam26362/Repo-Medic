"""Offline unit and local fixture git repo tests for snapshot_store."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from repomedic.modules.indexing.snapshot_store import (
    SNAPSHOT_COMPLETE_MARKER,
    InvalidCommitShaError,
    PathEscapeError,
    SnapshotCheckoutError,
    _build_git_env,
    iter_python_files,
    materialize_snapshot,
    resolve_safe_path,
    validate_commit_sha,
)


def _git(repo_dir: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _remove_tree_readonly_safe(path: Path) -> None:
    def _onexc(func: Any, target: str, exc: BaseException) -> None:
        if isinstance(exc, PermissionError):
            os.chmod(target, stat.S_IWRITE)
            func(target)
            return
        raise exc

    shutil.rmtree(path, onexc=_onexc)


def _create_fixture_repo(repo_dir: Path) -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "--quiet")
    _git(repo_dir, "config", "user.name", "RepoMedic Test")
    _git(repo_dir, "config", "user.email", "test@repomedic.local")
    _git(repo_dir, "config", "core.autocrlf", "false")

    (repo_dir / "pkg").mkdir()
    (repo_dir / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo_dir / "pkg" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    (repo_dir / "README.md").write_text("# Fixture\n", encoding="utf-8", newline="\n")
    (repo_dir / "__pycache__").mkdir()
    (repo_dir / "__pycache__" / "stale.py").write_text("X = 0\n", encoding="utf-8", newline="\n")
    (repo_dir / ".venv").mkdir()
    (repo_dir / ".venv" / "ignored.py").write_text("X = 0\n", encoding="utf-8", newline="\n")

    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "commit 1")
    commit_1 = _git(repo_dir, "rev-parse", "HEAD")

    (repo_dir / "app.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
    (repo_dir / "extra.py").write_text("EXTRA = True\n", encoding="utf-8", newline="\n")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "commit 2")
    commit_2 = _git(repo_dir, "rev-parse", "HEAD")

    return commit_1, commit_2


def test_validate_commit_sha_normalizes_valid_hex() -> None:
    upper_sha = "ABCDEF0123" * 4
    assert validate_commit_sha(upper_sha) == upper_sha.lower()


@pytest.mark.parametrize(
    "bad_sha",
    [
        "",
        "abc123",
        "a" * 39,
        "a" * 41,
        "g" * 40,
        "a" * 40 + "; rm -rf /",
        "a" * 40 + "\n",
    ],
)
def test_validate_commit_sha_rejects_invalid_values(bad_sha: str) -> None:
    with pytest.raises(InvalidCommitShaError):
        validate_commit_sha(bad_sha)


def test_resolve_safe_path_allows_normal_relative_paths(tmp_path: Path) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()
    resolved = resolve_safe_path(root, "pkg/module.py")
    assert resolved == (root / "pkg" / "module.py").resolve()


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "../escape.py",
        "/etc/passwd",
        "a/../../b.py",
        "pkg/mod\x00.py",
    ],
)
def test_resolve_safe_path_rejects_unsafe_paths(tmp_path: Path, bad_path: str) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()
    with pytest.raises(PathEscapeError):
        resolve_safe_path(root, bad_path)


def test_resolve_safe_path_rejects_escaping_symlink(tmp_path: Path) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("sensitive", encoding="utf-8")

    link = root / "escape.py"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable in this Windows environment: {exc}")

    with pytest.raises(PathEscapeError):
        resolve_safe_path(root, "escape.py")


async def test_materialize_snapshot_isolation_and_idempotent_cache(tmp_path: Path) -> None:
    source_repo = tmp_path / "source_repo"
    cache_root = tmp_path / "cache"
    repo_id = uuid.uuid4()
    commit_1, commit_2 = _create_fixture_repo(source_repo)

    snap_1 = await materialize_snapshot(
        source_url_or_path=str(source_repo),
        repository_id=repo_id,
        commit_sha=commit_1.upper(),
        cache_root=cache_root,
    )
    assert snap_1 == cache_root / str(repo_id) / commit_1
    assert not (snap_1 / ".git").exists()
    assert (snap_1 / SNAPSHOT_COMPLETE_MARKER).is_file()
    assert (snap_1 / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert iter_python_files(snap_1) == ["app.py", "pkg/__init__.py", "pkg/math_ops.py"]

    snap_2 = await materialize_snapshot(
        source_url_or_path=str(source_repo),
        repository_id=repo_id,
        commit_sha=commit_2,
        cache_root=cache_root,
    )
    assert snap_2 == cache_root / str(repo_id) / commit_2
    assert snap_2 != snap_1
    assert (snap_1 / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (snap_2 / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert iter_python_files(snap_2) == [
        "app.py",
        "extra.py",
        "pkg/__init__.py",
        "pkg/math_ops.py",
    ]

    _remove_tree_readonly_safe(source_repo)
    assert not source_repo.exists()

    snap_1_cached = await materialize_snapshot(
        source_url_or_path=str(source_repo),
        repository_id=repo_id,
        commit_sha=commit_1,
        cache_root=cache_root,
    )
    assert snap_1_cached == snap_1
    assert (snap_1_cached / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"


async def test_materialize_snapshot_missing_commit_leaves_no_partial_dir(tmp_path: Path) -> None:
    source_repo = tmp_path / "source_repo"
    cache_root = tmp_path / "cache"
    repo_id = uuid.uuid4()
    _create_fixture_repo(source_repo)

    missing_sha = "f" * 40
    with pytest.raises(SnapshotCheckoutError):
        await materialize_snapshot(
            source_url_or_path=str(source_repo),
            repository_id=repo_id,
            commit_sha=missing_sha,
            cache_root=cache_root,
        )

    repo_cache_dir = cache_root / str(repo_id)
    assert not (repo_cache_dir / missing_sha).exists()
    assert list(repo_cache_dir.iterdir()) == []


def test_build_git_env_strips_secrets_and_isolates_git_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://secret")
    monkeypatch.setenv("REDIS_URL", "redis://secret")
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gemini-key")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "secret-webhook")
    monkeypatch.setenv("PATH", "/usr/bin")

    env = _build_git_env()
    assert "DATABASE_URL" not in env
    assert "REDIS_URL" not in env
    assert "GEMINI_API_KEY" not in env
    assert "GITHUB_WEBHOOK_SECRET" not in env
    assert env["PATH"] == "/usr/bin"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == ""
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
