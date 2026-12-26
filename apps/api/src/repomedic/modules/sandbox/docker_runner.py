"""Hardened Docker SDK implementation of `SandboxAdapter` (ARCHITECTURE.md §7)."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

import docker
import requests.exceptions
import structlog
from docker.errors import APIError, NotFound
from docker.models.containers import Container
from opentelemetry.trace import StatusCode

from repomedic.core.alerts import AlertDispatcher, emit_alert
from repomedic.core.config import SandboxSettings
from repomedic.core.db import ComponentHealth
from repomedic.core.telemetry import get_tracer, safe_span_attributes
from repomedic.modules.agent.patching import RunWorkspaceState
from repomedic.modules.agent.sandbox_adapter import (
    SandboxCommandResult,
    SandboxTestResult,
    SandboxValidationError,
    validate_command_args,
    validate_pytest_invocation,
)
from repomedic.modules.agent.schemas import AllowedCommand, TestStage
from repomedic.modules.indexing.snapshot_store import validate_commit_sha
from repomedic.modules.repos.models import DEFAULT_PROTECTED_PATHS
from repomedic.modules.sandbox.pytest_parser import parse_pytest_counts
from repomedic.modules.sandbox.security import build_container_create_kwargs
from repomedic.modules.sandbox.verifier import extract_test_only_workspace
from repomedic.modules.sandbox.workspace import stage_execution_workspace

MAX_STREAM_BYTES: int = 256_000
TIMEOUT_EXIT_CODE: int = 124

_logger = structlog.get_logger(__name__)
_tracer = get_tracer("repomedic.sandbox")


class DockerContainerProtocol(Protocol):
    """Minimal structural protocol over a Docker SDK container object."""

    def start(self) -> Any: ...

    def wait(self, *, timeout: int | float | None = None) -> dict[str, Any]: ...

    def logs(
        self,
        *,
        stdout: bool = True,
        stderr: bool = True,
        stream: Literal[True],
        tail: Literal["all"] | int = "all",
    ) -> bytes | Iterable[bytes]: ...

    def kill(self, signal: str | int | None = None) -> Any: ...

    def remove(self, *, v: bool = False, link: bool = False, force: bool = False) -> Any: ...


class DockerContainersCollectionProtocol(Protocol):
    """Minimal structural protocol over `docker.DockerClient.containers`."""

    def create(self, **kwargs: Any) -> DockerContainerProtocol: ...


class DockerClientProtocol(Protocol):
    """Minimal structural protocol over `docker.DockerClient`."""

    @property
    def containers(self) -> DockerContainersCollectionProtocol: ...


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, requests.exceptions.Timeout)):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        msg = str(exc).lower()
        return "timed out" in msg or "read timeout" in msg
    return False


def _read_bounded_stream(
    container: DockerContainerProtocol | Container,
    *,
    stdout: bool,
    stderr: bool,
    max_bytes: int,
) -> tuple[bytes, bool]:
    raw_or_stream = container.logs(stdout=stdout, stderr=stderr, stream=True)
    if isinstance(raw_or_stream, (bytes, bytearray)):
        raw = bytes(raw_or_stream)
        if len(raw) > max_bytes:
            return raw[-max_bytes:], True
        return raw, False

    buf = bytearray()
    truncated = False
    try:
        for chunk in raw_or_stream:
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > max_bytes:
                truncated = True
                del buf[: len(buf) - max_bytes]
    finally:
        close_fn = getattr(raw_or_stream, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()
    return bytes(buf), truncated


def _decode_bounded(raw: bytes, *, truncated: bool, max_bytes: int) -> str:
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        return f"[output truncated to last {max_bytes} bytes]\n{text}"
    return text


def _build_test_argv(
    test_paths: Sequence[str],
    pytest_args: Sequence[str],
) -> list[str]:
    clean_paths, clean_args = validate_pytest_invocation(test_paths, pytest_args)
    return ["pytest", *clean_args, *clean_paths]


def _build_command_argv(command: AllowedCommand, args: Sequence[str]) -> list[str]:
    clean_args = validate_command_args(command, args)
    if command == "pytest":
        return ["pytest", *clean_args]
    if command == "python -m py_compile":
        return ["python", "-m", "py_compile", *clean_args]
    if command == "git status":
        return [
            "git",
            "--no-optional-locks",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "safe.directory=/workspace",
            "-c",
            "core.fileMode=false",
            "status",
            *clean_args,
        ]
    # command == "git diff"
    flag_args = [arg for arg in clean_args if arg.startswith("-")]
    path_args = [arg for arg in clean_args if not arg.startswith("-")]
    argv = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "safe.directory=/workspace",
        "-c",
        "core.fileMode=false",
        "diff",
        *flag_args,
        "--",
        *path_args,
    ]
    return argv


class _HealthImagesProtocol(Protocol):
    def get(self, name: str) -> Any: ...


class _HealthClientProtocol(Protocol):
    def ping(self) -> Any: ...

    @property
    def images(self) -> _HealthImagesProtocol: ...

    def close(self) -> Any: ...


def _check_docker_sandbox_health_sync(
    settings: SandboxSettings,
    *,
    client_factory: Callable[[], _HealthClientProtocol] | None = None,
) -> ComponentHealth:
    client: _HealthClientProtocol | docker.DockerClient | None = None
    try:
        client = client_factory() if client_factory is not None else docker.from_env()
        client.ping()
        client.images.get(settings.image)
    except Exception as exc:
        return ComponentHealth(
            status="degraded",
            detail=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()
    return ComponentHealth(status="ok", detail=settings.image)


async def check_docker_sandbox_health(
    settings: SandboxSettings,
    *,
    timeout_seconds: float = 3.0,
    client_factory: Callable[[], _HealthClientProtocol] | None = None,
) -> ComponentHealth:
    """Verify Docker daemon connectivity and presence of the configured sandbox image."""
    try:
        async with asyncio.timeout(timeout_seconds):
            return await asyncio.to_thread(
                _check_docker_sandbox_health_sync,
                settings,
                client_factory=client_factory,
            )
    except TimeoutError:
        return ComponentHealth(
            status="degraded",
            detail=f"Docker sandbox health check timed out after {timeout_seconds}s",
        )


class DockerSandboxAdapter:
    """Executes untrusted tests and allowlisted commands inside hardened Docker containers."""

    def __init__(
        self,
        settings: SandboxSettings | None = None,
        *,
        client: DockerClientProtocol | None = None,
        protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
        max_stream_bytes: int = MAX_STREAM_BYTES,
        alert_dispatcher: AlertDispatcher | None = None,
    ) -> None:
        if max_stream_bytes < 1024:
            raise ValueError("max_stream_bytes must be >= 1024")
        self._settings = settings if settings is not None else SandboxSettings()
        self._client: docker.DockerClient | DockerClientProtocol | None = client
        self._owns_client = False
        self._protected_paths = tuple(protected_paths)
        self._max_stream_bytes = max_stream_bytes
        self._alert_dispatcher = alert_dispatcher

    def _get_client(self) -> docker.DockerClient | DockerClientProtocol:
        if self._client is None:
            self._client = docker.from_env()
            self._owns_client = True
        return self._client

    def close(self) -> None:
        """Close the lazily created Docker SDK client if owned by this adapter."""
        if self._owns_client and self._client is not None:
            close_fn = getattr(self._client, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()
            self._client = None
            self._owns_client = False

    def _effective_timeout(self, timeout_seconds: int) -> int:
        if timeout_seconds <= 0:
            raise SandboxValidationError(
                f"timeout_seconds must be positive, got {timeout_seconds}"
            )
        return min(timeout_seconds, self._settings.timeout_seconds)

    def _execute_sync(
        self,
        *,
        run_id: uuid.UUID,
        commit_sha: str,
        argv: Sequence[str],
        snapshot_root: Path,
        workspace_state: RunWorkspaceState,
        apply_overlay: bool,
        init_git_baseline: bool,
        timeout_seconds: int,
    ) -> SandboxCommandResult:
        normalized_sha = validate_commit_sha(commit_sha)
        effective_timeout = self._effective_timeout(timeout_seconds)
        started = time.monotonic()

        with stage_execution_workspace(
            snapshot_root=snapshot_root,
            workspace_state=workspace_state,
            apply_overlay=apply_overlay,
            protected_paths=self._protected_paths,
            init_git_baseline=init_git_baseline,
            git_timeout_seconds=min(float(effective_timeout), 30.0),
        ) as staged:
            create_kwargs = build_container_create_kwargs(
                settings=self._settings,
                staged_dir=staged.path,
                command=argv,
                run_id=run_id,
                commit_sha=normalized_sha,
                snapshot_root=snapshot_root,
            )
            client = self._get_client()
            container: DockerContainerProtocol | Container | None = None
            timed_out = False
            exit_code = -1
            stdout_text = ""
            stderr_text = ""

            try:
                container = client.containers.create(**create_kwargs)
                container.start()
                try:
                    wait_result = container.wait(timeout=effective_timeout)
                    raw_status = wait_result.get("StatusCode", -1)
                    exit_code = int(raw_status) if isinstance(raw_status, (int, float)) else -1
                except Exception as exc:
                    if not _is_timeout_exception(exc):
                        raise
                    timed_out = True
                    exit_code = TIMEOUT_EXIT_CODE
                    with contextlib.suppress(NotFound, APIError):
                        container.kill()
                    stderr_text = f"Sandbox execution timed out after {effective_timeout}s."

                if not timed_out:
                    out_bytes, out_trunc = _read_bounded_stream(
                        container,
                        stdout=True,
                        stderr=False,
                        max_bytes=self._max_stream_bytes,
                    )
                    err_bytes, err_trunc = _read_bounded_stream(
                        container,
                        stdout=False,
                        stderr=True,
                        max_bytes=self._max_stream_bytes,
                    )
                    stdout_text = _decode_bounded(
                        out_bytes,
                        truncated=out_trunc,
                        max_bytes=self._max_stream_bytes,
                    )
                    stderr_text = _decode_bounded(
                        err_bytes,
                        truncated=err_trunc,
                        max_bytes=self._max_stream_bytes,
                    )
            finally:
                if container is not None:
                    with contextlib.suppress(NotFound, APIError):
                        container.kill()
                    try:
                        container.remove(force=True)
                    except NotFound:
                        pass
                    except APIError as exc:
                        _logger.warning(
                            "sandbox.container_remove_failed",
                            run_id=str(run_id),
                            commit_sha=normalized_sha,
                            error=str(exc),
                        )

        duration_ms = int((time.monotonic() - started) * 1000)
        return SandboxCommandResult(
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            duration_ms=duration_ms,
            timed_out=timed_out,
        )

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
    ) -> SandboxTestResult:
        """Run validated pytest targets inside an ephemeral hardened Docker container."""
        argv = _build_test_argv(test_paths, pytest_args)
        if stage == "repro_base":
            test_only_state, _ = extract_test_only_workspace(workspace_state)
            effective_state = test_only_state
            apply_overlay = bool(test_only_state.files)
        else:
            effective_state = workspace_state
            apply_overlay = True
        with _tracer.start_as_current_span(
            "sandbox.docker.execute",
            attributes=safe_span_attributes(
                {
                    "run_id": str(run_id),
                    "commit_sha": commit_sha,
                    "sandbox.kind": "run_tests",
                    "sandbox.stage": stage,
                }
            ),
        ) as span:
            try:
                cmd_result = await asyncio.to_thread(
                    self._execute_sync,
                    run_id=run_id,
                    commit_sha=commit_sha,
                    argv=argv,
                    snapshot_root=snapshot_root,
                    workspace_state=effective_state,
                    apply_overlay=apply_overlay,
                    init_git_baseline=False,
                    timeout_seconds=timeout_seconds,
                )
            except Exception as exc:
                span.record_exception(exc)
                span.set_status(StatusCode.ERROR, type(exc).__name__)
                raise
            span.set_attribute("sandbox.exit_code", cmd_result.exit_code)
            span.set_attribute("sandbox.timed_out", cmd_result.timed_out)
            if cmd_result.timed_out:
                span.set_status(StatusCode.ERROR, "sandbox_timed_out")
                await emit_alert(
                    self._alert_dispatcher,
                    alert_type="sandbox.execution_timed_out",
                    severity="warning",
                    service="repomedic-sandbox",
                    summary=f"Sandbox test execution timed out for stage {stage}",
                    run_id=str(run_id),
                    details={
                        "commit_sha": commit_sha,
                        "stage": stage,
                        "timeout_seconds": timeout_seconds,
                        "duration_ms": cmd_result.duration_ms,
                    },
                )
        passed, failed, errors = parse_pytest_counts(
            cmd_result.stdout,
            cmd_result.stderr,
            exit_code=cmd_result.exit_code,
        )
        return SandboxTestResult(
            exit_code=cmd_result.exit_code,
            passed=passed,
            failed=failed,
            errors=errors,
            duration_ms=cmd_result.duration_ms,
            stdout=cmd_result.stdout,
            stderr=cmd_result.stderr,
            timed_out=cmd_result.timed_out,
        )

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
    ) -> SandboxCommandResult:
        """Run a strictly allowlisted diagnostic command inside a hardened Docker container."""
        argv = _build_command_argv(command, args)
        init_git_baseline = command in ("git status", "git diff")
        with _tracer.start_as_current_span(
            "sandbox.docker.execute",
            attributes=safe_span_attributes(
                {
                    "run_id": str(run_id),
                    "commit_sha": commit_sha,
                    "sandbox.kind": "run_command",
                    "sandbox.command": command,
                }
            ),
        ) as span:
            try:
                cmd_result = await asyncio.to_thread(
                    self._execute_sync,
                    run_id=run_id,
                    commit_sha=commit_sha,
                    argv=argv,
                    snapshot_root=snapshot_root,
                    workspace_state=workspace_state,
                    apply_overlay=True,
                    init_git_baseline=init_git_baseline,
                    timeout_seconds=timeout_seconds,
                )
            except Exception as exc:
                span.record_exception(exc)
                span.set_status(StatusCode.ERROR, type(exc).__name__)
                raise
            span.set_attribute("sandbox.exit_code", cmd_result.exit_code)
            span.set_attribute("sandbox.timed_out", cmd_result.timed_out)
            if cmd_result.timed_out:
                span.set_status(StatusCode.ERROR, "sandbox_timed_out")
                await emit_alert(
                    self._alert_dispatcher,
                    alert_type="sandbox.execution_timed_out",
                    severity="warning",
                    service="repomedic-sandbox",
                    summary=f"Sandbox command execution timed out for {command}",
                    run_id=str(run_id),
                    details={
                        "commit_sha": commit_sha,
                        "command": command,
                        "timeout_seconds": timeout_seconds,
                        "duration_ms": cmd_result.duration_ms,
                    },
                )
            return cmd_result
