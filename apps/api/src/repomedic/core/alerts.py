"""Structured, secret-redacting, best-effort alert hooks for API and worker boundaries."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from repomedic.core.logging import get_logger
from repomedic.core.telemetry import is_sensitive_key

logger = get_logger(__name__)

AlertSeverity = Literal["warning", "critical"]


def _redact_value(value: object) -> object:
    if isinstance(value, Mapping):
        return redact_alert_details(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    return value


def redact_alert_details(details: Mapping[str, object]) -> dict[str, object]:
    """Recursively redact sensitive keys from structured alert detail payloads."""
    sanitized: dict[str, object] = {}
    for raw_key, value in details.items():
        key = str(raw_key)
        if is_sensitive_key(key):
            sanitized[key] = "[REDACTED]"
        else:
            sanitized[key] = _redact_value(value)
    return sanitized


class AlertEvent(BaseModel):
    """Typed structured alert event emitted on rate limits, DLQs, guardrails, and errors."""

    model_config = ConfigDict(frozen=True)

    alert_type: str = Field(min_length=1, max_length=128)
    severity: AlertSeverity = "warning"
    service: str = Field(min_length=1, max_length=128)
    summary: str = Field(min_length=1, max_length=1_000)
    run_id: str | None = None
    repository_id: str | None = None
    details: dict[str, object] = Field(default_factory=dict)
    timestamp_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("details", mode="before")
    @classmethod
    def _redact_details(cls, value: object) -> dict[str, object]:
        if value is None:
            return {}
        if isinstance(value, Mapping):
            return redact_alert_details(value)
        return {"value": str(value)}


class AlertSink(Protocol):
    """Async destination consuming structured `AlertEvent` instances."""

    async def emit(self, alert: AlertEvent) -> None: ...


class StructuredLogAlertSink:
    """Emits every alert as a structured `alert.triggered` JSON log event."""

    async def emit(self, alert: AlertEvent) -> None:
        log_fn = logger.error if alert.severity == "critical" else logger.warning
        log_fn(
            "alert.triggered",
            alert_type=alert.alert_type,
            severity=alert.severity,
            service=alert.service,
            summary=alert.summary,
            run_id=alert.run_id,
            repository_id=alert.repository_id,
            details=alert.details,
            timestamp_utc=alert.timestamp_utc.isoformat(),
        )


class WebhookAlertSink:
    """Best-effort HTTP POST alert sink with short timeout and client ownership tracking."""

    def __init__(
        self,
        webhook_url: str,
        *,
        timeout_seconds: float = 3.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._webhook_url = webhook_url.strip()
        self._timeout_seconds = timeout_seconds
        self._client = client
        self._owns_client = False

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout_seconds)
            self._owns_client = True
        return self._client

    async def emit(self, alert: AlertEvent) -> None:
        client = self._get_client()
        try:
            response = await client.post(
                self._webhook_url,
                json=alert.model_dump(mode="json"),
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"Alert webhook returned HTTP {exc.response.status_code}"
            ) from None
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Alert webhook request failed ({type(exc).__name__})") from None

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None
            self._owns_client = False


class RecordingAlertSink:
    """In-memory alert sink used by offline unit and integration tests."""

    def __init__(self) -> None:
        self.events: list[AlertEvent] = []

    async def emit(self, alert: AlertEvent) -> None:
        self.events.append(alert)


class AlertDispatcher:
    """Best-effort fan-out dispatcher that never raises into request or worker callers."""

    def __init__(self, sinks: Sequence[AlertSink] | None = None) -> None:
        self._sinks: tuple[AlertSink, ...] = (
            tuple(sinks) if sinks is not None else (StructuredLogAlertSink(),)
        )

    async def emit(self, alert: AlertEvent) -> None:
        for sink in self._sinks:
            try:
                await sink.emit(alert)
            except Exception as exc:  # noqa: BLE001 - alerts must never fail callers
                logger.warning(
                    "alert.sink_failed",
                    sink=type(sink).__name__,
                    alert_type=alert.alert_type,
                    error=f"{type(exc).__name__}: {exc}",
                )

    async def aclose(self) -> None:
        for sink in self._sinks:
            close_fn = getattr(sink, "aclose", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    await close_fn()


def build_default_alert_dispatcher(
    *,
    alert_webhook_url: str | None = None,
) -> AlertDispatcher:
    """Build the default alert dispatcher (structured log sink + optional webhook sink)."""
    sinks: list[AlertSink] = [StructuredLogAlertSink()]
    cleaned_url = alert_webhook_url.strip() if alert_webhook_url else ""
    if cleaned_url:
        sinks.append(WebhookAlertSink(cleaned_url))
    return AlertDispatcher(sinks)


_DEFAULT_DISPATCHER = AlertDispatcher()


async def emit_alert(
    dispatcher: AlertDispatcher | None,
    *,
    alert_type: str,
    service: str,
    summary: str,
    severity: AlertSeverity = "warning",
    run_id: str | None = None,
    repository_id: str | None = None,
    details: Mapping[str, object] | None = None,
) -> None:
    """Build and dispatch a structured `AlertEvent` safely without raising."""
    target = dispatcher if dispatcher is not None else _DEFAULT_DISPATCHER
    event = AlertEvent(
        alert_type=alert_type,
        severity=severity,
        service=service,
        summary=summary[:1_000],
        run_id=run_id,
        repository_id=repository_id,
        details=dict(details) if details is not None else {},
    )
    await target.emit(event)
