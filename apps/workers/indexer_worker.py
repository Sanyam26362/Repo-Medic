"""RepoMedic indexer worker consuming `repomedic.indexing` jobs from Redis Streams."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import socket
from pathlib import Path

from opentelemetry.sdk.trace import TracerProvider
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.alerts import AlertDispatcher, build_default_alert_dispatcher
from repomedic.core.config import get_settings
from repomedic.core.db import check_postgres_health, create_db_engine, create_session_factory
from repomedic.core.logging import configure_logging, get_logger
from repomedic.core.redis import check_redis_health, create_redis_client
from repomedic.core.streams import (
    TOPIC_INDEXING,
    RawStreamMessage,
    ensure_consumer_group,
    read_group_messages,
    reclaim_stale_messages,
)
from repomedic.core.telemetry import setup_telemetry
from repomedic.modules.github import (
    GitHubClient,
    HttpxGitHubClient,
    build_optional_github_client,
)
from repomedic.modules.indexing import (
    EmbeddingProvider,
    GeminiEmbeddingProvider,
    HashEmbeddingProvider,
    handle_indexing_message,
)
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec

INDEXER_GROUP = "indexer-workers"
INDEXER_SPEC = WorkerStreamSpec(
    worker_name="indexer",
    stream=TOPIC_INDEXING,
    group=INDEXER_GROUP,
    event_type="worker.indexing_completed",
    claim_idle_ms=180_000,
)


def _default_consumer_name() -> str:
    return f"indexer-{socket.gethostname()}-{os.getpid()}"


def _build_embedding_provider() -> EmbeddingProvider:
    settings = get_settings().app
    if settings.gemini_api_key and settings.gemini_api_key.strip():
        return GeminiEmbeddingProvider(
            api_key=settings.gemini_api_key,
            model_name=settings.embedding_model,
        )
    return HashEmbeddingProvider()


_build_optional_github_client = build_optional_github_client


async def process_message(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    raw_message: RawStreamMessage,
    *,
    consumer: str | None = None,
    spec: WorkerStreamSpec = INDEXER_SPEC,
    cache_root: Path | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    github_client: GitHubClient | None = None,
    alert_dispatcher: AlertDispatcher | None = None,
) -> bool:
    """Process one indexing stream message and XACK only after DB commit."""
    app_settings = get_settings().app
    resolved_cache_root = (
        cache_root if cache_root is not None else Path(app_settings.snapshot_cache_dir)
    )
    resolved_provider = (
        embedding_provider if embedding_provider is not None else _build_embedding_provider()
    )
    owned_github: HttpxGitHubClient | None = None
    owned_alerts: AlertDispatcher | None = None
    try:
        if github_client is None:
            owned_github = _build_optional_github_client(app_settings)
            resolved_github: GitHubClient | None = owned_github
        else:
            resolved_github = github_client
        if alert_dispatcher is None:
            owned_alerts = build_default_alert_dispatcher(
                alert_webhook_url=app_settings.alert_webhook_url
            )
            resolved_alerts = owned_alerts
        else:
            resolved_alerts = alert_dispatcher
        return await handle_indexing_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=raw_message,
            spec=spec,
            consumer=consumer or _default_consumer_name(),
            cache_root=resolved_cache_root,
            embedding_provider=resolved_provider,
            github_client=resolved_github,
            alert_dispatcher=resolved_alerts,
        )
    finally:
        if owned_github is not None:
            await owned_github.aclose()
        if owned_alerts is not None:
            await owned_alerts.aclose()


async def consume_indexing_once(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    spec: WorkerStreamSpec,
    consumer: str,
    cache_root: Path,
    embedding_provider: EmbeddingProvider,
    github_client: GitHubClient | None = None,
    alert_dispatcher: AlertDispatcher | None = None,
    count: int = 10,
    block_ms: int = 500,
    reclaim_stale: bool = True,
) -> int:
    """Reclaim stale entries (if enabled), read new entries, and index one batch."""
    await ensure_consumer_group(redis_client, spec.stream, spec.group)
    messages: list[RawStreamMessage] = []
    if reclaim_stale:
        messages.extend(
            await reclaim_stale_messages(
                redis_client,
                stream=spec.stream,
                group=spec.group,
                consumer=consumer,
                min_idle_time_ms=spec.claim_idle_ms,
                count=count,
            )
        )
    if len(messages) < count:
        messages.extend(
            await read_group_messages(
                redis_client,
                stream=spec.stream,
                group=spec.group,
                consumer=consumer,
                count=count - len(messages),
                block_ms=block_ms,
            )
        )

    processed = 0
    for raw_message in messages:
        if await handle_indexing_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=raw_message,
            spec=spec,
            consumer=consumer,
            cache_root=cache_root,
            embedding_provider=embedding_provider,
            github_client=github_client,
            alert_dispatcher=alert_dispatcher,
        ):
            processed += 1
    return processed


async def run(
    *,
    check_only: bool,
    once: bool = False,
    consumer: str | None = None,
) -> int:
    """Verify dependencies and optionally consume indexing jobs from Redis Streams."""
    settings = get_settings()
    configure_logging(log_level=settings.app.log_level, service_name="repomedic-indexer-worker")
    logger = get_logger(__name__)

    engine = create_db_engine(settings.app.database_url)
    redis_client = create_redis_client(settings.app.redis_url)
    resolved_consumer = consumer or _default_consumer_name()
    cache_root = Path(settings.app.snapshot_cache_dir)
    embedding_provider = _build_embedding_provider()

    owned_github: HttpxGitHubClient | None = None
    owned_alerts: AlertDispatcher | None = None
    tracer_provider: TracerProvider | None = None
    try:
        owned_github = _build_optional_github_client(settings.app)
        timeout = settings.app.readiness_timeout_seconds
        pg_health, redis_health = await asyncio.gather(
            check_postgres_health(engine, timeout_seconds=timeout),
            check_redis_health(redis_client, timeout_seconds=timeout),
        )
        all_ok = pg_health.status == "ok" and redis_health.status == "ok"
        logger.info(
            "worker_dependency_check",
            worker="indexer",
            postgres=pg_health.model_dump(),
            redis=redis_health.model_dump(),
            embedding_provider=type(embedding_provider).__name__,
            embedding_model=embedding_provider.model_name,
            github_app_configured=owned_github is not None,
            ready=all_ok,
        )

        if check_only:
            return 0 if all_ok else 1

        if not all_ok:
            return 1

        tracer_provider = setup_telemetry(
            service_name=f"{settings.app.otel_service_name}-indexer",
            enabled=settings.app.otel_enabled,
            otlp_endpoint=settings.app.otel_exporter_otlp_endpoint,
        )
        owned_alerts = build_default_alert_dispatcher(
            alert_webhook_url=settings.app.alert_webhook_url
        )

        session_factory = create_session_factory(engine)
        if once:
            processed = await consume_indexing_once(
                session_factory=session_factory,
                redis_client=redis_client,
                spec=INDEXER_SPEC,
                consumer=resolved_consumer,
                cache_root=cache_root,
                embedding_provider=embedding_provider,
                github_client=owned_github,
                alert_dispatcher=owned_alerts,
            )
            logger.info(
                "worker_once_completed",
                worker="indexer",
                consumer=resolved_consumer,
                processed=processed,
            )
            return 0

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Windows event loops do not support add_signal_handler for all signals.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop_event.set)

        logger.info(
            "worker_consuming",
            worker="indexer",
            stream=INDEXER_SPEC.stream,
            group=INDEXER_SPEC.group,
            consumer=resolved_consumer,
            embedding_provider=type(embedding_provider).__name__,
            embedding_model=embedding_provider.model_name,
            github_app_configured=owned_github is not None,
        )
        await ensure_consumer_group(redis_client, INDEXER_SPEC.stream, INDEXER_SPEC.group)
        while not stop_event.is_set():
            await consume_indexing_once(
                session_factory=session_factory,
                redis_client=redis_client,
                spec=INDEXER_SPEC,
                consumer=resolved_consumer,
                cache_root=cache_root,
                embedding_provider=embedding_provider,
                github_client=owned_github,
                alert_dispatcher=owned_alerts,
            )
        return 0
    finally:
        if owned_github is not None:
            await owned_github.aclose()
        if owned_alerts is not None:
            await owned_alerts.aclose()
        await redis_client.aclose()
        await engine.dispose()
        if tracer_provider is not None:
            tracer_provider.shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description="RepoMedic indexer worker")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run a one-shot Postgres/Redis connectivity check and exit.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Consume a single batch from Redis Streams and exit.",
    )
    parser.add_argument(
        "--consumer",
        default=None,
        help="Optional Redis Streams consumer name override.",
    )
    args = parser.parse_args()
    return asyncio.run(run(check_only=args.check, once=args.once, consumer=args.consumer))


if __name__ == "__main__":
    raise SystemExit(main())
