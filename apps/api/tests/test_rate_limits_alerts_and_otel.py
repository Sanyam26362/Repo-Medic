"""Offline unit tests for Slice 7.4 rate limits, alerts, OTel export, and GitHub hardening."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import importlib.util
import json
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.sse import ServerSentEvent
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from repomedic.core.alerts import (
    AlertDispatcher,
    AlertEvent,
    RecordingAlertSink,
    StructuredLogAlertSink,
    WebhookAlertSink,
    emit_alert,
    redact_alert_details,
)
from repomedic.core.config import AppSettings, SandboxSettings, Settings
from repomedic.core.db import ComponentHealth
from repomedic.core.rate_limit import FixedWindowRateLimiter, SSEConnectionLimiter
from repomedic.core.streams import RawStreamMessage
from repomedic.core.telemetry import safe_span_attributes, setup_telemetry
from repomedic.main import create_app
from repomedic.modules.github.auth import (
    InstallationTokenManager,
    is_rate_limit_response,
    parse_retry_after_seconds,
)
from repomedic.modules.github.client import HttpxGitHubClient
from repomedic.modules.github.errors import GitHubAPIError, GitHubAuthError, GitHubRateLimitError
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec, process_raw_message


def _sign(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_rsa_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem_bytes.decode("utf-8")


# ---------------------------------------------------------------------------
# 1. FixedWindowRateLimiter (in-memory) & HTTP 429 wiring
# ---------------------------------------------------------------------------


async def test_in_memory_rate_limiter_enforces_limit_and_resets_after_window() -> None:
    now = {"t": 100.0}
    limiter = FixedWindowRateLimiter(clock=lambda: now["t"])

    d1 = await limiter.check("webhook:1.2.3.4", limit=2, window_seconds=10)
    d2 = await limiter.check("webhook:1.2.3.4", limit=2, window_seconds=10)
    d3 = await limiter.check("webhook:1.2.3.4", limit=2, window_seconds=10)
    assert d1.allowed is True and d1.remaining == 1
    assert d2.allowed is True and d2.remaining == 0
    assert d3.allowed is False and d3.retry_after_seconds >= 1

    # Advancing past the window resets the counter.
    now["t"] = 111.0
    d4 = await limiter.check("webhook:1.2.3.4", limit=2, window_seconds=10)
    assert d4.allowed is True and d4.remaining == 1


async def test_rate_limit_429_and_alert_on_webhook_and_repos() -> None:
    sink = RecordingAlertSink()
    dispatcher = AlertDispatcher([sink])
    limiter = FixedWindowRateLimiter()
    settings = Settings(
        app=AppSettings(
            app_env="test",
            github_webhook_secret="sec",
            rate_limit_enabled=True,
            rate_limit_window_seconds=60,
            rate_limit_webhook_requests=1,
            rate_limit_api_write_requests=1,
        )
    )
    app = create_app(settings, alert_dispatcher=dispatcher, rate_limiter=limiter)
    app.state.session_factory = object()
    body = b'{"action":"opened","repository":{"full_name":"octo/demo"}}'
    headers = {
        "X-GitHub-Delivery": "deliv-rl-1",
        "X-GitHub-Event": "issues",
        "X-Hub-Signature-256": _sign("sec", body),
    }

    transport = ASGITransport(app=app)
    with patch(
        "repomedic.modules.github.router.process_github_webhook",
        new=AsyncMock(side_effect=GitHubAPIError("upstream boom", status_code=503)),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            first = await client.post("/webhooks/github", content=body, headers=headers)
            assert first.status_code == 502
            assert first.json()["detail"] == "Upstream GitHub API error"
            assert "upstream boom" not in first.json()["detail"]

            second = await client.post("/webhooks/github", content=body, headers=headers)
            assert second.status_code == 429
            assert int(second.headers["Retry-After"]) >= 1

    # Also test POST /api/repos rate limit dependency directly.
    await limiter.check("api_write:127.0.0.1", limit=1, window_seconds=60)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp_repo = await client.post(
            "/api/repos",
            json={"owner": "octo", "name": "demo"},
        )
    assert resp_repo.status_code == 429
    assert int(resp_repo.headers["Retry-After"]) >= 1

    alert_types = [ev.alert_type for ev in sink.events]
    assert "webhook.upstream_github_error" in alert_types
    assert alert_types.count("rate_limit.exceeded") == 2


# ---------------------------------------------------------------------------
# 2. SSEConnectionLimiter
# ---------------------------------------------------------------------------


async def test_sse_connection_limiter_caps_and_releases_on_error() -> None:
    run_a = uuid.uuid4()
    run_b = uuid.uuid4()
    limiter = SSEConnectionLimiter(max_per_run=1, max_total=2)

    assert await limiter.acquire(run_a) is True
    assert await limiter.acquire(run_a) is False
    assert await limiter.acquire(run_b) is True
    assert await limiter.acquire(uuid.uuid4()) is False
    assert limiter.active_total == 2
    assert limiter.active_for_run(run_a) == 1

    await limiter.release(run_a)
    assert limiter.active_total == 1
    assert await limiter.acquire(run_a) is True

    # Release is idempotent and never goes negative.
    await limiter.release(run_a)
    await limiter.release(run_a)
    await limiter.release(run_b)
    assert limiter.active_total == 0
    assert limiter.active_for_run(run_a) == 0


async def test_sse_endpoint_returns_429_and_releases_slot_on_stream_failure() -> None:
    run_id = uuid.uuid4()
    sink = RecordingAlertSink()
    sse_limiter = SSEConnectionLimiter(max_per_run=1, max_total=5)
    settings = Settings(app=AppSettings(app_env="test"))
    app = create_app(
        settings,
        alert_dispatcher=AlertDispatcher([sink]),
        sse_limiter=sse_limiter,
    )

    class _FakeSession:
        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: object) -> None:
            _ = args

        async def scalar(self, _stmt: object) -> uuid.UUID:
            return run_id

    app.state.session_factory = lambda: _FakeSession()
    app.state.redis_client = object()

    assert await sse_limiter.acquire(run_id) is True
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        blocked = await client.get(f"/api/runs/{run_id}/events/stream")
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert any(ev.alert_type == "rate_limit.exceeded" for ev in sink.events)

    await sse_limiter.release(run_id)

    async def _one_event_stream(**_kwargs: object) -> AsyncIterator[ServerSentEvent]:
        yield ServerSentEvent(data=json.dumps({"seq": 1}), event="run.queued", id="1")

    with patch("repomedic.modules.runs.router.stream_run_events", new=_one_event_stream):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            ok_resp = await client.get(
                f"/api/runs/{run_id}/events/stream",
                params={"close_on_terminal": "true"},
            )
    assert ok_resp.status_code == 200
    assert sse_limiter.active_total == 0
    assert sse_limiter.active_for_run(run_id) == 0


async def test_sse_endpoint_invalid_close_on_terminal_422_does_not_leak_slot() -> None:
    run_id = uuid.uuid4()
    sse_limiter = SSEConnectionLimiter(max_per_run=1, max_total=5)
    app = create_app(Settings(app=AppSettings(app_env="test")), sse_limiter=sse_limiter)

    class _FakeSession:
        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: object) -> None:
            _ = args

        async def scalar(self, _stmt: object) -> uuid.UUID:
            return run_id

    app.state.session_factory = lambda: _FakeSession()
    app.state.redis_client = object()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/api/runs/{run_id}/events/stream",
            params={"close_on_terminal": "notabool"},
        )
    assert resp.status_code == 422
    assert sse_limiter.active_total == 0
    assert sse_limiter.active_for_run(run_id) == 0


async def test_webhook_alert_sink_never_leaks_secret_url_on_failure() -> None:
    secret_token = "SECRET_HOOK_TOKEN"
    secret_url = f"https://hooks.example.test/services/{secret_token}"
    event = AlertEvent(
        alert_type="worker.job_dead_lettered",
        severity="critical",
        service="repomedic-agent-worker",
        summary="Job dead-lettered",
    )

    def _status_500_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request, text="internal error")

    def _connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed connecting to {secret_url}", request=request)

    for handler, expected_fragment in (
        (_status_500_handler, "HTTP 500"),
        (_connect_error_handler, "ConnectError"),
    ):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        sink = WebhookAlertSink(secret_url, client=client)
        try:
            with pytest.raises(RuntimeError) as exc_info:
                await sink.emit(event)
            assert expected_fragment in str(exc_info.value)
            assert secret_token not in str(exc_info.value)

            logged_warnings: list[tuple[str, dict[str, object]]] = []

            def _capture_warning(
                msg: str,
                _bucket: list[tuple[str, dict[str, object]]] = logged_warnings,
                **kwargs: object,
            ) -> None:
                _bucket.append((msg, kwargs))

            dispatcher = AlertDispatcher([sink])
            with patch("repomedic.core.alerts.logger.warning", side_effect=_capture_warning):
                await dispatcher.emit(event)

            assert len(logged_warnings) == 1
            log_event, log_kwargs = logged_warnings[0]
            assert log_event == "alert.sink_failed"
            assert secret_token not in str(log_kwargs.get("error", ""))
            assert expected_fragment in str(log_kwargs.get("error", ""))
        finally:
            await sink.aclose()
            await client.aclose()


# ---------------------------------------------------------------------------
# 3. AlertDispatcher, secret redaction, webhook sink, invalid HMAC & DLQ
# ---------------------------------------------------------------------------


async def test_alert_dispatcher_redacts_secrets_posts_webhook_and_swallows_errors() -> None:
    received: list[dict[str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        received.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    class _BoomSink:
        async def emit(self, alert: AlertEvent) -> None:
            _ = alert
            raise RuntimeError("sink exploded")

    recorder = RecordingAlertSink()
    webhook_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    webhook_sink = WebhookAlertSink("https://alerts.example.test/hook", client=webhook_client)
    dispatcher = AlertDispatcher(
        [_BoomSink(), StructuredLogAlertSink(), recorder, webhook_sink]
    )
    try:
        await emit_alert(
            dispatcher,
            alert_type="worker.job_dead_lettered",
            severity="critical",
            service="repomedic-agent-worker",
            summary="Job DLQ",
            run_id="run-123",
            details={
                "api_key": "raw-api-key",
                "nested": {
                    "access_token": "raw-token",
                    "authorization": "Bearer xyz",
                    "private_key_pem": "-----BEGIN PRIVATE KEY-----",
                    "safe_field": "visible",
                },
                "webhook_secret": "raw-secret",
                "db_password": "pw",
            },
        )
    finally:
        await webhook_sink.aclose()
        await webhook_client.aclose()

    assert len(recorder.events) == 1
    assert len(received) == 1
    details = recorder.events[0].details
    assert details["api_key"] == "[REDACTED]"
    assert details["webhook_secret"] == "[REDACTED]"
    assert details["db_password"] == "[REDACTED]"
    nested = details["nested"]
    assert isinstance(nested, dict)
    assert nested["access_token"] == "[REDACTED]"
    assert nested["authorization"] == "[REDACTED]"
    assert nested["private_key_pem"] == "[REDACTED]"
    assert nested["safe_field"] == "visible"


async def test_invalid_hmac_emits_alert_and_worker_dlq_emits_critical_alert() -> None:
    sink = RecordingAlertSink()
    dispatcher = AlertDispatcher([sink])
    settings = Settings(app=AppSettings(app_env="test", github_webhook_secret="real-secret"))
    app = create_app(settings, alert_dispatcher=dispatcher)
    app.state.session_factory = object()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/webhooks/github",
            content=b'{"action":"opened"}',
            headers={
                "X-GitHub-Delivery": "deliv-bad-sig",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": "sha256=deadbeef",
            },
        )
    assert resp.status_code == 401
    assert any(ev.alert_type == "webhook.invalid_signature" for ev in sink.events)

    # Worker DLQ emits critical worker.job_dead_lettered alert.
    raw = RawStreamMessage(message_id="1-0", stream="s", fields={"bad": "json"})
    spec = WorkerStreamSpec(
        worker_name="indexer",
        stream="s",
        group="g",
        event_type="worker.indexing_completed",
        max_deliveries=1,
    )
    with (
        patch(
            "repomedic.modules.runs.worker_consumer.get_delivery_count",
            new=AsyncMock(return_value=1),
        ),
        patch(
            "repomedic.modules.runs.worker_consumer.send_to_dlq",
            new=AsyncMock(return_value="9-0"),
        ),
    ):
        ok = await process_raw_message(
            session_factory=object(),  # type: ignore[arg-type]  # poison parse fails before DB
            redis_client=object(),  # type: ignore[arg-type]  # patched get_delivery_count/dlq
            raw_message=raw,
            spec=spec,
            consumer="c1",
            alert_dispatcher=dispatcher,
        )
    assert ok is False
    dlq_alerts = [ev for ev in sink.events if ev.alert_type == "worker.job_dead_lettered"]
    assert len(dlq_alerts) == 1
    assert dlq_alerts[0].severity == "critical"


# ---------------------------------------------------------------------------
# 4. OpenTelemetry safe attributes, InMemorySpanExporter & OTLP exporter config
# ---------------------------------------------------------------------------


def test_safe_span_attributes_and_otlp_exporter_configuration() -> None:
    cleaned = safe_span_attributes(
        {
            "run_id": "r1",
            "commit_sha": "a" * 40,
            "api_key": "nope",
            "github_token": "nope",
            "secret_val": "nope",
            "db_password": "nope",
            "private_key_pem": "nope",
            "authorization": "nope",
            "database_url": "postgresql://nope",
            "redis_url": "redis://nope",
            "count": 3,
        }
    )
    assert cleaned == {"run_id": "r1", "commit_sha": "a" * 40, "count": 3}

    exporter = InMemorySpanExporter()
    provider = setup_telemetry("repomedic-test", enabled=False, span_exporter=exporter)
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("agent.orchestrator.run") as parent:
        parent.set_attribute("run_id", "r1")
        with tracer.start_as_current_span("agent.tool.execute") as child:
            child.set_attribute("tool.name", "get_file")
    spans = exporter.get_finished_spans()
    assert [s.name for s in spans] == ["agent.tool.execute", "agent.orchestrator.run"]
    child_span, parent_span = spans[0], spans[1]
    assert child_span.parent is not None
    assert parent_span.context is not None
    assert child_span.parent.span_id == parent_span.context.span_id
    provider.shutdown()

    # OTLP/HTTP exporter attaches cleanly when enabled + endpoint set (never sends on init).
    otlp_provider = TracerProvider()
    with patch("repomedic.core.telemetry.trace.set_tracer_provider") as mock_set:
        configured = setup_telemetry(
            "repomedic-otlp-test",
            enabled=True,
            otlp_endpoint="http://127.0.0.1:4318/v1/traces",
        )
        assert mock_set.called
        assert configured._active_span_processor._span_processors
        configured.shutdown()
    otlp_provider.shutdown()


async def test_webhook_receive_emits_otel_span() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    local_tracer = provider.get_tracer("repomedic.github.webhook")

    settings = Settings(app=AppSettings(app_env="test", github_webhook_secret="s"))
    app = create_app(settings)
    app.state.session_factory = object()
    body = b'{"action":"opened"}'
    with (
        patch("repomedic.modules.github.router.tracer", new=local_tracer),
        patch(
            "repomedic.modules.github.router.process_github_webhook",
            new=AsyncMock(side_effect=GitHubAPIError("bad gateway", status_code=503)),
        ),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/webhooks/github",
                content=body,
                headers={
                    "X-GitHub-Delivery": "deliv-otel-1",
                    "X-GitHub-Event": "issues",
                    "X-Hub-Signature-256": _sign("s", body),
                },
            )
    assert resp.status_code == 502
    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "webhook.github.receive"
    assert spans[0].status.is_ok is False
    provider.shutdown()


# ---------------------------------------------------------------------------
# 5. GitHub 403 + Retry-After secondary rate-limit hardening
# ---------------------------------------------------------------------------


def test_is_rate_limit_response_handles_403_retry_after() -> None:
    assert is_rate_limit_response(429, {}) is True
    assert is_rate_limit_response(403, {"X-RateLimit-Remaining": "0"}) is True
    assert is_rate_limit_response(
        403,
        {"X-RateLimit-Remaining": "4999", "Retry-After": "12"},
    ) is True
    http_date = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    assert is_rate_limit_response(403, {"Retry-After": http_date}) is True
    parsed = parse_retry_after_seconds({"Retry-After": http_date})
    assert parsed is not None and parsed > 0
    assert is_rate_limit_response(403, {"Retry-After": "   "}) is False
    assert is_rate_limit_response(403, {"X-RateLimit-Remaining": "4999"}) is False


async def test_github_client_and_token_manager_classify_403_retry_after_as_rate_limit() -> None:
    pem = _make_rsa_pem()

    def _token_handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "4999", "Retry-After": "17"},
            json={"message": "secondary rate limit"},
        )

    tok_http = httpx.AsyncClient(transport=httpx.MockTransport(_token_handler))
    manager = InstallationTokenManager(
        app_id=123,
        private_key_pem=pem,
        client=tok_http,
    )
    try:
        with pytest.raises(GitHubRateLimitError) as exc_info:
            await manager.get_token(99)
        assert exc_info.value.retry_after_seconds == pytest.approx(17.0)
    finally:
        await tok_http.aclose()

    def _plain_403_handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(403, json={"message": "forbidden"})

    plain_http = httpx.AsyncClient(transport=httpx.MockTransport(_plain_403_handler))
    plain_manager = InstallationTokenManager(
        app_id=123,
        private_key_pem=pem,
        client=plain_http,
    )
    try:
        with pytest.raises(GitHubAuthError):
            await plain_manager.get_token(99)
    finally:
        await plain_http.aclose()

    # HttpxGitHubClient also classifies 403 + Retry-After as GitHubRateLimitError.
    def _api_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "ghs_tok_ok",
                    "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                },
            )
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "4999", "Retry-After": "9"},
            json={"message": "You have exceeded a secondary rate limit"},
        )

    api_http = httpx.AsyncClient(transport=httpx.MockTransport(_api_handler))
    api_manager = InstallationTokenManager(app_id=123, private_key_pem=pem, client=api_http)
    gh_client = HttpxGitHubClient(token_manager=api_manager, client=api_http)
    try:
        with pytest.raises(GitHubRateLimitError) as api_exc:
            await gh_client.get_branch_head_sha(
                installation_id=1,
                owner="octo",
                repo="demo",
                branch="main",
            )
        assert api_exc.value.retry_after_seconds == pytest.approx(9.0)
    finally:
        await api_http.aclose()


# ---------------------------------------------------------------------------
# 6. Recursive list/tuple alert redaction & worker OTel / alert wiring
# ---------------------------------------------------------------------------


def _load_worker_module(filename: str) -> Any:
    worker_path = Path(__file__).resolve().parents[2] / "workers" / filename
    mod_name = f"repomedic_test_{Path(filename).stem}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(mod_name, worker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
    return module


def test_redact_alert_details_recurses_into_lists_and_tuples() -> None:
    payload: dict[str, object] = {
        "items": [
            {"api_key": "k1", "label": "first"},
            [{"access_token": "t2", "count": 2}],
        ],
        "pair": (
            {"webhook_secret": "s1", "ok": True},
            ("safe", {"db_password": "pw", "nested_flag": False}),
        ),
        "deep": {
            "entries": [
                ({"authorization": "Bearer xyz", "private_key_pem": "PEM", "note": "keep"},),
            ]
        },
        "plain_list": ["alpha", 1, None, True],
        "github_token": [{"still_hidden": "yes"}],
    }

    redacted = redact_alert_details(payload)
    event = AlertEvent(
        alert_type="worker.test",
        severity="warning",
        service="repomedic-test",
        summary="Recursive redaction check",
        details=payload,
    )

    for result in (redacted, event.details):
        assert result["github_token"] == "[REDACTED]"
        assert result["plain_list"] == ["alpha", 1, None, True]

        items = result["items"]
        assert isinstance(items, list)
        assert items[0] == {"api_key": "[REDACTED]", "label": "first"}
        assert items[1] == [{"access_token": "[REDACTED]", "count": 2}]

        pair = result["pair"]
        assert isinstance(pair, tuple)
        assert pair[0] == {"webhook_secret": "[REDACTED]", "ok": True}
        assert pair[1] == ("safe", {"db_password": "[REDACTED]", "nested_flag": False})

        deep = result["deep"]
        assert isinstance(deep, dict)
        entries = deep["entries"]
        assert isinstance(entries, list)
        assert isinstance(entries[0], tuple)
        assert entries[0][0] == {
            "authorization": "[REDACTED]",
            "private_key_pem": "[REDACTED]",
            "note": "keep",
        }


class _SpyAlertDispatcher(AlertDispatcher):
    def __init__(self) -> None:
        super().__init__([RecordingAlertSink()])
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


class _FakeWorkerRedis:
    def __init__(self) -> None:
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


class _FakeWorkerEngine:
    def __init__(self) -> None:
        self.dispose_calls = 0

    async def dispose(self) -> None:
        self.dispose_calls += 1


def _worker_settings() -> Settings:
    return Settings(
        app=AppSettings(
            app_env="test",
            otel_enabled=True,
            otel_service_name="repomedic-test",
            otel_exporter_otlp_endpoint="http://127.0.0.1:4318/v1/traces",
            alert_webhook_url="https://hooks.example.test/alert",
        ),
        sandbox=SandboxSettings(),
    )


async def test_indexer_worker_process_message_alert_ownership_and_forwarding() -> None:
    worker = _load_worker_module("indexer_worker.py")
    settings = _worker_settings()
    raw = RawStreamMessage(message_id="1-0", stream="repomedic.indexing", fields={})

    owned = _SpyAlertDispatcher()
    captured_owned: dict[str, Any] = {}

    async def _fake_handle_owned(**kwargs: Any) -> bool:
        captured_owned.update(kwargs)
        return True

    with (
        patch.object(worker, "get_settings", return_value=settings),
        patch.object(worker, "_build_optional_github_client", return_value=None),
        patch.object(worker, "build_default_alert_dispatcher", return_value=owned) as mock_build,
        patch.object(worker, "handle_indexing_message", side_effect=_fake_handle_owned),
    ):
        ok = await worker.process_message(
            MagicMock(),
            _FakeWorkerRedis(),
            raw,
            embedding_provider=MagicMock(),
        )
    assert ok is True
    mock_build.assert_called_once_with(alert_webhook_url=settings.app.alert_webhook_url)
    assert captured_owned["alert_dispatcher"] is owned
    assert owned.close_calls == 1

    # Owned dispatcher is still closed when handler raises.
    owned_err = _SpyAlertDispatcher()
    with (
        patch.object(worker, "get_settings", return_value=settings),
        patch.object(worker, "_build_optional_github_client", return_value=None),
        patch.object(worker, "build_default_alert_dispatcher", return_value=owned_err),
        patch.object(worker, "handle_indexing_message", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await worker.process_message(
            MagicMock(),
            _FakeWorkerRedis(),
            raw,
            embedding_provider=MagicMock(),
        )
    assert owned_err.close_calls == 1

    # Caller-injected dispatcher is forwarded and never closed.
    injected = _SpyAlertDispatcher()
    captured_injected: dict[str, Any] = {}

    async def _fake_handle_injected(**kwargs: Any) -> bool:
        captured_injected.update(kwargs)
        return True

    with (
        patch.object(worker, "get_settings", return_value=settings),
        patch.object(worker, "_build_optional_github_client", return_value=None),
        patch.object(worker, "build_default_alert_dispatcher") as mock_build_inj,
        patch.object(worker, "handle_indexing_message", side_effect=_fake_handle_injected),
    ):
        ok = await worker.process_message(
            MagicMock(),
            _FakeWorkerRedis(),
            raw,
            embedding_provider=MagicMock(),
            alert_dispatcher=injected,
        )
    assert ok is True
    mock_build_inj.assert_not_called()
    assert captured_injected["alert_dispatcher"] is injected
    assert injected.close_calls == 0


async def test_indexer_worker_run_once_wires_telemetry_and_alerts_and_cleans_up() -> None:
    worker = _load_worker_module("indexer_worker.py")
    settings = _worker_settings()
    fake_engine = _FakeWorkerEngine()
    fake_redis = _FakeWorkerRedis()
    fake_tracer_provider = MagicMock()
    owned_alerts = _SpyAlertDispatcher()
    captured_consume: dict[str, Any] = {}

    async def _fake_consume(**kwargs: Any) -> int:
        captured_consume.update(kwargs)
        return 1

    with (
        patch.object(worker, "get_settings", return_value=settings),
        patch.object(worker, "configure_logging"),
        patch.object(worker, "create_db_engine", return_value=fake_engine),
        patch.object(worker, "create_redis_client", return_value=fake_redis),
        patch.object(worker, "create_session_factory", return_value=MagicMock()),
        patch.object(worker, "_build_optional_github_client", return_value=None),
        patch.object(
            worker,
            "check_postgres_health",
            new=AsyncMock(return_value=ComponentHealth(status="ok")),
        ),
        patch.object(
            worker,
            "check_redis_health",
            new=AsyncMock(return_value=ComponentHealth(status="ok")),
        ),
        patch.object(worker, "setup_telemetry", return_value=fake_tracer_provider) as mock_otel,
        patch.object(
            worker,
            "build_default_alert_dispatcher",
            return_value=owned_alerts,
        ) as mock_alerts,
        patch.object(worker, "consume_indexing_once", side_effect=_fake_consume),
    ):
        rc = await worker.run(check_only=False, once=True)

    assert rc == 0
    mock_otel.assert_called_once_with(
        service_name="repomedic-test-indexer",
        enabled=True,
        otlp_endpoint="http://127.0.0.1:4318/v1/traces",
    )
    mock_alerts.assert_called_once_with(alert_webhook_url="https://hooks.example.test/alert")
    assert captured_consume["alert_dispatcher"] is owned_alerts
    assert owned_alerts.close_calls == 1
    assert fake_redis.close_calls == 1
    assert fake_engine.dispose_calls == 1
    fake_tracer_provider.shutdown.assert_called_once()


async def test_agent_worker_process_message_alert_ownership_and_forwarding() -> None:
    worker = _load_worker_module("agent_worker.py")
    settings = _worker_settings()
    raw = RawStreamMessage(message_id="1-0", stream="repomedic.runs", fields={})

    owned = _SpyAlertDispatcher()
    fake_sandbox_owned = MagicMock()
    captured_owned: dict[str, Any] = {}

    async def _fake_handle_owned(**kwargs: Any) -> bool:
        captured_owned.update(kwargs)
        return True

    with (
        patch.object(worker, "get_settings", return_value=settings),
        patch.object(worker, "build_llm_provider", return_value=MagicMock()),
        patch.object(worker, "_build_optional_github_client", return_value=None),
        patch.object(worker, "build_default_alert_dispatcher", return_value=owned) as mock_build,
        patch.object(
            worker,
            "DockerSandboxAdapter",
            return_value=fake_sandbox_owned,
        ) as mock_sandbox_cls,
        patch.object(worker, "handle_agent_message", side_effect=_fake_handle_owned),
    ):
        ok = await worker.process_message(
            MagicMock(),
            _FakeWorkerRedis(),
            raw,
            embedding_provider=MagicMock(),
        )
    assert ok is True
    mock_build.assert_called_once_with(alert_webhook_url=settings.app.alert_webhook_url)
    mock_sandbox_cls.assert_called_once_with(settings=settings.sandbox, alert_dispatcher=owned)
    assert captured_owned["sandbox_adapter"] is fake_sandbox_owned
    assert captured_owned["alert_dispatcher"] is owned
    fake_sandbox_owned.close.assert_called_once()
    assert owned.close_calls == 1

    # Caller-injected dispatcher is forwarded to both sandbox and handler and never closed.
    injected = _SpyAlertDispatcher()
    fake_sandbox_inj = MagicMock()
    captured_inj: dict[str, Any] = {}

    async def _fake_handle_inj(**kwargs: Any) -> bool:
        captured_inj.update(kwargs)
        return True

    with (
        patch.object(worker, "get_settings", return_value=settings),
        patch.object(worker, "build_llm_provider", return_value=MagicMock()),
        patch.object(worker, "_build_optional_github_client", return_value=None),
        patch.object(worker, "build_default_alert_dispatcher") as mock_build_inj,
        patch.object(
            worker,
            "DockerSandboxAdapter",
            return_value=fake_sandbox_inj,
        ) as mock_sandbox_inj,
        patch.object(worker, "handle_agent_message", side_effect=_fake_handle_inj),
    ):
        ok = await worker.process_message(
            MagicMock(),
            _FakeWorkerRedis(),
            raw,
            embedding_provider=MagicMock(),
            alert_dispatcher=injected,
        )
    assert ok is True
    mock_build_inj.assert_not_called()
    mock_sandbox_inj.assert_called_once_with(settings=settings.sandbox, alert_dispatcher=injected)
    assert captured_inj["sandbox_adapter"] is fake_sandbox_inj
    assert captured_inj["alert_dispatcher"] is injected
    fake_sandbox_inj.close.assert_called_once()
    assert injected.close_calls == 0


async def test_agent_worker_run_once_wires_telemetry_and_alerts_and_cleans_up() -> None:
    worker = _load_worker_module("agent_worker.py")
    settings = _worker_settings()
    fake_engine = _FakeWorkerEngine()
    fake_redis = _FakeWorkerRedis()
    fake_tracer_provider = MagicMock()
    owned_alerts = _SpyAlertDispatcher()
    fake_sandbox = MagicMock()
    captured_consume: dict[str, Any] = {}

    async def _fake_consume(**kwargs: Any) -> int:
        captured_consume.update(kwargs)
        return 1

    with (
        patch.object(worker, "get_settings", return_value=settings),
        patch.object(worker, "configure_logging"),
        patch.object(worker, "create_db_engine", return_value=fake_engine),
        patch.object(worker, "create_redis_client", return_value=fake_redis),
        patch.object(worker, "create_session_factory", return_value=MagicMock()),
        patch.object(worker, "build_llm_provider", return_value=MagicMock()),
        patch.object(worker, "_build_optional_github_client", return_value=None),
        patch.object(
            worker,
            "check_postgres_health",
            new=AsyncMock(return_value=ComponentHealth(status="ok")),
        ),
        patch.object(
            worker,
            "check_redis_health",
            new=AsyncMock(return_value=ComponentHealth(status="ok")),
        ),
        patch.object(
            worker,
            "check_docker_sandbox_health",
            new=AsyncMock(return_value=ComponentHealth(status="ok")),
        ),
        patch.object(worker, "setup_telemetry", return_value=fake_tracer_provider) as mock_otel,
        patch.object(
            worker,
            "build_default_alert_dispatcher",
            return_value=owned_alerts,
        ) as mock_alerts,
        patch.object(worker, "DockerSandboxAdapter", return_value=fake_sandbox) as mock_sandbox,
        patch.object(worker, "consume_agent_once", side_effect=_fake_consume),
    ):
        rc = await worker.run(check_only=False, once=True)

    assert rc == 0
    mock_otel.assert_called_once_with(
        service_name="repomedic-test-agent",
        enabled=True,
        otlp_endpoint="http://127.0.0.1:4318/v1/traces",
    )
    mock_alerts.assert_called_once_with(alert_webhook_url="https://hooks.example.test/alert")
    mock_sandbox.assert_called_once_with(settings=settings.sandbox, alert_dispatcher=owned_alerts)
    assert captured_consume["sandbox_adapter"] is fake_sandbox
    assert captured_consume["alert_dispatcher"] is owned_alerts
    fake_sandbox.close.assert_called_once()
    assert owned_alerts.close_calls == 1
    assert fake_redis.close_calls == 1
    assert fake_engine.dispose_calls == 1
    fake_tracer_provider.shutdown.assert_called_once()


@pytest.mark.parametrize("worker_file", ["indexer_worker.py", "agent_worker.py"])
async def test_workers_check_only_does_not_init_otel_or_alerts(worker_file: str) -> None:
    worker = _load_worker_module(worker_file)
    settings = _worker_settings()
    fake_engine = _FakeWorkerEngine()
    fake_redis = _FakeWorkerRedis()

    def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        _ = (args, kwargs)
        raise AssertionError("check_only must not initialize OTel or AlertDispatcher")

    extra_patches: list[Any] = []
    if worker_file == "agent_worker.py":
        extra_patches.append(
            patch.object(
                worker,
                "check_docker_sandbox_health",
                new=AsyncMock(return_value=ComponentHealth(status="ok")),
            )
        )

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(worker, "get_settings", return_value=settings))
        stack.enter_context(patch.object(worker, "configure_logging"))
        stack.enter_context(patch.object(worker, "create_db_engine", return_value=fake_engine))
        stack.enter_context(patch.object(worker, "create_redis_client", return_value=fake_redis))
        stack.enter_context(
            patch.object(worker, "_build_optional_github_client", return_value=None)
        )
        stack.enter_context(
            patch.object(
                worker,
                "check_postgres_health",
                new=AsyncMock(return_value=ComponentHealth(status="ok")),
            )
        )
        stack.enter_context(
            patch.object(
                worker,
                "check_redis_health",
                new=AsyncMock(return_value=ComponentHealth(status="ok")),
            )
        )
        stack.enter_context(patch.object(worker, "setup_telemetry", side_effect=_fail_if_called))
        stack.enter_context(
            patch.object(worker, "build_default_alert_dispatcher", side_effect=_fail_if_called)
        )
        for extra in extra_patches:
            stack.enter_context(extra)
        rc = await worker.run(check_only=True)

    assert rc == 0
    assert fake_redis.close_calls == 1
    assert fake_engine.dispose_calls == 1
