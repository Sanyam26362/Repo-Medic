"""Offline unit tests for GitHub webhook signature verification, guards, and OpenAPI."""

from __future__ import annotations

import hashlib
import hmac
from typing import Literal
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from repomedic.core.config import AppSettings, Settings
from repomedic.main import create_app
from repomedic.modules.github import GitHubAPIError
from repomedic.modules.github.schemas import WebhookIngestionResponse
from repomedic.modules.github.service import verify_github_signature


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _make_settings(
    *,
    app_env: Literal["development", "staging", "production", "test"] = "test",
    webhook_secret: str | None = "test-webhook-secret",
) -> Settings:
    return Settings(
        app=AppSettings(
            app_env=app_env,
            service_name="repomedic-api",
            otel_enabled=False,
            github_webhook_secret=webhook_secret,
        )
    )


def test_verify_github_signature_matrix() -> None:
    secret = "super-secret"
    body = b'{"action":"opened"}'
    valid_sig = _sign(secret, body)

    assert verify_github_signature(secret, body, valid_sig) is True
    assert verify_github_signature(secret, b'{"action":"closed"}', valid_sig) is False
    assert verify_github_signature("wrong-secret", body, valid_sig) is False
    assert verify_github_signature(secret, body, valid_sig.removeprefix("sha256=")) is False
    assert verify_github_signature(secret, body, "") is False
    assert verify_github_signature(secret, body, None) is False
    assert verify_github_signature("", body, valid_sig) is False


@pytest.mark.parametrize(
    "headers",
    [
        {"X-GitHub-Event": "issues"},
        {"X-GitHub-Delivery": "deliv-1"},
        {"X-GitHub-Delivery": "   ", "X-GitHub-Event": "issues"},
        {"X-GitHub-Delivery": "deliv-1", "X-GitHub-Event": ""},
        {},
    ],
)
async def test_webhook_missing_required_headers_returns_400(
    headers: dict[str, str],
) -> None:
    app = create_app(_make_settings())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/webhooks/github", content=b"{}", headers=headers)
    assert response.status_code == 400


async def test_webhook_invalid_hmac_returns_401_without_db() -> None:
    app = create_app(_make_settings(webhook_secret="real-secret"))
    transport = ASGITransport(app=app)
    body = b'{"action":"opened"}'
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Delivery": "deliv-bad-sig",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": _sign("wrong-secret", body),
            },
        )
    assert response.status_code == 401


@pytest.mark.parametrize(
    ("app_env", "secret"),
    [
        ("production", None),
        ("production", "   "),
        ("staging", None),
        ("staging", "   "),
    ],
)
async def test_webhook_production_or_staging_without_secret_fails_closed_503(
    app_env: Literal["production", "staging"],
    secret: str | None,
) -> None:
    app = create_app(_make_settings(app_env=app_env, webhook_secret=secret))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/webhooks/github",
            content=b'{"action":"opened"}',
            headers={
                "X-GitHub-Delivery": f"deliv-{app_env}",
                "X-GitHub-Event": "issues",
            },
        )
    assert response.status_code == 503


async def test_webhook_malformed_json_returns_400() -> None:
    secret = "real-secret"
    app = create_app(_make_settings(webhook_secret=secret))
    body = b"{not-valid-json"
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/webhooks/github",
            content=body,
            headers={
                "X-GitHub-Delivery": "deliv-bad-json",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": _sign(secret, body),
            },
        )
    assert response.status_code == 400


def test_openapi_registers_all_phase1_routes() -> None:
    app = create_app(_make_settings())
    paths = set(app.openapi()["paths"].keys())
    expected = {
        "/healthz",
        "/readyz",
        "/api/repos",
        "/api/repos/{repo_id}",
        "/api/runs",
        "/api/runs/{run_id}",
        "/api/runs/{run_id}/events",
        "/api/runs/{run_id}/pull-request",
        "/webhooks/github",
    }
    assert expected.issubset(paths)


async def test_webhook_returns_502_on_upstream_github_error() -> None:
    secret = "real-secret"
    app = create_app(_make_settings(webhook_secret=secret))
    app.state.session_factory = object()
    body = b'{"action":"opened","repository":{"full_name":"octo/demo"}}'
    transport = ASGITransport(app=app)
    with patch(
        "repomedic.modules.github.router.process_github_webhook",
        new=AsyncMock(side_effect=GitHubAPIError("upstream 503", status_code=503)),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/webhooks/github",
                content=body,
                headers={
                    "X-GitHub-Delivery": "deliv-gh-err",
                    "X-GitHub-Event": "issues",
                    "X-Hub-Signature-256": _sign(secret, body),
                },
            )
    assert response.status_code == 502
    assert response.json()["detail"] == "Upstream GitHub API error"
    assert "upstream 503" not in response.json()["detail"]


def test_webhook_ingestion_response_contract_unchanged() -> None:
    resp = WebhookIngestionResponse(status="accepted", delivery_id="d1")
    assert set(resp.model_dump().keys()) == {
        "status",
        "delivery_id",
        "run_id",
        "outbox_event_id",
        "reason",
    }
