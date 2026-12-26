"""Phase 0 tests for /healthz and /readyz endpoints."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from repomedic.core.config import AppSettings, Settings
from repomedic.core.db import ComponentHealth
from repomedic.main import create_app


def _make_test_settings() -> Settings:
    return Settings(
        app=AppSettings(
            app_env="test",
            service_name="repomedic-api",
            otel_enabled=False,
        )
    )


async def test_healthz_returns_ok() -> None:
    app = create_app(_make_test_settings())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "repomedic-api"}
    assert "x-request-id" in response.headers


async def test_healthz_echoes_custom_request_id() -> None:
    app = create_app(_make_test_settings())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/healthz", headers={"X-Request-ID": "req-phase0-check"})

    assert response.status_code == 200
    assert response.headers["x-request-id"] == "req-phase0-check"


async def test_readyz_returns_200_when_dependencies_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(_make_test_settings())
    app.state.db_engine = SimpleNamespace()
    app.state.redis_client = SimpleNamespace()

    async def healthy_pg(engine: object, timeout_seconds: float = 3.0) -> ComponentHealth:
        return ComponentHealth(status="ok", pgvector_enabled=True)

    async def healthy_redis(client: object, timeout_seconds: float = 3.0) -> ComponentHealth:
        return ComponentHealth(status="ok")

    monkeypatch.setattr("repomedic.main.check_postgres_health", healthy_pg)
    monkeypatch.setattr("repomedic.main.check_redis_health", healthy_redis)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/readyz")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["service"] == "repomedic-api"
    assert body["components"]["postgres"]["status"] == "ok"
    assert body["components"]["postgres"]["pgvector_enabled"] is True
    assert body["components"]["redis"]["status"] == "ok"


async def test_readyz_returns_503_when_dependency_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(_make_test_settings())
    app.state.db_engine = SimpleNamespace()
    app.state.redis_client = SimpleNamespace()

    async def degraded_pg(engine: object, timeout_seconds: float = 3.0) -> ComponentHealth:
        return ComponentHealth(
            status="degraded",
            detail="ConnectionRefusedError: refused",
            pgvector_enabled=False,
        )

    async def healthy_redis(client: object, timeout_seconds: float = 3.0) -> ComponentHealth:
        return ComponentHealth(status="ok")

    monkeypatch.setattr("repomedic.main.check_postgres_health", degraded_pg)
    monkeypatch.setattr("repomedic.main.check_redis_health", healthy_redis)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/readyz")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["components"]["postgres"]["status"] == "degraded"
    assert body["components"]["postgres"]["pgvector_enabled"] is False
    assert body["components"]["redis"]["status"] == "ok"
