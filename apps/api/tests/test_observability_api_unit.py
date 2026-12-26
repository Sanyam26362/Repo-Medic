"""Offline unit tests for Phase 6.2 read-only observability REST endpoints and OpenAPI."""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from repomedic.core.config import AppSettings, Settings
from repomedic.core.db import get_db_session
from repomedic.main import create_app


def _make_test_settings() -> Settings:
    return Settings(
        app=AppSettings(
            app_env="test",
            service_name="repomedic-api",
            database_url="postgresql+asyncpg://user:pass@localhost:5432/test",
            redis_url="redis://localhost:6379/0",
            otel_enabled=False,
        )
    )


def test_openapi_contains_observability_paths_and_schemas() -> None:
    app = create_app(_make_test_settings())
    openapi = app.openapi()
    paths = openapi["paths"]
    schemas = openapi["components"]["schemas"]

    # All 6 new read-only endpoints.
    expected_new_paths = (
        "/api/repos/{repo_id}/snapshots",
        "/api/runs/{run_id}/issue",
        "/api/runs/{run_id}/steps",
        "/api/runs/{run_id}/patches",
        "/api/evals",
        "/api/evals/{eval_run_id}",
    )
    for path in expected_new_paths:
        assert path in paths, f"Missing OpenAPI path: {path}"
        assert "get" in paths[path]
        assert "application/json" in paths[path]["get"]["responses"]["200"]["content"]

    # All 5 new response schemas.
    expected_new_schemas = (
        "RepoSnapshotResponse",
        "IssueResponse",
        "RunStepResponse",
        "PatchResponse",
        "EvalRunResponse",
    )
    for schema_name in expected_new_schemas:
        assert schema_name in schemas, f"Missing OpenAPI schema: {schema_name}"

    # Existing Phase 1-5 paths and response models remain intact.
    for existing_path in (
        "/healthz",
        "/readyz",
        "/api/repos",
        "/api/repos/{repo_id}",
        "/api/runs",
        "/api/runs/{run_id}",
        "/api/runs/{run_id}/events",
        "/api/runs/{run_id}/events/stream",
        "/api/runs/{run_id}/pull-request",
        "/webhooks/github",
    ):
        assert existing_path in paths, f"Missing existing OpenAPI path: {existing_path}"


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", f"/api/repos/{uuid.uuid4()}/snapshots?limit=0"),
        ("GET", f"/api/repos/{uuid.uuid4()}/snapshots?limit=9999"),
        ("GET", f"/api/repos/{uuid.uuid4()}/snapshots?offset=-1"),
        ("GET", f"/api/repos/{uuid.uuid4()}/snapshots?status=UNKNOWN_STATUS"),
        ("GET", "/api/repos/not-a-uuid/snapshots"),
        ("GET", "/api/runs/not-a-uuid/issue"),
        ("GET", f"/api/runs/{uuid.uuid4()}/steps?limit=0"),
        ("GET", f"/api/runs/{uuid.uuid4()}/steps?limit=9999"),
        ("GET", f"/api/runs/{uuid.uuid4()}/steps?offset=-1"),
        ("GET", "/api/runs/not-a-uuid/steps"),
        ("GET", f"/api/runs/{uuid.uuid4()}/patches?limit=0"),
        ("GET", f"/api/runs/{uuid.uuid4()}/patches?limit=9999"),
        ("GET", f"/api/runs/{uuid.uuid4()}/patches?offset=-1"),
        ("GET", "/api/runs/not-a-uuid/patches"),
        ("GET", "/api/evals?limit=0"),
        ("GET", "/api/evals?limit=9999"),
        ("GET", "/api/evals?offset=-1"),
        ("GET", "/api/evals?retrieval_mode=bogus"),
        ("GET", "/api/evals/not-a-uuid"),
    ],
)
async def test_observability_routes_reject_invalid_query_and_path_params(
    method: str,
    url: str,
) -> None:
    app = create_app(_make_test_settings())

    class _UnusedDbSession:
        async def get(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("DB query executed during 422 validation error")

        async def scalar(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("DB query executed during 422 validation error")

        async def scalars(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("DB query executed during 422 validation error")

        async def execute(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("DB query executed during 422 validation error")

    async def _unused_db_session() -> _UnusedDbSession:
        return _UnusedDbSession()

    app.dependency_overrides[get_db_session] = _unused_db_session
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.request(method, url)
    assert response.status_code == 422
