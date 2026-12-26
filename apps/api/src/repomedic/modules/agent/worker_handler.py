"""Redis Streams handler executing `AgentOrchestrator` for `repomedic.runs` jobs."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.alerts import AlertDispatcher, emit_alert
from repomedic.core.logging import get_logger
from repomedic.core.streams import (
    RawStreamMessage,
    StreamMessage,
    ack_message,
    get_delivery_count,
    send_to_dlq,
)
from repomedic.modules.agent.confidence import ConfidenceGateConfig
from repomedic.modules.agent.guardrails import GuardrailConfig
from repomedic.modules.agent.llm import LLMProvider
from repomedic.modules.agent.orchestrator import AgentOrchestrator
from repomedic.modules.agent.registry import ToolRegistry
from repomedic.modules.agent.sandbox_adapter import SandboxAdapter
from repomedic.modules.indexing.embeddings import EmbeddingProvider
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Patch, Run, RunState
from repomedic.modules.runs.service import commit_and_publish_run_events, transition_run_state
from repomedic.modules.runs.state_machine import RunNotFoundError, can_transition, is_terminal
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec

if TYPE_CHECKING:
    from repomedic.modules.github.client import GitHubClient

logger = get_logger(__name__)


def _extract_run_id(message: StreamMessage) -> uuid.UUID:
    raw = message.payload.get("run_id")
    if raw is None and message.aggregate_type == "run":
        raw = message.aggregate_id
    if not isinstance(raw, str):
        raise ValueError("Agent message is missing a string 'run_id'")
    return uuid.UUID(raw)


async def handle_agent_message(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    raw_message: RawStreamMessage,
    spec: WorkerStreamSpec,
    consumer: str,
    llm_provider: LLMProvider,
    tool_registry: ToolRegistry,
    sandbox_adapter: SandboxAdapter,
    cache_root: Path,
    embedding_provider: EmbeddingProvider | None = None,
    guardrail_config: GuardrailConfig | None = None,
    confidence_config: ConfidenceGateConfig | None = None,
    clock: Callable[[], float] | None = None,
    github_client: GitHubClient | None = None,
    pr_dry_run: bool = False,
    alert_dispatcher: AlertDispatcher | None = None,
) -> bool:
    """Handle one `repomedic.runs` message with idempotency, post-commit XACK, and DLQ."""
    run_uuid: uuid.UUID | None = None
    run_id_log: str | None = None
    outbox_id_log: int | None = None
    topic_log: str | None = None

    try:
        message = raw_message.parse()
        outbox_id_log = message.outbox_id
        topic_log = message.topic
        run_id = _extract_run_id(message)
        run_uuid = run_id
        run_id_log = str(run_id)

        pr_enabled = (github_client is not None) or pr_dry_run

        # Short TX: check idempotency before running orchestrator.
        skip_already_done = False
        verified_resume = False
        async with session_factory() as session:
            run_row = await session.get(Run, run_id)
            if run_row is None:
                raise RunNotFoundError(run_id=run_id)
            current_state = RunState(run_row.state)
            if is_terminal(current_state):
                skip_already_done = True
            elif current_state is RunState.VERIFYING:
                verified_patch = await session.scalar(
                    select(Patch.id)
                    .where(
                        Patch.run_id == run_row.id,
                        Patch.fail_to_pass_passed.is_(True),
                        Patch.pass_to_pass_passed.is_(True),
                    )
                    .limit(1)
                )
                if verified_patch is not None:
                    if pr_enabled:
                        verified_resume = True
                    else:
                        skip_already_done = True

        if skip_already_done:
            await ack_message(
                redis_client,
                stream=raw_message.stream,
                group=spec.group,
                message_id=raw_message.message_id,
            )
            logger.info(
                "worker.agent_skipped_already_processed",
                worker=spec.worker_name,
                consumer=consumer,
                run_id=run_id_log,
                stream_message_id=raw_message.message_id,
            )
            return True

        ready_for_pr = verified_resume
        final_state = RunState.VERIFYING
        steps_used = 0
        tokens_used = 0
        cost_usd_str = "0.0000"
        termination_reason: str | None = "verified_resume" if verified_resume else None

        if not verified_resume:
            orchestrator = (
                AgentOrchestrator(
                    session_factory=session_factory,
                    llm_provider=llm_provider,
                    tool_registry=tool_registry,
                    sandbox_adapter=sandbox_adapter,
                    cache_root=cache_root,
                    embedding_provider=embedding_provider,
                    guardrail_config=guardrail_config,
                    confidence_config=confidence_config,
                    clock=clock,
                    redis_client=redis_client,
                    alert_dispatcher=alert_dispatcher,
                )
                if clock is not None
                else AgentOrchestrator(
                    session_factory=session_factory,
                    llm_provider=llm_provider,
                    tool_registry=tool_registry,
                    sandbox_adapter=sandbox_adapter,
                    cache_root=cache_root,
                    embedding_provider=embedding_provider,
                    guardrail_config=guardrail_config,
                    confidence_config=confidence_config,
                    redis_client=redis_client,
                    alert_dispatcher=alert_dispatcher,
                )
            )
            result = await orchestrator.run(run_id)
            ready_for_pr = result.ready_for_pr
            final_state = result.final_state
            steps_used = result.steps_used
            tokens_used = result.tokens_used
            cost_usd_str = str(result.cost_usd)
            termination_reason = result.termination_reason

        pr_number: int | None = None
        pr_url: str | None = None
        if pr_enabled and ready_for_pr:
            async with session_factory() as session:
                run_meta = await session.get(Run, run_id)
                if run_meta is None:
                    raise RunNotFoundError(run_id=run_id)
                repo_meta = await session.get(Repository, run_meta.repository_id)
                repository_id = run_meta.repository_id
                commit_sha = run_meta.commit_sha
                installation_id = repo_meta.installation_id if repo_meta is not None else None

            if pr_dry_run or installation_id is not None:
                from repomedic.modules.github.pr_service import create_pr_for_verified_run

                pr_result = await create_pr_for_verified_run(
                    session_factory=session_factory,
                    github_client=github_client,
                    run_id=run_id,
                    snapshot_root=cache_root / str(repository_id) / commit_sha,
                    dry_run=pr_dry_run,
                    redis_client=redis_client,
                )
                pr_number = pr_result.pr_number
                pr_url = pr_result.pr_url
                if not pr_dry_run and pr_result.pr_number is not None:
                    final_state = RunState.PR_CREATED
            else:
                logger.info(
                    "worker.pr_skipped_no_installation_id",
                    worker=spec.worker_name,
                    consumer=consumer,
                    run_id=run_id_log,
                    repository_id=str(repository_id),
                )

        # XACK strictly after final DB state (PR_CREATED, VERIFYING, or terminal) commits.
        await ack_message(
            redis_client,
            stream=raw_message.stream,
            group=spec.group,
            message_id=raw_message.message_id,
        )
        logger.info(
            "worker.agent_message_processed",
            worker=spec.worker_name,
            consumer=consumer,
            run_id=run_id_log,
            final_state=final_state.value,
            ready_for_pr=ready_for_pr,
            pr_number=pr_number,
            pr_url=pr_url,
            steps_used=steps_used,
            tokens_used=tokens_used,
            cost_usd=cost_usd_str,
            termination_reason=termination_reason,
            stream_message_id=raw_message.message_id,
            outbox_id=outbox_id_log,
            topic=topic_log,
        )
        return True
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        deliveries = await get_delivery_count(
            redis_client,
            stream=raw_message.stream,
            group=spec.group,
            message_id=raw_message.message_id,
        )
        if deliveries >= spec.max_deliveries:
            if run_uuid is not None:
                try:
                    async with session_factory() as fail_session:
                        run_row = await fail_session.scalar(
                            select(Run)
                            .where(Run.id == run_uuid)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                        if run_row is not None:
                            state_now = RunState(run_row.state)
                            if not is_terminal(state_now) and can_transition(
                                state_now,
                                RunState.FAILED,
                            ):
                                await transition_run_state(
                                    fail_session,
                                    run_id=run_row.id,
                                    to_state=RunState.FAILED,
                                    reason="agent_dead_lettered",
                                    error_message=error_text[:2000],
                                )
                                await commit_and_publish_run_events(fail_session, redis_client)
                except Exception as db_exc:  # noqa: BLE001 - DLQ must still complete
                    logger.warning(
                        "worker.dead_letter_state_update_failed",
                        worker=spec.worker_name,
                        consumer=consumer,
                        run_id=run_id_log,
                        error=f"{type(db_exc).__name__}: {db_exc}",
                    )
            dlq_id = await send_to_dlq(
                redis_client,
                stream=raw_message.stream,
                group=spec.group,
                message=raw_message,
                error=error_text,
                deliveries=deliveries,
            )
            logger.error(
                "worker.message_dead_lettered",
                worker=spec.worker_name,
                consumer=consumer,
                stream_message_id=raw_message.message_id,
                dlq_message_id=dlq_id,
                outbox_id=outbox_id_log,
                topic=topic_log,
                run_id=run_id_log,
                attempts=deliveries,
                error=error_text,
            )
            await emit_alert(
                alert_dispatcher,
                alert_type="worker.job_dead_lettered",
                severity="critical",
                service=f"repomedic-{spec.worker_name}-worker",
                summary=f"Agent job dead-lettered after {deliveries} deliveries",
                run_id=run_id_log,
                details={
                    "worker": spec.worker_name,
                    "consumer": consumer,
                    "stream": raw_message.stream,
                    "stream_message_id": raw_message.message_id,
                    "dlq_message_id": dlq_id,
                    "outbox_id": outbox_id_log,
                    "attempts": deliveries,
                    "error_type": type(exc).__name__,
                },
            )
        else:
            logger.warning(
                "worker.message_failed",
                worker=spec.worker_name,
                consumer=consumer,
                stream_message_id=raw_message.message_id,
                outbox_id=outbox_id_log,
                topic=topic_log,
                run_id=run_id_log,
                attempts=deliveries,
                error=error_text,
            )
        return False
