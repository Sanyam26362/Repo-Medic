"""Offline adversarial security unit tests for sandbox config, staging, and streaming."""

from __future__ import annotations

import copy
import os
import tempfile
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

import pytest

from repomedic.core.config import SandboxSettings
from repomedic.modules.agent.patching import RunWorkspaceState
from repomedic.modules.indexing.snapshot_store import PathEscapeError
from repomedic.modules.sandbox import (
    DockerSandboxAdapter,
    SandboxSecurityError,
    WorkspaceMaterializationError,
    build_container_create_kwargs,
    stage_execution_workspace,
    validate_container_security_config,
)
from repomedic.modules.sandbox.docker_runner import _decode_bounded, _read_bounded_stream

_COMMIT_SHA = "c" * 40


class _SpyContainer:
    """Minimal fake container returning controlled log chunks without Docker daemon."""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def start(self) -> None:
        pass

    def wait(self, *, timeout: int | float | None = None) -> dict[str, Any]:
        _ = timeout
        return {"StatusCode": 0}

    def logs(
        self,
        *,
        stdout: bool = True,
        stderr: bool = True,
        stream: Literal[True],
        tail: Literal["all"] | int = "all",
    ) -> Iterable[bytes]:
        _ = (stdout, stderr, stream, tail)
        return self._chunks

    def kill(self, signal: str | int | None = None) -> None:
        _ = signal

    def remove(self, *, v: bool = False, link: bool = False, force: bool = False) -> None:
        _ = (v, link, force)


class _SpyContainers:
    def __init__(self) -> None:
        self.create_calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> _SpyContainer:
        self.create_calls.append(kwargs)
        return _SpyContainer(())


class _SpyDockerClient:
    def __init__(self) -> None:
        self._containers = _SpyContainers()

    @property
    def containers(self) -> _SpyContainers:
        return self._containers


def _make_snapshot(tmp_path: Path) -> Path:
    snap = tmp_path / "snapshot"
    (snap / "pkg").mkdir(parents=True)
    (snap / "tests").mkdir(parents=True)
    (snap / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (snap / "pkg" / "real.py").write_text("VALUE = 42\n", encoding="utf-8", newline="\n")
    (snap / "tests" / "test_real.py").write_text(
        "from pkg.real import VALUE\n\ndef test_val() -> None:\n    assert VALUE == 42\n",
        encoding="utf-8",
        newline="\n",
    )
    return snap


def _list_sbx_temp_dirs() -> set[str]:
    tmp_root = Path(tempfile.gettempdir())
    return {p.name for p in tmp_root.glob("repomedic-sbx-*")}


# ---------------------------------------------------------------------------
# 1. Fail-closed validate_container_security_config tamper matrix
# ---------------------------------------------------------------------------


def _base_valid_kwargs(tmp_path: Path) -> tuple[dict[str, Any], Path]:
    snap = tmp_path / "snap"
    staged = tmp_path / "staged"
    snap.mkdir(parents=True, exist_ok=True)
    staged.mkdir(parents=True, exist_ok=True)
    kwargs = build_container_create_kwargs(
        settings=SandboxSettings(),
        staged_dir=staged,
        command=["pytest", "-q"],
        run_id=uuid.uuid4(),
        commit_sha=_COMMIT_SHA,
        snapshot_root=snap,
    )
    return kwargs, snap


@pytest.mark.parametrize(
    ("label", "field", "bad_value"),
    [
        ("privileged_true", "privileged", True),
        ("cap_add_net_raw", "cap_add", ["NET_RAW"]),
        ("devices_dev_null", "devices", ["/dev/null"]),
        ("pid_mode_host", "pid_mode", "host"),
        ("ipc_mode_host", "ipc_mode", "host"),
        ("uts_mode_host", "uts_mode", "host"),
        ("seccomp_unconfined", "security_opt", ["no-new-privileges:true", "seccomp:unconfined"]),
        ("missing_nnp", "security_opt", []),
        ("tmpfs_missing_noexec", "tmpfs", {"/tmp": "rw,nosuid,nodev,size=128m"}),
        ("tmpfs_missing_nosuid", "tmpfs", {"/tmp": "rw,noexec,nodev,size=128m"}),
        ("tmpfs_missing_nodev", "tmpfs", {"/tmp": "rw,noexec,nosuid,size=128m"}),
        ("memswap_mismatch", "memswap_limit", "1024m"),
        ("network_bridge", "network_mode", "bridge"),
        ("user_root", "user", "0:0"),
        ("read_only_false", "read_only", False),
        ("cap_drop_empty", "cap_drop", []),
    ],
)
def test_validate_container_security_config_rejects_tampers(
    tmp_path: Path,
    label: str,
    field: str,
    bad_value: Any,
) -> None:
    _ = label
    kwargs, snap = _base_valid_kwargs(tmp_path)
    tampered = copy.deepcopy(kwargs)
    tampered[field] = bad_value
    with pytest.raises(SandboxSecurityError):
        validate_container_security_config(tampered, snapshot_root=snap)


def test_validate_container_security_config_rejects_mount_and_secret_tampers(
    tmp_path: Path,
) -> None:
    kwargs, snap = _base_valid_kwargs(tmp_path)
    staged_key = next(iter(kwargs["volumes"]))

    # :rw /workspace mount
    rw_mount = copy.deepcopy(kwargs)
    rw_mount["volumes"] = {staged_key: {"bind": "/workspace", "mode": "rw"}}
    with pytest.raises(SandboxSecurityError):
        validate_container_security_config(rw_mount, snapshot_root=snap)

    # Docker socket bind (POSIX & Windows named pipe)
    for sock_path in ("/var/run/docker.sock", "//./pipe/docker_engine"):
        sock_mount = copy.deepcopy(kwargs)
        sock_mount["volumes"] = {sock_path: {"bind": "/workspace", "mode": "ro"}}
        with pytest.raises(SandboxSecurityError):
            validate_container_security_config(sock_mount, snapshot_root=snap)

    # Mounting snapshot_root directly or its parent directory
    for bad_host in (str(snap.resolve()), str(snap.parent.resolve())):
        snap_mount = copy.deepcopy(kwargs)
        snap_mount["volumes"] = {bad_host: {"bind": "/workspace", "mode": "ro"}}
        with pytest.raises(SandboxSecurityError):
            validate_container_security_config(snap_mount, snapshot_root=snap)

    # Secret env leakage
    for secret_key in ("GEMINI_API_KEY", "DATABASE_URL", "GITHUB_WEBHOOK_SECRET"):
        secret_env = copy.deepcopy(kwargs)
        secret_env["environment"][secret_key] = "super-secret"
        with pytest.raises(SandboxSecurityError):
            validate_container_security_config(secret_env, snapshot_root=snap)


# ---------------------------------------------------------------------------
# 2. Pre-container symlink-escape & overlay-escape matrix
# ---------------------------------------------------------------------------


def _try_symlink(target: Path | str, link_path: Path, *, target_is_dir: bool = False) -> None:
    try:
        os.symlink(target, link_path, target_is_directory=target_is_dir)
    except OSError:
        pytest.skip("Symlinks not permitted on this host")


@pytest.mark.parametrize("case", ["file", "dir", "chained", "dangling"])
async def test_symlink_escapes_blocked_before_container_creation(
    tmp_path: Path,
    case: str,
) -> None:
    snap = _make_snapshot(tmp_path)
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET\n", encoding="utf-8", newline="\n")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "cred.txt").write_text("CRED\n", encoding="utf-8", newline="\n")

    if case == "file":
        _try_symlink(os.path.join("..", "outside_secret.txt"), snap / "escape.py")
    elif case == "dir":
        _try_symlink(os.path.join("..", "outside_dir"), snap / "escape_dir", target_is_dir=True)
    elif case == "chained":
        _try_symlink(os.path.join("..", "outside_secret.txt"), snap / "link_b.py")
        _try_symlink("link_b.py", snap / "link_a.py")
    else:
        _try_symlink(os.path.join("..", "does_not_exist_outside"), snap / "dangling.py")

    before_dirs = _list_sbx_temp_dirs()
    with pytest.raises(PathEscapeError), stage_execution_workspace(snapshot_root=snap):
        raise AssertionError("stage_execution_workspace must reject escaping symlink")
    assert _list_sbx_temp_dirs() == before_dirs

    spy_client = _SpyDockerClient()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(), client=spy_client)
    with pytest.raises(PathEscapeError):
        await adapter.run_tests(
            run_id=uuid.uuid4(),
            commit_sha=_COMMIT_SHA,
            stage="repro_patched",
            test_paths=["tests/test_real.py"],
            pytest_args=["-q"],
            timeout_seconds=15,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(),
        )
    assert spy_client.containers.create_calls == []
    assert _list_sbx_temp_dirs() == before_dirs


def test_safe_intra_repo_symlink_is_skipped_safely(tmp_path: Path) -> None:
    snap = _make_snapshot(tmp_path)
    _try_symlink(os.path.join("pkg", "real.py"), snap / "alias.py")

    before_dirs = _list_sbx_temp_dirs()
    with stage_execution_workspace(snapshot_root=snap) as staged:
        assert "alias.py" in staged.skipped_symlinks
        assert not (staged.path / "alias.py").exists()
        assert not (staged.path / "alias.py").is_symlink()
        assert (staged.path / "pkg" / "real.py").is_file()
    assert _list_sbx_temp_dirs() == before_dirs


@pytest.mark.parametrize(
    ("overlay_path", "expected_exc"),
    [
        ("../escape.py", PathEscapeError),
        (".github/workflows/ci.yml", WorkspaceMaterializationError),
        (".git/hooks/post-checkout", WorkspaceMaterializationError),
        (".env", WorkspaceMaterializationError),
        ("sub/../.env", WorkspaceMaterializationError),
    ],
)
async def test_hostile_overlay_paths_blocked_before_container_creation(
    tmp_path: Path,
    overlay_path: str,
    expected_exc: type[Exception],
) -> None:
    snap = _make_snapshot(tmp_path)
    spy_client = _SpyDockerClient()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(), client=spy_client)
    before_dirs = _list_sbx_temp_dirs()

    with pytest.raises(expected_exc):
        await adapter.run_tests(
            run_id=uuid.uuid4(),
            commit_sha=_COMMIT_SHA,
            stage="repro_patched",
            test_paths=["tests/test_real.py"],
            pytest_args=["-q"],
            timeout_seconds=15,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(files={overlay_path: "pwned\n"}),
        )
    assert spy_client.containers.create_calls == []
    assert _list_sbx_temp_dirs() == before_dirs


# ---------------------------------------------------------------------------
# 3. Bounded stream truncation
# ---------------------------------------------------------------------------


def test_read_bounded_stream_caps_huge_output_and_marks_truncation() -> None:
    max_bytes = 4_096
    chunks = [b"A" * 1_024 for _ in range(200)] + [b"TAIL-MARKER"]
    container = _SpyContainer(chunks)

    raw, truncated = _read_bounded_stream(
        container,
        stdout=True,
        stderr=False,
        max_bytes=max_bytes,
    )
    assert truncated is True
    assert len(raw) == max_bytes
    assert raw.endswith(b"TAIL-MARKER")

    decoded = _decode_bounded(raw, truncated=truncated, max_bytes=max_bytes)
    assert decoded.startswith(f"[output truncated to last {max_bytes} bytes]\n")
    assert decoded.endswith("TAIL-MARKER")
    assert len(decoded) <= max_bytes + 128
