"""RepoMedic FastAPI application entrypoint (Phase 0 scaffold)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from repomedic import __version__
from repomedic.core.alerts import AlertDispatcher, build_default_alert_dispatcher
from repomedic.core.config import Settings, get_settings
from repomedic.core.db import (
    ComponentHealth,
    check_postgres_health,
    create_db_engine,
    create_session_factory,
)
from repomedic.core.logging import CorrelationIdMiddleware, configure_logging, get_logger
from repomedic.core.rate_limit import FixedWindowRateLimiter, SSEConnectionLimiter
from repomedic.core.redis import check_redis_health, create_redis_client
from repomedic.core.telemetry import setup_telemetry
from repomedic.modules.evals.router import router as evals_router
from repomedic.modules.github import (
    GitHubClient,
    HttpxGitHubClient,
    build_optional_github_client,
)
from repomedic.modules.github.router import router as github_webhook_router
from repomedic.modules.repos.router import router as repos_router
from repomedic.modules.runs.router import router as runs_router


class HealthResponse(BaseModel):
    """Liveness response payload for GET /healthz."""

    status: Literal["ok"]
    service: str


class ReadinessComponents(BaseModel):
    """Individual dependency checks included in GET /readyz."""

    postgres: ComponentHealth
    redis: ComponentHealth


class ReadyResponse(BaseModel):
    """Readiness response payload for GET /readyz."""

    status: Literal["ready", "degraded"]
    service: str
    version: str
    components: ReadinessComponents


def create_app(
    settings: Settings | None = None,
    *,
    github_client: GitHubClient | None = None,
    alert_dispatcher: AlertDispatcher | None = None,
    rate_limiter: FixedWindowRateLimiter | None = None,
    sse_limiter: SSEConnectionLimiter | None = None,
) -> FastAPI:
    """Create and configure the RepoMedic FastAPI application."""
    resolved_settings = settings or get_settings()
    owned_alert_dispatcher: AlertDispatcher | None = None
    if alert_dispatcher is None:
        owned_alert_dispatcher = build_default_alert_dispatcher(
            alert_webhook_url=resolved_settings.app.alert_webhook_url
        )
        resolved_alert_dispatcher = owned_alert_dispatcher
    else:
        resolved_alert_dispatcher = alert_dispatcher

    resolved_rate_limiter = (
        rate_limiter if rate_limiter is not None else FixedWindowRateLimiter()
    )
    resolved_sse_limiter = (
        sse_limiter
        if sse_limiter is not None
        else SSEConnectionLimiter(
            max_per_run=resolved_settings.app.max_sse_connections_per_run,
            max_total=resolved_settings.app.max_sse_connections_total,
        )
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        configure_logging(
            log_level=resolved_settings.app.log_level,
            service_name=resolved_settings.app.service_name,
        )
        tracer_provider = setup_telemetry(
            service_name=resolved_settings.app.otel_service_name,
            enabled=resolved_settings.app.otel_enabled,
            otlp_endpoint=resolved_settings.app.otel_exporter_otlp_endpoint,
        )
        logger = get_logger(__name__)

        engine = create_db_engine(resolved_settings.app.database_url)
        session_factory = create_session_factory(engine)
        redis_client = create_redis_client(resolved_settings.app.redis_url)
        if rate_limiter is None:
            resolved_rate_limiter.bind_redis(redis_client)
        owned_github_client: HttpxGitHubClient | None = None
        if github_client is None:
            owned_github_client = build_optional_github_client(resolved_settings.app)
            resolved_github_client: GitHubClient | None = owned_github_client
        else:
            resolved_github_client = github_client

        application.state.settings = resolved_settings
        application.state.db_engine = engine
        application.state.session_factory = session_factory
        application.state.redis_client = redis_client
        application.state.github_client = resolved_github_client
        application.state.alert_dispatcher = resolved_alert_dispatcher
        application.state.rate_limiter = resolved_rate_limiter
        application.state.sse_limiter = resolved_sse_limiter

        logger.info(
            "api_startup",
            env=resolved_settings.app.app_env,
            version=__version__,
            github_app_configured=resolved_github_client is not None,
            rate_limit_enabled=resolved_settings.app.rate_limit_enabled,
            otel_enabled=resolved_settings.app.otel_enabled,
        )
        try:
            yield
        finally:
            if rate_limiter is None:
                resolved_rate_limiter.bind_redis(None)
            if owned_github_client is not None:
                await owned_github_client.aclose()
            if owned_alert_dispatcher is not None:
                await owned_alert_dispatcher.aclose()
            await redis_client.aclose()
            await engine.dispose()
            tracer_provider.shutdown()
            logger.info("api_shutdown")

    application = FastAPI(
        title="RepoMedic API",
        version=__version__,
        description="Autonomous Issue-to-PR engineering backend (modular monolith).",
        lifespan=lifespan,
    )
    application.state.settings = resolved_settings
    application.state.github_client = github_client
    application.state.alert_dispatcher = resolved_alert_dispatcher
    application.state.rate_limiter = resolved_rate_limiter
    application.state.sse_limiter = resolved_sse_limiter

    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.app.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )
    application.add_middleware(CorrelationIdMiddleware)
    application.include_router(repos_router)
    application.include_router(runs_router)
    application.include_router(evals_router)
    application.include_router(github_webhook_router)

    @application.get("/healthz", response_model=HealthResponse, tags=["health"])
    async def healthz() -> HealthResponse:
        """Liveness probe confirming the API process is up."""
        return HealthResponse(status="ok", service=resolved_settings.app.service_name)

    @application.get(
        "/readyz",
        response_model=ReadyResponse,
        responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadyResponse}},
        tags=["health"],
    )
    async def readyz(request: Request) -> JSONResponse:
        """Readiness probe checking PostgreSQL (+ pgvector) and Redis connectivity."""
        timeout = resolved_settings.app.readiness_timeout_seconds
        postgres_health, redis_health = await asyncio.gather(
            check_postgres_health(request.app.state.db_engine, timeout_seconds=timeout),
            check_redis_health(request.app.state.redis_client, timeout_seconds=timeout),
        )

        is_ready = postgres_health.status == "ok" and redis_health.status == "ok"
        payload = ReadyResponse(
            status="ready" if is_ready else "degraded",
            service=resolved_settings.app.service_name,
            version=__version__,
            components=ReadinessComponents(postgres=postgres_health, redis=redis_health),
        )
        http_status = status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(status_code=http_status, content=payload.model_dump())

    return application


app = create_app()
