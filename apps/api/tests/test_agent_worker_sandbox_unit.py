"""Offline unit tests for Slice 4.3 agent_worker Docker sandbox wiring and health checks."""

from __future__ import annotations

import importlib.util
import sys
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

from docker.errors import ImageNotFound

from repomedic.core.config import SandboxSettings
from repomedic.modules.agent.sandbox_adapter import MockSandboxAdapter
from repomedic.modules.sandbox import DockerSandboxAdapter, check_docker_sandbox_health


def _load_agent_worker_module() -> Any:
    worker_path = Path(__file__).resolve().parents[2] / "workers" / "agent_worker.py"
    mod_name = f"repomedic_agent_worker_s43_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(mod_name, worker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
    return module


class _FakeImages:
    def __init__(self, *, missing: bool = False) -> None:
        self.missing = missing
        self.requested: list[str] = []

    def get(self, name: str) -> object:
        self.requested.append(name)
        if self.missing:
            raise ImageNotFound(f"Image not found: {name}")
        return object()


class _FakeHealthClient:
    def __init__(self, *, ping_error: Exception | None = None, missing_image: bool = False) -> None:
        self.ping_error = ping_error
        self.images = _FakeImages(missing=missing_image)
        self.ping_called = False
        self.closed = False

    def ping(self) -> bool:
        self.ping_called = True
        if self.ping_error is not None:
            raise self.ping_error
        return True

    def close(self) -> None:
        self.closed = True


class _FakeContainer:
    def start(self) -> None:
        return None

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
    ) -> bytes | Iterable[bytes]:
        _ = (stdout, stderr, stream, tail)
        return iter(())

    def kill(self, signal: str | int | None = None) -> None:
        _ = signal

    def remove(self, *, v: bool = False, link: bool = False, force: bool = False) -> None:
        _ = (v, link, force)


class _FakeContainers:
    def create(self, **kwargs: Any) -> _FakeContainer:
        _ = kwargs
        return _FakeContainer()


class _FakeOwnedClient:
    def __init__(self) -> None:
        self.containers = _FakeContainers()
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_agent_worker_defaults_to_docker_sandbox_adapter() -> None:
    worker_path = Path(__file__).resolve().parents[2] / "workers" / "agent_worker.py"
    source = worker_path.read_text(encoding="utf-8")
    assert "MockSandboxAdapter" not in source
    assert "DockerSandboxAdapter" in source
    assert "check_docker_sandbox_health" in source

    worker_mod = _load_agent_worker_module()
    assert worker_mod.DockerSandboxAdapter is DockerSandboxAdapter
    assert worker_mod.AGENT_SPEC.claim_idle_ms == 360_000


async def test_check_docker_sandbox_health_ok_and_degraded() -> None:
    settings = SandboxSettings(image="repomedic-sandbox-python:latest")

    ok_client = _FakeHealthClient()
    ok_res = await check_docker_sandbox_health(
        settings,
        timeout_seconds=2.0,
        client_factory=lambda: ok_client,
    )
    assert ok_res.status == "ok"
    assert ok_res.detail == settings.image
    assert ok_client.ping_called is True
    assert ok_client.images.requested == [settings.image]
    assert ok_client.closed is True

    down_client = _FakeHealthClient(ping_error=OSError("docker daemon unreachable"))
    down_res = await check_docker_sandbox_health(
        settings,
        timeout_seconds=2.0,
        client_factory=lambda: down_client,
    )
    assert down_res.status == "degraded"
    assert down_res.detail is not None
    assert "unreachable" in down_res.detail
    assert down_client.closed is True

    missing_client = _FakeHealthClient(missing_image=True)
    missing_res = await check_docker_sandbox_health(
        settings,
        timeout_seconds=2.0,
        client_factory=lambda: missing_client,
    )
    assert missing_res.status == "degraded"
    assert missing_res.detail is not None
    assert "ImageNotFound" in missing_res.detail
    assert missing_client.closed is True


def test_docker_sandbox_adapter_close_respects_client_ownership() -> None:
    # Injected client must NOT be closed by adapter.close().
    injected = _FakeOwnedClient()
    adapter_injected = DockerSandboxAdapter(client=injected)
    adapter_injected.close()
    assert injected.closed is False

    # Owned client created lazily via _get_client MUST be closed by adapter.close().
    owned = _FakeOwnedClient()
    adapter_owned = DockerSandboxAdapter()
    adapter_owned._client = owned
    adapter_owned._owns_client = True
    adapter_owned.close()
    assert owned.closed is True

    # Ensure MockSandboxAdapter remains distinct and available for offline unit tests.
    assert not isinstance(adapter_owned, MockSandboxAdapter)
