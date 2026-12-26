"""Ephemeral per-execution workspace materializer for hardened sandbox runs.

Copies an immutable `snapshot_root` into an isolated temporary directory without ever mutating
`snapshot_root`, blocks escaping symlinks and protected-path overlay entries, optionally initializes
a clean baseline `.git` repo for `git status`/`git diff`, and guarantees cleanup on exit.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from repomedic.modules.agent.patching import RunWorkspaceState, is_protected_path
from repomedic.modules.indexing.snapshot_store import PathEscapeError, resolve_safe_path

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
    "LANG",
    "LC_ALL",
)


class WorkspaceMaterializationError(ValueError):
    """Raised when staging an ephemeral sandbox workspace fails safety checks or setup."""


@dataclass(frozen=True, slots=True)
class StagedWorkspace:
    """Handle to an ephemeral host directory mounted read-only as `/workspace`."""

    path: Path
    skipped_symlinks: tuple[str, ...] = ()

    def cleanup(self) -> None:
        """Remove the staged directory tree safely across POSIX and Windows."""
        _remove_tree(self.path)


def _handle_rmtree_error(
    func: Any,
    path: str,
    exc: BaseException,
) -> None:
    if isinstance(exc, PermissionError):
        os.chmod(path, stat.S_IWRITE)
        func(path)
        return
    raise exc


def _remove_tree(path: Path) -> None:
    if path.exists() or path.is_symlink():
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path, onexc=_handle_rmtree_error)


def _build_git_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _ALLOWED_GIT_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


def _run_host_git(
    repo_dir: Path,
    args: Sequence[str],
    *,
    hooks_dir: Path,
    timeout_seconds: float,
) -> None:
    cmd = [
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
        "-c",
        "core.fileMode=false",
        "-C",
        str(repo_dir),
        *args,
    ]
    try:
        completed = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=_build_git_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceMaterializationError(
            f"Failed to initialize ephemeral git baseline: {exc}"
        ) from exc

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise WorkspaceMaterializationError(
            f"Ephemeral git baseline command failed (exit {completed.returncode}): {detail}"
        )


def _init_git_baseline(staged_dir: Path, *, timeout_seconds: float) -> None:
    with tempfile.TemporaryDirectory(prefix="repomedic-sbx-hooks-") as empty_hooks:
        hooks_dir = Path(empty_hooks)
        _run_host_git(
            staged_dir,
            ["init", "--quiet"],
            hooks_dir=hooks_dir,
            timeout_seconds=timeout_seconds,
        )
        _run_host_git(
            staged_dir,
            ["config", "core.fileMode", "false"],
            hooks_dir=hooks_dir,
            timeout_seconds=timeout_seconds,
        )
        _run_host_git(
            staged_dir,
            ["config", "core.autocrlf", "false"],
            hooks_dir=hooks_dir,
            timeout_seconds=timeout_seconds,
        )
        _run_host_git(
            staged_dir,
            ["add", "-A"],
            hooks_dir=hooks_dir,
            timeout_seconds=timeout_seconds,
        )
        _run_host_git(
            staged_dir,
            [
                "-c",
                "user.name=RepoMedic",
                "-c",
                "user.email=repomedic@local",
                "commit",
                "--quiet",
                "--no-verify",
                "--allow-empty",
                "-m",
                "baseline",
            ],
            hooks_dir=hooks_dir,
            timeout_seconds=timeout_seconds,
        )


def _check_symlink_safety(link_path: Path, root_resolved: Path) -> str:
    rel = link_path.relative_to(root_resolved).as_posix()
    try:
        resolved = link_path.resolve(strict=False)
    except OSError as exc:
        raise PathEscapeError(f"Unable to resolve symlink {rel!r} safely: {exc}") from exc
    if not resolved.is_relative_to(root_resolved):
        raise PathEscapeError(
            f"Symlink {rel!r} escapes snapshot root {root_resolved}"
        )
    return rel


def _copy_snapshot_tree(root_resolved: Path, staged_dir: Path) -> tuple[str, ...]:
    skipped_symlinks: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root_resolved, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        rel_dir = current_dir.relative_to(root_resolved)
        dst_dir = staged_dir / rel_dir
        dst_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(dst_dir, 0o755)

        safe_dirnames: list[str] = []
        for dirname in sorted(dirnames):
            if dirname.lower() == ".git":
                continue
            candidate_dir = current_dir / dirname
            if candidate_dir.is_symlink():
                skipped_symlinks.append(_check_symlink_safety(candidate_dir, root_resolved))
                continue
            safe_dirnames.append(dirname)
        dirnames[:] = safe_dirnames

        for filename in sorted(filenames):
            src_file = current_dir / filename
            if src_file.is_symlink():
                skipped_symlinks.append(_check_symlink_safety(src_file, root_resolved))
                continue
            dst_file = dst_dir / filename
            shutil.copyfile(src_file, dst_file)
            if os.name != "nt":
                os.chmod(dst_file, 0o644)

    return tuple(skipped_symlinks)


def _validate_overlay_path(
    staged_resolved: Path,
    raw_path: str,
    protected_paths: Sequence[str],
) -> tuple[str, Path]:
    if not raw_path or "\x00" in raw_path:
        raise PathEscapeError(f"Unsafe overlay path: {raw_path!r}")
    normalized_raw = PurePosixPath(raw_path.replace("\\", "/")).as_posix()
    if is_protected_path(normalized_raw, protected_paths):
        raise WorkspaceMaterializationError(f"Protected path blocked in overlay: {raw_path!r}")

    target = resolve_safe_path(staged_resolved, raw_path)
    canonical_rel = target.relative_to(staged_resolved).as_posix()
    if canonical_rel in ("", "."):
        raise PathEscapeError(f"Overlay path must not target workspace root: {raw_path!r}")
    if is_protected_path(canonical_rel, protected_paths):
        raise WorkspaceMaterializationError(
            f"Protected path blocked in overlay: {canonical_rel!r}"
        )
    return canonical_rel, target


def _apply_overlay_to_staged(
    staged_dir: Path,
    workspace_state: RunWorkspaceState,
    protected_paths: Sequence[str],
) -> None:
    staged_resolved = staged_dir.resolve()

    validated_deletes: list[Path] = []
    for raw_path in sorted(workspace_state.deleted_files):
        _, target = _validate_overlay_path(staged_resolved, raw_path, protected_paths)
        validated_deletes.append(target)

    validated_writes: list[tuple[Path, str]] = []
    for raw_path, content in sorted(workspace_state.files.items()):
        _, target = _validate_overlay_path(staged_resolved, raw_path, protected_paths)
        validated_writes.append((target, content))

    for target in validated_deletes:
        if target.is_dir() and not target.is_symlink():
            raise WorkspaceMaterializationError(f"Overlay cannot delete directory: {target}")
        target.unlink(missing_ok=True)

    for target, content in validated_writes:
        target.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            parent = target.parent
            while parent != staged_resolved and parent.is_relative_to(staged_resolved):
                os.chmod(parent, 0o755)
                parent = parent.parent
        target.write_text(content.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
        if os.name != "nt":
            os.chmod(target, 0o644)


@contextmanager
def stage_execution_workspace(
    *,
    snapshot_root: Path,
    workspace_state: RunWorkspaceState | None = None,
    apply_overlay: bool = False,
    protected_paths: Sequence[str] = (),
    init_git_baseline: bool = False,
    git_timeout_seconds: float = 30.0,
) -> Iterator[StagedWorkspace]:
    """Create an isolated temporary copy of `snapshot_root` and guarantee cleanup on exit."""
    root_resolved = snapshot_root.resolve()
    if not root_resolved.is_dir():
        raise WorkspaceMaterializationError(f"snapshot_root does not exist: {snapshot_root}")

    staged_dir = Path(tempfile.mkdtemp(prefix="repomedic-sbx-"))
    if os.name != "nt":
        os.chmod(staged_dir, 0o755)

    try:
        skipped = _copy_snapshot_tree(root_resolved, staged_dir)
        if init_git_baseline:
            _init_git_baseline(staged_dir, timeout_seconds=git_timeout_seconds)
        if apply_overlay and workspace_state is not None:
            _apply_overlay_to_staged(staged_dir, workspace_state, protected_paths)
        yield StagedWorkspace(path=staged_dir, skipped_symlinks=skipped)
    finally:
        _remove_tree(staged_dir)
