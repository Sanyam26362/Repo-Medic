"""Transactional Outbox writer and two-phase lease relay to Redis Streams."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.logging import get_logger
from repomedic.core.streams import (
    StreamPublisher,
    publish_stream_message,
    serialize_outbox_fields,
)
from repomedic.modules.runs.models import OutboxEvent

logger = get_logger(__name__)


def backoff_seconds(
    attempts: int,
    *,
    base_seconds: float = 1.0,
    max_seconds: float = 300.0,
) -> float:
    """Compute bounded exponential backoff delay in seconds for retry attempt count."""
    if base_seconds <= 0 or max_seconds <= 0:
        raise ValueError("base_seconds and max_seconds must be positive")
    exponent = max(attempts - 1, 0)
    # Clamp exponent to avoid float overflow on very large retry counts.
    if exponent >= 60:
        return max_seconds
    return min(max_seconds, float(base_seconds * (2**exponent)))


async def enqueue_outbox_event(
    session: AsyncSession,
    *,
    topic: str,
    aggregate_type: str,
    aggregate_id: str,
    payload: dict[str, object],
    available_at: datetime | None = None,
) -> OutboxEvent:
    """Insert an unpublished `OutboxEvent` inside the caller's transaction (`flush()` only)."""
    event = OutboxEvent(
        topic=topic,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=dict(payload),
        available_at=available_at if available_at is not None else datetime.now(UTC),
    )
    session.add(event)
    await session.flush()
    return event


@dataclass(frozen=True, slots=True)
class RelayBatchResult:
    """Summary metrics returned by a single `OutboxRelay.relay_once()` cycle."""

    leased: int
    published: int
    failed: int
    stream_message_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _LeasedOutboxRow:
    id: int
    topic: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, object]
    attempts: int
    created_at: datetime


def _extract_run_id(row: _LeasedOutboxRow) -> str | None:
    raw = row.payload.get("run_id")
    if raw is not None:
        return str(raw)
    if row.aggregate_type == "run":
        return row.aggregate_id
    return None


class OutboxRelay:
    """Two-phase transactional outbox relay that never holds a DB tx open over Redis I/O."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        redis_client: Redis,
        publisher: StreamPublisher | None = None,
        batch_size: int = 50,
        lease_seconds: int = 30,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 300.0,
        poll_interval_seconds: float = 0.5,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis_client
        self._publisher: StreamPublisher = (
            publisher if publisher is not None else self._default_publish
        )
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds
        self._base_backoff_seconds = base_backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        self._poll_interval_seconds = poll_interval_seconds

    async def _default_publish(
        self,
        stream: str,
        fields: Mapping[str, str],
    ) -> str:
        return await publish_stream_message(self._redis, stream, fields)

    async def _lease_batch(self) -> list[_LeasedOutboxRow]:
        """Phase 1: atomically lease unpublished rows using FOR UPDATE SKIP LOCKED."""
        now_utc = datetime.now(UTC)
        lease_until = now_utc + timedelta(seconds=self._lease_seconds)

        async with self._session_factory() as session:
            stmt = (
                select(OutboxEvent)
                .where(
                    OutboxEvent.published_at.is_(None),
                    OutboxEvent.available_at <= now_utc,
                )
                .order_by(OutboxEvent.available_at, OutboxEvent.id)
                .limit(self._batch_size)
                .with_for_update(skip_locked=True)
            )
            rows = list((await session.scalars(stmt)).all())
            if not rows:
                return []

            leased: list[_LeasedOutboxRow] = []
            for row in rows:
                row.attempts += 1
                row.available_at = lease_until
                leased.append(
                    _LeasedOutboxRow(
                        id=row.id,
                        topic=row.topic,
                        aggregate_type=row.aggregate_type,
                        aggregate_id=row.aggregate_id,
                        payload=dict(row.payload),
                        attempts=row.attempts,
                        created_at=row.created_at,
                    )
                )

            await session.commit()
            return leased

    async def _finalize_batch(
        self,
        *,
        succeeded_ids: list[int],
        failed_rows: list[tuple[int, int, str]],
    ) -> None:
        """Phase 3: persist publish outcomes and retry backoffs in a short DB transaction."""
        now_utc = datetime.now(UTC)
        async with self._session_factory() as session:
            if succeeded_ids:
                await session.execute(
                    update(OutboxEvent)
                    .where(OutboxEvent.id.in_(succeeded_ids))
                    .values(published_at=now_utc, last_error=None)
                )

            for outbox_id, attempts, error_text in failed_rows:
                delay = backoff_seconds(
                    attempts,
                    base_seconds=self._base_backoff_seconds,
                    max_seconds=self._max_backoff_seconds,
                )
                await session.execute(
                    update(OutboxEvent)
                    .where(OutboxEvent.id == outbox_id)
                    .values(
                        last_error=error_text[:2000],
                        available_at=now_utc + timedelta(seconds=delay),
                    )
                )

            await session.commit()

    async def relay_once(self) -> RelayBatchResult:
        """Lease, publish outside any DB transaction, and finalize one batch."""
        leased_rows = await self._lease_batch()
        if not leased_rows:
            return RelayBatchResult(leased=0, published=0, failed=0)

        succeeded_ids: list[int] = []
        stream_message_ids: list[str] = []
        failed_rows: list[tuple[int, int, str]] = []

        # Phase 2: publish strictly outside any database transaction.
        for row in leased_rows:
            fields = serialize_outbox_fields(
                outbox_id=row.id,
                topic=row.topic,
                aggregate_type=row.aggregate_type,
                aggregate_id=row.aggregate_id,
                payload=row.payload,
                created_at=row.created_at,
            )
            run_id = _extract_run_id(row)
            try:
                stream_message_id = await self._publisher(row.topic, fields)
            except Exception as exc:
                error_text = f"{type(exc).__name__}: {exc}"
                failed_rows.append((row.id, row.attempts, error_text))
                logger.warning(
                    "outbox.publish_failed",
                    outbox_id=row.id,
                    topic=row.topic,
                    run_id=run_id,
                    attempts=row.attempts,
                    error=error_text,
                )
            else:
                succeeded_ids.append(row.id)
                stream_message_ids.append(stream_message_id)
                logger.info(
                    "outbox.published",
                    outbox_id=row.id,
                    topic=row.topic,
                    stream_message_id=stream_message_id,
                    run_id=run_id,
                    attempts=row.attempts,
                )

        await self._finalize_batch(succeeded_ids=succeeded_ids, failed_rows=failed_rows)
        return RelayBatchResult(
            leased=len(leased_rows),
            published=len(succeeded_ids),
            failed=len(failed_rows),
            stream_message_ids=tuple(stream_message_ids),
        )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Continuously relay unpublished outbox rows until `stop_event` is set."""
        while not stop_event.is_set():
            result = await self.relay_once()
            if result.leased < self._batch_size:
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self._poll_interval_seconds,
                    )
                except TimeoutError:
                    continue
