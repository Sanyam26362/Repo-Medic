"""Redis Streams handler executing `AgentOrchestrator` for `repomedic.runs` jobs."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
from repomedic.modules.runs.models import Patch, Run, RunState
from repomedic.modules.runs.service import transition_run_state
from repomedic.modules.runs.state_machine import RunNotFoundError, can_transition, is_terminal
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec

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

        # Short TX: check idempotency before running orchestrator.
        skip_already_done = False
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
            )
        )
        result = await orchestrator.run(run_id)

        # XACK strictly after orchestrator commits final state.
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
            final_state=result.final_state.value,
            ready_for_pr=result.ready_for_pr,
            steps_used=result.steps_used,
            tokens_used=result.tokens_used,
            cost_usd=str(result.cost_usd),
            termination_reason=result.termination_reason,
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
                                await fail_session.commit()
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
