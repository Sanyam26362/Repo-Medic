"""OpenTelemetry setup stub (Phase 0).

Full exporter wiring (OTLP) and span instrumentation for runs/tools/sandbox
will be completed in Phase 6–7.
"""

from __future__ import annotations

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider


def setup_telemetry(service_name: str, enabled: bool = False) -> TracerProvider:
    """Initialize a minimal TracerProvider without exporting spans in Phase 0."""
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)
    if enabled:
        trace.set_tracer_provider(provider)
    return provider
