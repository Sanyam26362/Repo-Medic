"""OpenTelemetry setup, OTLP/HTTP export, tracer helper, and secret-safe span attributes."""

from __future__ import annotations

from collections.abc import Mapping

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.util.types import AttributeValue

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "api_key",
    "private_key",
    "authorization",
    "pem",
    "database_url",
    "redis_url",
)


def is_sensitive_key(key: str) -> bool:
    """Return True if a metadata/attribute key name appears to carry credentials."""
    lowered = key.lower()
    return any(tok in lowered for tok in _SENSITIVE_KEY_TOKENS)


def safe_span_attributes(
    attrs: Mapping[str, object] | None,
) -> dict[str, AttributeValue]:
    """Filter out sensitive keys and coerce remaining values to OTel-safe primitive types."""
    if not attrs:
        return {}
    safe: dict[str, AttributeValue] = {}
    for raw_key, value in attrs.items():
        key = str(raw_key)
        if is_sensitive_key(key):
            continue
        if isinstance(value, (bool, str, int, float)):
            safe[key] = value
        elif value is not None:
            safe[key] = str(value)[:512]
    return safe


def setup_telemetry(
    service_name: str,
    enabled: bool = False,
    *,
    otlp_endpoint: str | None = None,
    span_exporter: SpanExporter | None = None,
) -> TracerProvider:
    """Initialize a TracerProvider with optional injected or OTLP/HTTP span exporter."""
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)
    cleaned_endpoint = otlp_endpoint.strip() if otlp_endpoint else None

    if span_exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    elif enabled and cleaned_endpoint:
        exporter = OTLPSpanExporter(endpoint=cleaned_endpoint)
        provider.add_span_processor(BatchSpanProcessor(exporter))

    if enabled or span_exporter is not None:
        trace.set_tracer_provider(provider)
    return provider


def get_tracer(name: str = "repomedic") -> trace.Tracer:
    """Return a named OpenTelemetry tracer from the active TracerProvider."""
    return trace.get_tracer(name)
