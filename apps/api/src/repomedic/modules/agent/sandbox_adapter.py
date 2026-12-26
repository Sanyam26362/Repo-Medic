"""Sandbox adapter protocol, strict pytest/command allowlist validators, and offline mock."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Protocol

from repomedic.modules.agent.patching import RunWorkspaceState
from repomedic.modules.agent.schemas import AllowedCommand, TestStage

_SHELL_META_RE: re.Pattern[str] = re.compile(r"[;&|`$\r\n<>]")
_NODE_ID_SEGMENT_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_\[\],.\-:=+]+$")
_SAFE_K_EXPR_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_ ()\[\]\-]+$")
_MAXFAIL_RE: re.Pattern[str] = re.compile(r"^--maxfail=([1-9]\d{0,3})$")

_ALLOWED_STANDALONE_PYTEST_FLAGS: frozenset[str] = frozenset(
    {"-q", "-v", "-vv", "-x", "--no-header", "-s"}
)
_ALLOWED_TB_VALUES: frozenset[str] = frozenset({"short", "line", "no", "auto"})
_ALLOWED_GIT_STATUS_FLAGS: frozenset[str] = frozenset({"--short", "--porcelain"})
_ALLOWED_GIT_DIFF_FLAGS: frozenset[str] = frozenset({"--stat", "--name-only"})
_ALLOWED_COMMANDS: frozenset[str] = frozenset(
    {"pytest", "python -m py_compile", "git diff", "git status"}
)


class SandboxValidationError(ValueError):
    """Raised when a sandbox test/command invocation violates the strict allowlist."""


@dataclass(frozen=True, slots=True)
class SandboxTestResult:
    """Raw test execution result returned by a `SandboxAdapter` implementation."""

    exit_code: int
    passed: int
    failed: int
    errors: int
    duration_ms: int
    stdout: str
    stderr: str
    timed_out: bool


@dataclass(frozen=True, slots=True)
class SandboxCommandResult:
    """Raw diagnostic command result returned by a `SandboxAdapter` implementation."""

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool


class SandboxAdapter(Protocol):
    """Protocol implemented by MockSandboxAdapter (Phase 3) and Docker runner (Phase 4)."""

    async def run_tests(
        self,
        *,
        run_id: uuid.UUID,
        commit_sha: str,
        stage: TestStage,
        test_paths: Sequence[str],
        pytest_args: Sequence[str],
        timeout_seconds: int,
        snapshot_root: Path,
        workspace_state: RunWorkspaceState,
    ) -> SandboxTestResult: ...

    async def run_command(
        self,
        *,
        run_id: uuid.UUID,
        commit_sha: str,
        command: AllowedCommand,
        args: Sequence[str],
        timeout_seconds: int,
        snapshot_root: Path,
        workspace_state: RunWorkspaceState,
    ) -> SandboxCommandResult: ...


def _reject_control_or_shell_meta(token: str, *, label: str) -> None:
    if "\x00" in token:
        raise SandboxValidationError(f"{label} contains NUL byte: {token!r}")
    if _SHELL_META_RE.search(token) is not None:
        raise SandboxValidationError(f"{label} contains forbidden shell metacharacters: {token!r}")


def _validate_safe_relative_path(
    raw_path: str,
    *,
    label: str,
    allow_pytest_node_id: bool = False,
    require_py_suffix: bool = False,
) -> str:
    if not raw_path or not raw_path.strip():
        raise SandboxValidationError(f"{label} must be non-empty")
    _reject_control_or_shell_meta(raw_path, label=label)
    if raw_path.startswith("-"):
        raise SandboxValidationError(f"{label} must not start with '-': {raw_path!r}")

    file_part = raw_path
    node_segments: list[str] = []
    if allow_pytest_node_id and "::" in raw_path:
        parts = raw_path.split("::")
        file_part = parts[0]
        node_segments = parts[1:]
        if not file_part or any(not seg for seg in node_segments):
            raise SandboxValidationError(f"Invalid pytest node id: {raw_path!r}")
        for seg in node_segments:
            if ".." in seg or _NODE_ID_SEGMENT_RE.fullmatch(seg) is None:
                raise SandboxValidationError(f"Unsafe pytest node id segment: {seg!r}")

    win_path = PureWindowsPath(file_part)
    if (
        file_part.startswith(("/", "\\"))
        or PurePosixPath(file_part).is_absolute()
        or win_path.is_absolute()
        or bool(win_path.drive)
    ):
        raise SandboxValidationError(f"Absolute {label} is not allowed: {raw_path!r}")

    posix_parts = PurePosixPath(file_part.replace("\\", "/")).parts
    win_parts = PureWindowsPath(file_part).parts
    if ".." in posix_parts or ".." in win_parts:
        raise SandboxValidationError(f"Path traversal ('..') is not allowed in {label}")

    if require_py_suffix and not file_part.endswith(".py"):
        raise SandboxValidationError(f"{label} must target a .py file: {raw_path!r}")

    normalized_file = file_part.replace("\\", "/")
    if node_segments:
        return "::".join([normalized_file, *node_segments])
    return normalized_file


def validate_pytest_invocation(
    test_paths: Sequence[str],
    pytest_args: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Validate pytest target paths and strictly allowlisted CLI flags."""
    validated_paths = [
        _validate_safe_relative_path(
            path,
            label="test_path",
            allow_pytest_node_id=True,
        )
        for path in test_paths
    ]

    validated_args: list[str] = []
    idx = 0
    total = len(pytest_args)
    while idx < total:
        arg = pytest_args[idx]
        _reject_control_or_shell_meta(arg, label="pytest_arg")

        if arg in _ALLOWED_STANDALONE_PYTEST_FLAGS:
            validated_args.append(arg)
            idx += 1
            continue

        if arg.startswith("--tb="):
            tb_mode = arg.split("=", 1)[1]
            if tb_mode not in _ALLOWED_TB_VALUES:
                raise SandboxValidationError(f"Unsupported --tb value: {tb_mode!r}")
            validated_args.append(arg)
            idx += 1
            continue

        if _MAXFAIL_RE.fullmatch(arg) is not None:
            validated_args.append(arg)
            idx += 1
            continue

        if arg == "-k":
            if idx + 1 >= total:
                raise SandboxValidationError("'-k' flag requires an expression argument")
            expr = pytest_args[idx + 1]
            _reject_control_or_shell_meta(expr, label="pytest -k expression")
            if (
                not expr.strip()
                or expr.lstrip().startswith("-")
                or _SAFE_K_EXPR_RE.fullmatch(expr) is None
            ):
                raise SandboxValidationError(f"Unsafe pytest -k expression: {expr!r}")
            validated_args.extend([arg, expr])
            idx += 2
            continue

        raise SandboxValidationError(f"Disallowed pytest argument: {arg!r}")

    return validated_paths, validated_args


def validate_command_args(command: str, args: Sequence[str]) -> list[str]:
    """Validate arguments for a strictly allowlisted `run_command` command."""
    if command not in _ALLOWED_COMMANDS:
        raise SandboxValidationError(f"Disallowed command: {command!r}")

    for arg in args:
        _reject_control_or_shell_meta(arg, label="command_arg")

    if command == "git status":
        validated: list[str] = []
        for arg in args:
            if arg not in _ALLOWED_GIT_STATUS_FLAGS:
                raise SandboxValidationError(f"Disallowed git status argument: {arg!r}")
            validated.append(arg)
        return validated

    if command == "git diff":
        validated = []
        for arg in args:
            if arg in _ALLOWED_GIT_DIFF_FLAGS:
                validated.append(arg)
            elif arg.startswith("-"):
                raise SandboxValidationError(f"Disallowed git diff flag: {arg!r}")
            else:
                validated.append(_validate_safe_relative_path(arg, label="git diff path"))
        return validated

    if command == "python -m py_compile":
        if not args:
            raise SandboxValidationError("python -m py_compile requires at least one .py path")
        return [
            _validate_safe_relative_path(
                arg,
                label="py_compile path",
                require_py_suffix=True,
            )
            for arg in args
        ]

    # command == "pytest"
    test_paths: list[str] = []
    flag_args: list[str] = []
    idx = 0
    total = len(args)
    while idx < total:
        arg = args[idx]
        if arg == "-k":
            if idx + 1 >= total:
                raise SandboxValidationError("'-k' flag requires an expression argument")
            flag_args.extend([arg, args[idx + 1]])
            idx += 2
        elif arg.startswith("-"):
            flag_args.append(arg)
            idx += 1
        else:
            test_paths.append(arg)
            idx += 1

    clean_paths, clean_flags = validate_pytest_invocation(test_paths, flag_args)
    return [*clean_flags, *clean_paths]


@dataclass(frozen=True, slots=True)
class RecordedTestCall:
    """Recorded invocation of `MockSandboxAdapter.run_tests`."""

    run_id: uuid.UUID
    commit_sha: str
    stage: TestStage
    test_paths: tuple[str, ...]
    pytest_args: tuple[str, ...]
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class RecordedCommandCall:
    """Recorded invocation of `MockSandboxAdapter.run_command`."""

    run_id: uuid.UUID
    commit_sha: str
    command: AllowedCommand
    args: tuple[str, ...]
    timeout_seconds: int


@dataclass(slots=True)
class MockSandboxAdapter:
    """Deterministic offline `SandboxAdapter` used prior to Phase 4 Docker SDK execution."""

    default_test_result: SandboxTestResult = field(
        default_factory=lambda: SandboxTestResult(
            exit_code=0,
            passed=1,
            failed=0,
            errors=0,
            duration_ms=15,
            stdout="1 passed in 0.01s\n",
            stderr="",
            timed_out=False,
        )
    )
    default_command_result: SandboxCommandResult = field(
        default_factory=lambda: SandboxCommandResult(
            exit_code=0,
            stdout="ok\n",
            stderr="",
            duration_ms=10,
            timed_out=False,
        )
    )
    test_results_by_stage: dict[TestStage, SandboxTestResult] = field(default_factory=dict)
    command_results_by_command: dict[AllowedCommand, SandboxCommandResult] = field(
        default_factory=dict
    )
    on_run_tests: Callable[[RecordedTestCall, RunWorkspaceState], SandboxTestResult] | None = None
    on_run_command: (
        Callable[[RecordedCommandCall, RunWorkspaceState], SandboxCommandResult] | None
    ) = None
    test_calls: list[RecordedTestCall] = field(default_factory=list)
    command_calls: list[RecordedCommandCall] = field(default_factory=list)

    async def run_tests(
        self,
        *,
        run_id: uuid.UUID,
        commit_sha: str,
        stage: TestStage,
        test_paths: Sequence[str],
        pytest_args: Sequence[str],
        timeout_seconds: int,
        workspace_state: RunWorkspaceState,
        snapshot_root: Path | None = None,
    ) -> SandboxTestResult:
        _ = snapshot_root
        call = RecordedTestCall(
            run_id=run_id,
            commit_sha=commit_sha,
            stage=stage,
            test_paths=tuple(test_paths),
            pytest_args=tuple(pytest_args),
            timeout_seconds=timeout_seconds,
        )
        self.test_calls.append(call)
        if self.on_run_tests is not None:
            return self.on_run_tests(call, workspace_state)
        return self.test_results_by_stage.get(stage, self.default_test_result)

    async def run_command(
        self,
        *,
        run_id: uuid.UUID,
        commit_sha: str,
        command: AllowedCommand,
        args: Sequence[str],
        timeout_seconds: int,
        workspace_state: RunWorkspaceState,
        snapshot_root: Path | None = None,
    ) -> SandboxCommandResult:
        _ = snapshot_root
        call = RecordedCommandCall(
            run_id=run_id,
            commit_sha=commit_sha,
            command=command,
            args=tuple(args),
            timeout_seconds=timeout_seconds,
        )
        self.command_calls.append(call)
        if self.on_run_command is not None:
            return self.on_run_command(call, workspace_state)
        return self.command_results_by_command.get(command, self.default_command_result)
