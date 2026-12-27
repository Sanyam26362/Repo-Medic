"""RepoMedic agent worker consuming `repomedic.runs` jobs from Redis Streams."""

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
    TOPIC_RUNS,
    RawStreamMessage,
    ensure_consumer_group,
    read_group_messages,
    reclaim_stale_messages,
)
from repomedic.core.telemetry import setup_telemetry
from repomedic.modules.agent import (
    ConfidenceGateConfig,
    GuardrailConfig,
    LLMProvider,
    SandboxAdapter,
    ToolRegistry,
    build_llm_provider,
    handle_agent_message,
)
from repomedic.modules.github import (
    GitHubClient,
    HttpxGitHubClient,
    build_optional_github_client,
)
from repomedic.modules.indexing import (
    EmbeddingProvider,
    GeminiEmbeddingProvider,
    HashEmbeddingProvider,
)
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec
from repomedic.modules.sandbox import DockerSandboxAdapter, check_docker_sandbox_health

AGENT_GROUP = "agent-workers"
AGENT_SPEC = WorkerStreamSpec(
    worker_name="agent",
    stream=TOPIC_RUNS,
    group=AGENT_GROUP,
    event_type="worker.agent_job_received",
    claim_idle_ms=360_000,
)


def _default_consumer_name() -> str:
    return f"agent-{socket.gethostname()}-{os.getpid()}"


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
    spec: WorkerStreamSpec = AGENT_SPEC,
    llm_provider: LLMProvider | None = None,
    tool_registry: ToolRegistry | None = None,
    sandbox_adapter: SandboxAdapter | None = None,
    cache_root: Path | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    guardrail_config: GuardrailConfig | None = None,
    confidence_config: ConfidenceGateConfig | None = None,
    github_client: GitHubClient | None = None,
    pr_dry_run: bool = False,
    alert_dispatcher: AlertDispatcher | None = None,
) -> bool:
    """Process one agent run stream message and XACK only after DB commit."""
    settings = get_settings()
    app_settings = settings.app
    resolved_llm = llm_provider if llm_provider is not None else build_llm_provider(app_settings)
    resolved_registry = tool_registry if tool_registry is not None else ToolRegistry()
    resolved_cache_root = (
        cache_root if cache_root is not None else Path(app_settings.snapshot_cache_dir)
    )
    resolved_embedder = (
        embedding_provider if embedding_provider is not None else _build_embedding_provider()
    )
    resolved_guardrails = (
        guardrail_config
        if guardrail_config is not None
        else GuardrailConfig(
            max_steps=app_settings.max_agent_steps,
            max_tokens=app_settings.max_issue_tokens,
            max_cost_usd=app_settings.max_issue_budget_usd,
            timeout_seconds=app_settings.agent_timeout_seconds,
        )
    )
    resolved_confidence = (
        confidence_config
        if confidence_config is not None
        else ConfidenceGateConfig(min_confidence_score=app_settings.min_confidence_score)
    )
    owned_alerts: AlertDispatcher | None = None
    owned_sandbox: DockerSandboxAdapter | None = None
    owned_github: HttpxGitHubClient | None = None
    try:
        if alert_dispatcher is None:
            owned_alerts = build_default_alert_dispatcher(
                alert_webhook_url=app_settings.alert_webhook_url
            )
            resolved_alerts = owned_alerts
        else:
            resolved_alerts = alert_dispatcher
        if sandbox_adapter is None:
            owned_sandbox = DockerSandboxAdapter(
                settings=settings.sandbox,
                alert_dispatcher=resolved_alerts,
            )
            resolved_sandbox: SandboxAdapter = owned_sandbox
        else:
            resolved_sandbox = sandbox_adapter
        if github_client is None:
            owned_github = _build_optional_github_client(app_settings)
            resolved_github: GitHubClient | None = owned_github
        else:
            resolved_github = github_client
        return await handle_agent_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=raw_message,
            spec=spec,
            consumer=consumer or _default_consumer_name(),
            llm_provider=resolved_llm,
            tool_registry=resolved_registry,
            sandbox_adapter=resolved_sandbox,
            cache_root=resolved_cache_root,
            embedding_provider=resolved_embedder,
            guardrail_config=resolved_guardrails,
            confidence_config=resolved_confidence,
            github_client=resolved_github,
            pr_dry_run=pr_dry_run,
            alert_dispatcher=resolved_alerts,
        )
    finally:
        if owned_github is not None:
            await owned_github.aclose()
        if owned_sandbox is not None:
            owned_sandbox.close()
        if owned_alerts is not None:
            await owned_alerts.aclose()


async def consume_agent_once(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    spec: WorkerStreamSpec,
    consumer: str,
    llm_provider: LLMProvider,
    tool_registry: ToolRegistry,
    sandbox_adapter: SandboxAdapter,
    cache_root: Path,
    embedding_provider: EmbeddingProvider,
    guardrail_config: GuardrailConfig,
    confidence_config: ConfidenceGateConfig,
    github_client: GitHubClient | None = None,
    pr_dry_run: bool = False,
    alert_dispatcher: AlertDispatcher | None = None,
    count: int = 10,
    block_ms: int = 500,
    reclaim_stale: bool = True,
) -> int:
    """Reclaim stale entries (if enabled), read new entries, and run one agent batch."""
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
        if await handle_agent_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=raw_message,
            spec=spec,
            consumer=consumer,
            llm_provider=llm_provider,
            tool_registry=tool_registry,
            sandbox_adapter=sandbox_adapter,
            cache_root=cache_root,
            embedding_provider=embedding_provider,
            guardrail_config=guardrail_config,
            confidence_config=confidence_config,
            github_client=github_client,
            pr_dry_run=pr_dry_run,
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
    """Verify dependencies and optionally consume run jobs from Redis Streams."""
    settings = get_settings()
    configure_logging(log_level=settings.app.log_level, service_name="repomedic-agent-worker")
    logger = get_logger(__name__)

    engine = create_db_engine(settings.app.database_url)
    redis_client = create_redis_client(settings.app.redis_url)
    resolved_consumer = consumer or _default_consumer_name()
    embedding_provider = _build_embedding_provider()
    llm_configured = bool(
        (settings.app.gemini_api_key and settings.app.gemini_api_key.strip())
        or (settings.app.xai_api_key and settings.app.xai_api_key.strip())
    )

    owned_sandbox: DockerSandboxAdapter | None = None
    owned_github: HttpxGitHubClient | None = None
    owned_alerts: AlertDispatcher | None = None
    tracer_provider: TracerProvider | None = None
    try:
        owned_github = _build_optional_github_client(settings.app)
        timeout = settings.app.readiness_timeout_seconds
        pg_health, redis_health, sandbox_health = await asyncio.gather(
            check_postgres_health(engine, timeout_seconds=timeout),
            check_redis_health(redis_client, timeout_seconds=timeout),
            check_docker_sandbox_health(settings.sandbox, timeout_seconds=timeout),
        )
        all_ok = (
            pg_health.status == "ok"
            and redis_health.status == "ok"
            and sandbox_health.status == "ok"
        )
        logger.info(
            "worker_dependency_check",
            worker="agent",
            postgres=pg_health.model_dump(),
            redis=redis_health.model_dump(),
            sandbox=sandbox_health.model_dump(),
            embedding_provider=type(embedding_provider).__name__,
            llm_configured=llm_configured,
            github_app_configured=owned_github is not None,
            sandbox_adapter="DockerSandboxAdapter",
            ready=all_ok,
        )

        if check_only:
            return 0 if all_ok else 1

        if not all_ok:
            return 1

        tracer_provider = setup_telemetry(
            service_name=f"{settings.app.otel_service_name}-agent",
            enabled=settings.app.otel_enabled,
            otlp_endpoint=settings.app.otel_exporter_otlp_endpoint,
        )
        owned_alerts = build_default_alert_dispatcher(
            alert_webhook_url=settings.app.alert_webhook_url
        )

        llm_provider = build_llm_provider(settings.app)
        tool_registry = ToolRegistry()
        owned_sandbox = DockerSandboxAdapter(
            settings=settings.sandbox,
            alert_dispatcher=owned_alerts,
        )
        sandbox_adapter = owned_sandbox
        cache_root = Path(settings.app.snapshot_cache_dir)
        guardrail_config = GuardrailConfig(
            max_steps=settings.app.max_agent_steps,
            max_tokens=settings.app.max_issue_tokens,
            max_cost_usd=settings.app.max_issue_budget_usd,
            timeout_seconds=settings.app.agent_timeout_seconds,
        )
        confidence_config = ConfidenceGateConfig(
            min_confidence_score=settings.app.min_confidence_score
        )

        session_factory = create_session_factory(engine)
        if once:
            processed = await consume_agent_once(
                session_factory=session_factory,
                redis_client=redis_client,
                spec=AGENT_SPEC,
                consumer=resolved_consumer,
                llm_provider=llm_provider,
                tool_registry=tool_registry,
                sandbox_adapter=sandbox_adapter,
                cache_root=cache_root,
                embedding_provider=embedding_provider,
                guardrail_config=guardrail_config,
                confidence_config=confidence_config,
                github_client=owned_github,
                alert_dispatcher=owned_alerts,
            )
            logger.info(
                "worker_once_completed",
                worker="agent",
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
            worker="agent",
            stream=AGENT_SPEC.stream,
            group=AGENT_SPEC.group,
            consumer=resolved_consumer,
            llm_provider=llm_provider.provider_name,
            llm_model=llm_provider.model_name,
            github_app_configured=owned_github is not None,
        )
        await ensure_consumer_group(redis_client, AGENT_SPEC.stream, AGENT_SPEC.group)
        while not stop_event.is_set():
            await consume_agent_once(
                session_factory=session_factory,
                redis_client=redis_client,
                spec=AGENT_SPEC,
                consumer=resolved_consumer,
                llm_provider=llm_provider,
                tool_registry=tool_registry,
                sandbox_adapter=sandbox_adapter,
                cache_root=cache_root,
                embedding_provider=embedding_provider,
                guardrail_config=guardrail_config,
                confidence_config=confidence_config,
                github_client=owned_github,
                alert_dispatcher=owned_alerts,
            )
        return 0
    finally:
        if owned_github is not None:
            await owned_github.aclose()
        if owned_sandbox is not None:
            owned_sandbox.close()
        if owned_alerts is not None:
            await owned_alerts.aclose()
        await redis_client.aclose()
        await engine.dispose()
        if tracer_provider is not None:
            tracer_provider.shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description="RepoMedic agent worker")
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
