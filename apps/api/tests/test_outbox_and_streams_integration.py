"""Live PostgreSQL 16 + Redis 7 integration tests for Outbox & Redis Streams."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta

import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repomedic.core.config import get_settings
from repomedic.core.redis import create_redis_client
from repomedic.core.streams import (
    ack_message,
    dlq_stream_name,
    ensure_consumer_group,
    publish_stream_message,
    read_group_messages,
    reclaim_stale_messages,
)
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs import (
    OutboxEvent,
    OutboxRelay,
    Run,
    RunEvent,
    RunState,
    WorkerStreamSpec,
    enqueue_outbox_event,
    process_raw_message,
    transition_run_state,
)

pytestmark = pytest.mark.integration

SAMPLE_SHA = "e" * 40


@pytest.fixture
async def db_engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(get_settings().app.database_url, pool_pre_ping=True, future=True)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def redis_client() -> AsyncIterator[Redis]:
    client = create_redis_client(get_settings().app.redis_url)
    try:
        yield client
    finally:
        await client.aclose()


async def _seed_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[uuid.UUID, uuid.UUID]:
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        repo = Repository(owner="repomedic-ob", name=f"repo-{suffix}")
        session.add(repo)
        await session.flush()

        issue = Issue(
            repository_id=repo.id,
            issue_number=1,
            title="Outbox test issue",
            url=f"https://github.com/repomedic-ob/repo-{suffix}/issues/1",
        )
        session.add(issue)
        await session.flush()

        run = Run(
            repository_id=repo.id,
            issue_id=issue.id,
            commit_sha=SAMPLE_SHA,
            state=RunState.QUEUED.value,
        )
        session.add(run)
        await session.commit()
        return repo.id, run.id


async def _cleanup_db(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    repo_ids: list[uuid.UUID],
    outbox_ids: list[int],
) -> None:
    async with session_factory() as session:
        if outbox_ids:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.id.in_(outbox_ids)))
        if repo_ids:
            await session.execute(delete(Repository).where(Repository.id.in_(repo_ids)))
        await session.commit()


async def _pending_count(redis_client: Redis, stream: str, group: str) -> int:
    summary = await redis_client.xpending(stream, group)
    return int(summary["pending"])


async def test_outbox_atomicity_commit_and_rollback(db_engine: AsyncEngine) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id, run_id = await _seed_run(session_factory)
    outbox_ids: list[int] = []
    topic = f"test:repomedic.runs:{uuid.uuid4().hex}"

    try:
        # Negative: rollback discards state change, run_event, AND outbox_event.
        async with session_factory() as session:
            await transition_run_state(
                session,
                run_id=run_id,
                to_state=RunState.INDEXING,
                expected_version=1,
            )
            await enqueue_outbox_event(
                session,
                topic=topic,
                aggregate_type="run",
                aggregate_id=str(run_id),
                payload={"run_id": str(run_id)},
            )
            await session.rollback()

        async with session_factory() as verify_session:
            run = await verify_session.get(Run, run_id)
            assert run is not None
            assert run.state == RunState.QUEUED.value
            assert run.version == 1
            events = list(
                (await verify_session.scalars(select(RunEvent).where(RunEvent.run_id == run_id)))
                .all()
            )
            outbox_rows = list(
                (
                    await verify_session.scalars(
                        select(OutboxEvent).where(OutboxEvent.topic == topic)
                    )
                ).all()
            )
            assert events == []
            assert outbox_rows == []

        # Positive: single commit persists all three atomically.
        async with session_factory() as session:
            await transition_run_state(
                session,
                run_id=run_id,
                to_state=RunState.INDEXING,
                expected_version=1,
            )
            ob = await enqueue_outbox_event(
                session,
                topic=topic,
                aggregate_type="run",
                aggregate_id=str(run_id),
                payload={"run_id": str(run_id)},
            )
            outbox_ids.append(ob.id)
            await session.commit()

        async with session_factory() as verify_session:
            run = await verify_session.get(Run, run_id)
            assert run is not None
            assert run.state == RunState.INDEXING.value
            assert run.version == 2
            ob_row = await verify_session.get(OutboxEvent, outbox_ids[0])
            assert ob_row is not None
            assert ob_row.published_at is None
    finally:
        await _cleanup_db(session_factory, repo_ids=[repo_id], outbox_ids=outbox_ids)


async def test_relay_to_stream_to_worker_records_event_and_acks(
    db_engine: AsyncEngine,
    redis_client: Redis,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id, run_id = await _seed_run(session_factory)
    stream = f"test:repomedic.indexing:{uuid.uuid4().hex}"
    group = f"test-indexer-{uuid.uuid4().hex[:8]}"
    outbox_ids: list[int] = []

    try:
        async with session_factory() as session:
            ob = await enqueue_outbox_event(
                session,
                topic=stream,
                aggregate_type="run",
                aggregate_id=str(run_id),
                payload={"run_id": str(run_id), "commit_sha": SAMPLE_SHA},
            )
            outbox_ids.append(ob.id)
            await session.commit()

        relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        result = await relay.relay_once()
        assert result.published >= 1

        async with session_factory() as session:
            ob_row = await session.get(OutboxEvent, outbox_ids[0])
            assert ob_row is not None
            assert ob_row.published_at is not None
            assert ob_row.last_error is None

        await ensure_consumer_group(redis_client, stream, group)
        # Ensure idempotency on duplicate BUSYGROUP call.
        await ensure_consumer_group(redis_client, stream, group)

        messages = await read_group_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="worker-1",
            count=10,
            block_ms=100,
        )
        assert len(messages) == 1

        spec = WorkerStreamSpec(
            worker_name="indexer",
            stream=stream,
            group=group,
            event_type="worker.indexing_job_received",
        )
        ok = await process_raw_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=messages[0],
            spec=spec,
            consumer="worker-1",
        )
        assert ok is True
        assert await _pending_count(redis_client, stream, group) == 0

        async with session_factory() as session:
            events = list(
                (await session.scalars(select(RunEvent).where(RunEvent.run_id == run_id))).all()
            )
            assert len(events) == 1
            assert events[0].event_type == "worker.indexing_job_received"
            assert events[0].payload["outbox_id"] == outbox_ids[0]
            assert events[0].payload["stream_message_id"] == messages[0].message_id
    finally:
        await redis_client.delete(stream, dlq_stream_name(stream))
        await _cleanup_db(session_factory, repo_ids=[repo_id], outbox_ids=outbox_ids)


async def test_relay_failure_backoff_and_recovery(
    db_engine: AsyncEngine,
    redis_client: Redis,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id, run_id = await _seed_run(session_factory)
    stream = f"test:repomedic.retry:{uuid.uuid4().hex}"
    outbox_ids: list[int] = []

    try:
        async with session_factory() as session:
            ob = await enqueue_outbox_event(
                session,
                topic=stream,
                aggregate_type="run",
                aggregate_id=str(run_id),
                payload={"run_id": str(run_id)},
            )
            outbox_ids.append(ob.id)
            await session.commit()

        async def fail_once(_stream: str, _fields: Mapping[str, str]) -> str:
            raise RuntimeError("redis down")

        failing_relay = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            publisher=fail_once,
            base_backoff_seconds=60.0,
        )
        first = await failing_relay.relay_once()
        assert first.failed == 1
        assert first.published == 0

        async with session_factory() as session:
            ob_row = await session.get(OutboxEvent, outbox_ids[0])
            assert ob_row is not None
            assert ob_row.published_at is None
            assert ob_row.attempts == 1
            assert ob_row.last_error == "RuntimeError: redis down"
            assert ob_row.available_at > datetime.now(UTC)

        # Row should not be re-leased immediately before available_at.
        real_relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        skipped = await real_relay.relay_once()
        assert skipped.leased == 0

        # Reset available_at into the past and confirm recovery on attempt 2.
        async with session_factory() as session:
            await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == outbox_ids[0])
                .values(available_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()

        recovered = await real_relay.relay_once()
        assert recovered.published == 1
        assert recovered.failed == 0

        async with session_factory() as session:
            ob_row = await session.get(OutboxEvent, outbox_ids[0])
            assert ob_row is not None
            assert ob_row.published_at is not None
            assert ob_row.attempts == 2
            assert ob_row.last_error is None
    finally:
        await redis_client.delete(stream)
        await _cleanup_db(session_factory, repo_ids=[repo_id], outbox_ids=outbox_ids)


async def test_xautoclaim_crashed_worker_recovery(redis_client: Redis) -> None:
    stream = f"test:repomedic.claim:{uuid.uuid4().hex}"
    group = f"test-claim-{uuid.uuid4().hex[:8]}"

    try:
        await ensure_consumer_group(redis_client, stream, group)
        msg_id = await publish_stream_message(
            redis_client,
            stream,
            {
                "outbox_id": "1",
                "topic": stream,
                "aggregate_type": "run",
                "aggregate_id": str(uuid.uuid4()),
                "payload": "{}",
                "created_at": datetime.now(UTC).isoformat(),
            },
        )

        # Consumer A reads and crashes without calling XACK.
        first = await read_group_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="consumer-a",
            count=1,
            block_ms=100,
        )
        assert [m.message_id for m in first] == [msg_id]
        assert await _pending_count(redis_client, stream, group) == 1

        await asyncio.sleep(0.08)

        reclaimed = await reclaim_stale_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="consumer-b",
            min_idle_time_ms=50,
            count=10,
        )
        assert [m.message_id for m in reclaimed] == [msg_id]

        await ack_message(redis_client, stream=stream, group=group, message_id=msg_id)
        assert await _pending_count(redis_client, stream, group) == 0
    finally:
        await redis_client.delete(stream)


async def test_poison_message_dead_lettered_after_max_deliveries(
    db_engine: AsyncEngine,
    redis_client: Redis,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    stream = f"test:repomedic.dlq:{uuid.uuid4().hex}"
    dlq_stream = dlq_stream_name(stream)
    group = f"test-dlq-{uuid.uuid4().hex[:8]}"
    spec = WorkerStreamSpec(
        worker_name="agent",
        stream=stream,
        group=group,
        event_type="worker.agent_job_received",
        max_deliveries=2,
        claim_idle_ms=10,
    )

    try:
        await ensure_consumer_group(redis_client, stream, group)
        poison_id = await publish_stream_message(
            redis_client,
            stream,
            {"payload": "{corrupt-json"},
        )

        # Delivery 1: fails, remains pending (not DLQ'd yet).
        attempt_1 = await read_group_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="consumer-1",
            count=1,
            block_ms=100,
        )
        assert len(attempt_1) == 1
        ok_1 = await process_raw_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=attempt_1[0],
            spec=spec,
            consumer="consumer-1",
        )
        assert ok_1 is False
        assert await _pending_count(redis_client, stream, group) == 1
        assert await redis_client.xlen(dlq_stream) == 0

        await asyncio.sleep(0.05)

        # Delivery 2 via XAUTOCLAIM: hits max_deliveries=2 -> copied to DLQ and XACK'd.
        attempt_2 = await reclaim_stale_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="consumer-2",
            min_idle_time_ms=10,
            count=1,
        )
        assert [m.message_id for m in attempt_2] == [poison_id]
        ok_2 = await process_raw_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=attempt_2[0],
            spec=spec,
            consumer="consumer-2",
        )
        assert ok_2 is False
        assert await _pending_count(redis_client, stream, group) == 0

        dlq_entries = await redis_client.xrange(dlq_stream)
        assert dlq_entries is not None
        assert len(dlq_entries) == 1
        _dlq_id, dlq_fields = dlq_entries[0]
        assert dlq_fields is not None
        assert dlq_fields["original_message_id"] == poison_id
        assert dlq_fields["original_stream"] == stream
        assert dlq_fields["deliveries"] == "2"
        assert "StreamMessageDecodeError" in dlq_fields["error"]
    finally:
        await redis_client.delete(stream, dlq_stream)
