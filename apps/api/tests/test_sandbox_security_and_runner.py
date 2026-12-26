"""Offline unit tests for Phase 4 Slice 4.1 sandbox security, workspace, parser, and runner."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

import pytest
import requests.exceptions
from pydantic import ValidationError

from repomedic.core.config import SandboxSettings
from repomedic.modules.agent.patching import RunWorkspaceState, is_protected_path
from repomedic.modules.agent.sandbox_adapter import SandboxValidationError
from repomedic.modules.indexing.snapshot_store import PathEscapeError
from repomedic.modules.sandbox import (
    MINIMAL_CONTAINER_ENV,
    SANDBOX_COMMIT_SHA_LABEL,
    SANDBOX_LABEL_KEY,
    SANDBOX_RUN_ID_LABEL,
    SANDBOX_USER,
    TIMEOUT_EXIT_CODE,
    DockerSandboxAdapter,
    SandboxSecurityError,
    SandboxSecurityProfile,
    WorkspaceMaterializationError,
    build_container_create_kwargs,
    parse_pytest_counts,
    stage_execution_workspace,
    validate_container_security_config,
)

COMMIT_SHA = "a" * 40


def _make_snapshot(tmp_path: Path) -> Path:
    snap = tmp_path / "snapshot"
    (snap / "pkg").mkdir(parents=True)
    (snap / "tests").mkdir(parents=True)
    (snap / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (snap / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
        newline="\n",
    )
    (snap / "tests" / "test_calc.py").write_text(
        "from pkg.calc import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    return snap


# ---------------------------------------------------------------------------
# SandboxSettings hardening
# ---------------------------------------------------------------------------


def test_sandbox_settings_defaults_are_hardened() -> None:
    settings = SandboxSettings()
    assert settings.network_mode == "none"
    assert settings.read_only_rootfs is True
    assert settings.cpu_quota == 100_000
    assert settings.pids_limit == 128
    assert settings.timeout_seconds == 120


@pytest.mark.parametrize(
    ("env_key", "env_val"),
    [
        ("SANDBOX_READ_ONLY_ROOTFS", "false"),
        ("SANDBOX_NETWORK_MODE", "bridge"),
        ("SANDBOX_PIDS_LIMIT", "0"),
        ("SANDBOX_PIDS_LIMIT", "2048"),
        ("SANDBOX_CPU_QUOTA", "0"),
        ("SANDBOX_CPU_QUOTA", "-10"),
        ("SANDBOX_TIMEOUT_SECONDS", "0"),
        ("SANDBOX_TIMEOUT_SECONDS", "301"),
    ],
)
def test_sandbox_settings_rejects_unsafe_env_values(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    env_val: str,
) -> None:
    monkeypatch.setenv(env_key, env_val)
    with pytest.raises(ValidationError):
        SandboxSettings()


# ---------------------------------------------------------------------------
# Protected path hardening (.git)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".git",
        ".git/config",
        ".git/hooks/pre-commit",
        "sub/.git/HEAD",
        "SUB/.GIT/config",
        r"sub\.git\HEAD",
        ".github/workflows/ci.yml",
        "Dockerfile",
        "Dockerfile.dev",
        "docker/Dockerfile",
        ".env",
        ".env.local",
        "services/.env.prod",
    ],
)
def test_is_protected_path_blocks_git_and_sensitive_files(path: str) -> None:
    assert is_protected_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        ".gitignore",
        "src/.gitkeep",
        "pkg/calc.py",
        "tests/test_calc.py",
        "docs/github_notes.md",
    ],
)
def test_is_protected_path_allows_normal_repo_files(path: str) -> None:
    assert is_protected_path(path) is False


# ---------------------------------------------------------------------------
# SandboxSecurityProfile & validate_container_security_config
# ---------------------------------------------------------------------------


def test_build_container_create_kwargs_enforces_all_invariants(tmp_path: Path) -> None:
    snap = _make_snapshot(tmp_path)
    staged = tmp_path / "staged"
    staged.mkdir()
    run_id = uuid.uuid4()
    settings = SandboxSettings()

    kwargs = build_container_create_kwargs(
        settings=settings,
        staged_dir=staged,
        command=["pytest", "-q"],
        run_id=run_id,
        commit_sha=COMMIT_SHA.upper(),
        snapshot_root=snap,
    )

    assert kwargs["network_mode"] == "none"
    assert kwargs["user"] == SANDBOX_USER
    assert kwargs["read_only"] is True
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["cpu_period"] == 100_000
    assert kwargs["cpu_quota"] == settings.cpu_quota
    assert kwargs["mem_limit"] == settings.memory_limit
    assert kwargs["memswap_limit"] == settings.memory_limit
    assert kwargs["pids_limit"] == settings.pids_limit
    assert kwargs["tmpfs"] == {"/tmp": f"rw,noexec,nosuid,nodev,size={settings.tmpfs_size}"}
    assert kwargs["volumes"] == {str(staged.resolve()): {"bind": "/workspace", "mode": "ro"}}
    assert kwargs["environment"] == dict(MINIMAL_CONTAINER_ENV)
    assert kwargs["labels"] == {
        SANDBOX_LABEL_KEY: "true",
        SANDBOX_RUN_ID_LABEL: str(run_id),
        SANDBOX_COMMIT_SHA_LABEL: COMMIT_SHA,
    }
    assert kwargs["detach"] is True
    assert kwargs["tty"] is False
    assert kwargs["stdin_open"] is False

    # Re-validation succeeds cleanly.
    validate_container_security_config(kwargs, snapshot_root=snap)


def test_security_profile_rejects_bad_tmpfs_size_injection() -> None:
    with pytest.raises(SandboxSecurityError):
        SandboxSecurityProfile(image="repomedic-sandbox-python:latest", tmpfs_size="128m,exec")


@pytest.mark.parametrize(
    ("mutator_name", "mutation"),
    [
        ("network_bridge", lambda k: k.__setitem__("network_mode", "bridge")),
        ("read_only_false", lambda k: k.__setitem__("read_only", False)),
        ("cap_drop_missing", lambda k: k.__setitem__("cap_drop", [])),
        ("cap_drop_partial", lambda k: k.__setitem__("cap_drop", ["NET_RAW"])),
        ("missing_nnp", lambda k: k.__setitem__("security_opt", [])),
        (
            "seccomp_unconfined",
            lambda k: k.__setitem__(
                "security_opt", ["no-new-privileges:true", "seccomp:unconfined"]
            ),
        ),
        ("root_user", lambda k: k.__setitem__("user", "0:0")),
        ("named_root_user", lambda k: k.__setitem__("user", "root")),
        ("privileged_true", lambda k: k.__setitem__("privileged", True)),
        (
            "docker_sock_mount",
            lambda k: k.__setitem__(
                "volumes", {"/var/run/docker.sock": {"bind": "/workspace", "mode": "ro"}}
            ),
        ),
        (
            "windows_pipe_mount",
            lambda k: k.__setitem__(
                "volumes", {"//./pipe/docker_engine": {"bind": "/workspace", "mode": "ro"}}
            ),
        ),
        (
            "writable_workspace",
            lambda k: k.__setitem__(
                "volumes", {"/tmp/staged": {"bind": "/workspace", "mode": "rw"}}
            ),
        ),
        (
            "extra_mounts",
            lambda k: k.__setitem__("mounts", [{"target": "/etc"}]),
        ),
        (
            "secret_env_database_url",
            lambda k: k.__setitem__(
                "environment",
                {**MINIMAL_CONTAINER_ENV, "DATABASE_URL": "postgresql://secret"},
            ),
        ),
        (
            "secret_env_gemini",
            lambda k: k.__setitem__(
                "environment",
                {**MINIMAL_CONTAINER_ENV, "GEMINI_API_KEY": "super-secret"},
            ),
        ),
        (
            "swap_escape",
            lambda k: k.__setitem__("memswap_limit", "1024m"),
        ),
        (
            "tmpfs_exec",
            lambda k: k.__setitem__("tmpfs", {"/tmp": "rw,exec,nosuid,nodev,size=128m"}),
        ),
        (
            "tmpfs_missing_noexec",
            lambda k: k.__setitem__("tmpfs", {"/tmp": "rw,nosuid,nodev,size=128m"}),
        ),
        ("pids_zero", lambda k: k.__setitem__("pids_limit", 0)),
        ("shell_string_command", lambda k: k.__setitem__("command", "pytest -q")),
        ("bad_label", lambda k: k.__setitem__("labels", {SANDBOX_LABEL_KEY: "false"})),
    ],
)
def test_validate_container_security_config_rejects_violations(
    tmp_path: Path,
    mutator_name: str,
    mutation: Any,
) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    kwargs = build_container_create_kwargs(
        settings=SandboxSettings(),
        staged_dir=staged,
        command=["pytest", "-q"],
        run_id=uuid.uuid4(),
        commit_sha=COMMIT_SHA,
    )
    mutation(kwargs)
    with pytest.raises(SandboxSecurityError, match="."):
        validate_container_security_config(kwargs)


def test_validate_container_security_config_blocks_mounting_snapshot_root(tmp_path: Path) -> None:
    snap = _make_snapshot(tmp_path)
    with pytest.raises(SandboxSecurityError, match="snapshot_root"):
        build_container_create_kwargs(
            settings=SandboxSettings(),
            staged_dir=snap,
            command=["pytest"],
            run_id=uuid.uuid4(),
            commit_sha=COMMIT_SHA,
            snapshot_root=snap,
        )


# ---------------------------------------------------------------------------
# Workspace materializer
# ---------------------------------------------------------------------------


def test_workspace_overlay_never_mutates_snapshot_and_cleans_up(tmp_path: Path) -> None:
    snap = _make_snapshot(tmp_path)
    orig_calc = (snap / "pkg" / "calc.py").read_text(encoding="utf-8")
    overlay = RunWorkspaceState(
        files={
            "pkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "pkg/new_mod.py": "VALUE = 42\n",
        },
        deleted_files={"tests/test_calc.py"},
    )

    staged_path: Path | None = None
    with stage_execution_workspace(
        snapshot_root=snap,
        workspace_state=overlay,
        apply_overlay=True,
        init_git_baseline=True,
    ) as staged:
        staged_path = staged.path
        assert (staged.path / ".git").is_dir()
        assert "a + b" in (staged.path / "pkg" / "calc.py").read_text(encoding="utf-8")
        assert (staged.path / "pkg" / "new_mod.py").is_file()
        assert not (staged.path / "tests" / "test_calc.py").exists()

    assert staged_path is not None
    assert not staged_path.exists()
    assert (snap / "pkg" / "calc.py").read_text(encoding="utf-8") == orig_calc
    assert (snap / "tests" / "test_calc.py").is_file()
    assert not (snap / "pkg" / "new_mod.py").exists()


@pytest.mark.parametrize(
    "bad_path",
    [".git/config", ".github/workflows/ci.yml", ".env", "Dockerfile"],
)
def test_workspace_blocks_protected_overlay_entries_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_path: str,
) -> None:
    snap = _make_snapshot(tmp_path)
    temp_root = tmp_path / "temp_root"
    temp_root.mkdir()
    monkeypatch.setenv("TMP", str(temp_root))
    monkeypatch.setenv("TEMP", str(temp_root))
    monkeypatch.setenv("TMPDIR", str(temp_root))

    overlay = RunWorkspaceState(files={bad_path: "evil\n"})
    with (
        pytest.raises(WorkspaceMaterializationError, match="Protected path"),
        stage_execution_workspace(
            snapshot_root=snap,
            workspace_state=overlay,
            apply_overlay=True,
        ),
    ):
        pass

    assert list(temp_root.iterdir()) == []


def test_workspace_blocks_escaping_symlink_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = _make_snapshot(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = snap / "pkg" / "escape.py"
    try:
        os.symlink(outside, link)
    except OSError as exc:
        pytest.skip(f"Host OS does not allow creating symlinks: {exc}")

    temp_root = tmp_path / "temp_root"
    temp_root.mkdir()
    monkeypatch.setenv("TMP", str(temp_root))
    monkeypatch.setenv("TEMP", str(temp_root))
    monkeypatch.setenv("TMPDIR", str(temp_root))

    with (
        pytest.raises(PathEscapeError, match="escapes snapshot root"),
        stage_execution_workspace(snapshot_root=snap),
    ):
        pass

    assert list(temp_root.iterdir()) == []


# ---------------------------------------------------------------------------
# Pytest summary parser
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stdout", "stderr", "exit_code", "expected"),
    [
        ("1 passed in 0.01s\n", "", 0, (1, 0, 0)),
        ("==== 4 passed, 2 warnings in 0.25s ====\n", "", 0, (4, 0, 0)),
        ("2 failed, 1 passed in 0.12s\n", "", 1, (1, 2, 0)),
        ("==== 1 error in 0.05s ====\n", "", 2, (0, 0, 1)),
        (
            "3 passed, 1 failed, 2 errors, 1 skipped in 0.40s\n",
            "",
            1,
            (3, 1, 2),
        ),
        ("no tests ran in 0.01s\n", "", 5, (0, 0, 0)),
        ("", "", 5, (0, 0, 0)),
        (
            "!!! Interrupted: 2 errors during collection !!!\n",
            "",
            2,
            (0, 0, 2),
        ),
        (
            "ERROR collecting tests/test_bad.py\nERROR collecting tests/test_other.py\n",
            "",
            2,
            (0, 0, 2),
        ),
        (
            "\x1b[32m2 passed\x1b[0m, \x1b[31m1 failed\x1b[0m in 0.08s\n",
            "",
            1,
            (2, 1, 0),
        ),
    ],
)
def test_parse_pytest_counts(
    stdout: str,
    stderr: str,
    exit_code: int,
    expected: tuple[int, int, int],
) -> None:
    assert parse_pytest_counts(stdout, stderr, exit_code=exit_code) == expected


# ---------------------------------------------------------------------------
# DockerSandboxAdapter offline tests with fake Docker client
# ---------------------------------------------------------------------------


class _FakeContainer:
    def __init__(
        self,
        *,
        status_code: int = 0,
        stdout_chunks: Iterable[bytes] = (b"1 passed in 0.01s\n",),
        stderr_chunks: Iterable[bytes] = (b"",),
        wait_exc: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.stdout_chunks = list(stdout_chunks)
        self.stderr_chunks = list(stderr_chunks)
        self.wait_exc = wait_exc
        self.started = False
        self.killed = False
        self.removed_force: bool | None = None
        self.wait_timeout: int | float | None = None

    def start(self) -> None:
        self.started = True

    def wait(self, *, timeout: int | float | None = None) -> dict[str, Any]:
        self.wait_timeout = timeout
        if self.wait_exc is not None:
            raise self.wait_exc
        return {"StatusCode": self.status_code}

    def logs(
        self,
        *,
        stdout: bool = True,
        stderr: bool = True,
        stream: Literal[True],
        tail: Literal["all"] | int = "all",
    ) -> bytes | Iterable[bytes]:
        _ = (stream, tail)
        if stdout and not stderr:
            return iter(self.stdout_chunks)
        if stderr and not stdout:
            return iter(self.stderr_chunks)
        return iter(self.stdout_chunks + self.stderr_chunks)

    def kill(self, signal: str | int | None = None) -> None:
        _ = signal
        self.killed = True

    def remove(self, *, v: bool = False, link: bool = False, force: bool = False) -> None:
        _ = (v, link)
        self.removed_force = force


class _FakeContainers:
    def __init__(self, container: _FakeContainer) -> None:
        self.container = container
        self.last_create_kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> _FakeContainer:
        self.last_create_kwargs = dict(kwargs)
        return self.container


class _FakeDockerClient:
    def __init__(self, container: _FakeContainer) -> None:
        self.containers = _FakeContainers(container)


async def test_docker_adapter_builds_hardened_kwargs_and_truncates_logs(tmp_path: Path) -> None:
    snap = _make_snapshot(tmp_path)
    huge_stdout = [b"x" * 2000 + b"\n", b"1 passed in 0.02s\n"]
    fake_container = _FakeContainer(status_code=0, stdout_chunks=huge_stdout)
    fake_client = _FakeDockerClient(fake_container)
    adapter = DockerSandboxAdapter(
        settings=SandboxSettings(timeout_seconds=30),
        client=fake_client,
        max_stream_bytes=1024,
    )

    result = await adapter.run_tests(
        run_id=uuid.uuid4(),
        commit_sha=COMMIT_SHA,
        stage="repro_patched",
        test_paths=["tests/test_calc.py"],
        pytest_args=["-q"],
        timeout_seconds=60,
        snapshot_root=snap,
        workspace_state=RunWorkspaceState(),
    )

    assert result.exit_code == 0
    assert result.passed == 1
    assert result.failed == 0
    assert result.errors == 0
    assert result.timed_out is False
    assert "truncated to last 1024 bytes" in result.stdout
    assert "1 passed in 0.02s" in result.stdout
    assert fake_container.started is True
    assert fake_container.wait_timeout == 30  # clamped to settings.timeout_seconds
    assert fake_container.killed is True
    assert fake_container.removed_force is True

    kwargs = fake_client.containers.last_create_kwargs
    assert kwargs["command"] == ["pytest", "-q", "tests/test_calc.py"]
    assert kwargs["network_mode"] == "none"
    assert kwargs["user"] == "10001:10001"
    assert kwargs["read_only"] is True
    assert kwargs["environment"] == dict(MINIMAL_CONTAINER_ENV)


@pytest.mark.parametrize(
    "exc",
    [
        requests.exceptions.ReadTimeout("read timed out"),
        TimeoutError("timed out"),
    ],
)
async def test_docker_adapter_timeout_kills_and_removes_container(
    tmp_path: Path,
    exc: Exception,
) -> None:
    snap = _make_snapshot(tmp_path)
    fake_container = _FakeContainer(wait_exc=exc)
    fake_client = _FakeDockerClient(fake_container)
    adapter = DockerSandboxAdapter(client=fake_client)

    result = await adapter.run_tests(
        run_id=uuid.uuid4(),
        commit_sha=COMMIT_SHA,
        stage="repro_base",
        test_paths=["tests/test_calc.py"],
        pytest_args=[],
        timeout_seconds=2,
        snapshot_root=snap,
        workspace_state=RunWorkspaceState(),
    )

    assert result.timed_out is True
    assert result.exit_code == TIMEOUT_EXIT_CODE
    assert fake_container.killed is True
    assert fake_container.removed_force is True


async def test_docker_adapter_defense_in_depth_validation_and_git_diff_separator(
    tmp_path: Path,
) -> None:
    snap = _make_snapshot(tmp_path)
    fake_container = _FakeContainer(status_code=0, stdout_chunks=(b"pkg/calc.py | 2 +-\n",))
    fake_client = _FakeDockerClient(fake_container)
    adapter = DockerSandboxAdapter(client=fake_client)

    with pytest.raises(SandboxValidationError):
        await adapter.run_tests(
            run_id=uuid.uuid4(),
            commit_sha=COMMIT_SHA,
            stage="repro_base",
            test_paths=["tests/test_calc.py"],
            pytest_args=["-o", "cache_dir=/evil"],
            timeout_seconds=10,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(),
        )

    with pytest.raises(SandboxValidationError):
        await adapter.run_command(
            run_id=uuid.uuid4(),
            commit_sha=COMMIT_SHA,
            command="git diff",
            args=["--stat;rm"],
            timeout_seconds=10,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(),
        )

    await adapter.run_command(
        run_id=uuid.uuid4(),
        commit_sha=COMMIT_SHA,
        command="git diff",
        args=["--stat", "pkg/calc.py"],
        timeout_seconds=10,
        snapshot_root=snap,
        workspace_state=RunWorkspaceState(),
    )
    argv = fake_client.containers.last_create_kwargs["command"]
    assert argv[:2] == ["git", "--no-optional-locks"]
    assert "core.hooksPath=/dev/null" in argv
    assert "safe.directory=/workspace" in argv
    assert argv[-3:] == ["--stat", "--", "pkg/calc.py"]
