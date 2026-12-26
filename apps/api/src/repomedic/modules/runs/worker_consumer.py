"""Shared Redis Streams worker consumer logic for indexer and agent workers."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.alerts import AlertDispatcher, emit_alert
from repomedic.core.logging import get_logger
from repomedic.core.streams import (
    RawStreamMessage,
    StreamMessage,
    ack_message,
    ensure_consumer_group,
    get_delivery_count,
    read_group_messages,
    reclaim_stale_messages,
    send_to_dlq,
)
from repomedic.modules.runs.service import append_run_event, commit_and_publish_run_events

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class WorkerStreamSpec:
    """Stream subscription and audit-event metadata for a worker process."""

    worker_name: str
    stream: str
    group: str
    event_type: str
    max_deliveries: int = 3
    claim_idle_ms: int = 30_000


def _extract_run_uuid(message: StreamMessage) -> uuid.UUID:
    raw_run_id = message.payload.get("run_id")
    if raw_run_id is None and message.aggregate_type == "run":
        raw_run_id = message.aggregate_id
    if not isinstance(raw_run_id, str):
        raise ValueError("Stream message is missing a string 'run_id'")
    return uuid.UUID(raw_run_id)


async def process_raw_message(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    raw_message: RawStreamMessage,
    spec: WorkerStreamSpec,
    consumer: str,
    alert_dispatcher: AlertDispatcher | None = None,
) -> bool:
    """Record a durable `run_events` entry, commit, and only then `XACK`.

    On failure (including malformed poison entries), leaves the entry pending for
    retry until `delivery_count >= spec.max_deliveries`, at which point it is
    copied to `<stream>:dlq` and acknowledged.
    """
    run_id_log: str | None = None
    outbox_id_log: int | None = None
    topic_log: str | None = None

    try:
        message = raw_message.parse()
        outbox_id_log = message.outbox_id
        topic_log = message.topic
        run_id = _extract_run_uuid(message)
        run_id_log = str(run_id)

        async with session_factory() as session:
            await append_run_event(
                session,
                run_id=run_id,
                event_type=spec.event_type,
                payload={
                    "outbox_id": message.outbox_id,
                    "stream_message_id": message.message_id,
                    "stream": raw_message.stream,
                    "topic": message.topic,
                    "worker": spec.worker_name,
                    "consumer": consumer,
                },
                lock_run=True,
            )
            await commit_and_publish_run_events(session, redis_client)

        await ack_message(
            redis_client,
            stream=raw_message.stream,
            group=spec.group,
            message_id=raw_message.message_id,
        )
        logger.info(
            "worker.message_processed",
            worker=spec.worker_name,
            consumer=consumer,
            stream_message_id=raw_message.message_id,
            outbox_id=outbox_id_log,
            topic=topic_log,
            run_id=run_id_log,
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
                summary=f"Worker job dead-lettered after {deliveries} deliveries",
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


async def consume_once(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    spec: WorkerStreamSpec,
    consumer: str,
    count: int = 10,
    block_ms: int = 500,
    reclaim_stale: bool = True,
) -> int:
    """Reclaim stale entries (if enabled), read new entries, and process one batch."""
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
        if await process_raw_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=raw_message,
            spec=spec,
            consumer=consumer,
        ):
            processed += 1
    return processed


async def run_worker_loop(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    spec: WorkerStreamSpec,
    consumer: str,
    stop_event: asyncio.Event,
    count: int = 10,
    block_ms: int = 500,
) -> None:
    """Continuously consume from a Redis Stream until `stop_event` is set."""
    await ensure_consumer_group(redis_client, spec.stream, spec.group)
    while not stop_event.is_set():
        await consume_once(
            session_factory=session_factory,
            redis_client=redis_client,
            spec=spec,
            consumer=consumer,
            count=count,
            block_ms=block_ms,
        )
