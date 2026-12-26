"""Offline unit tests for outbox backoff, StreamMessage encoding, and relay failure path."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.streams import (
    TOPIC_INDEXING,
    TOPIC_RUNS,
    StreamMessage,
    StreamMessageDecodeError,
    dlq_stream_name,
)
from repomedic.modules.runs.models import OutboxEvent
from repomedic.modules.runs.outbox import OutboxRelay, backoff_seconds


def test_topic_constants_and_dlq_stream_name() -> None:
    assert TOPIC_INDEXING == "repomedic.indexing"
    assert TOPIC_RUNS == "repomedic.runs"
    assert dlq_stream_name(TOPIC_INDEXING) == "repomedic.indexing:dlq"
    assert dlq_stream_name(TOPIC_RUNS) == "repomedic.runs:dlq"


def test_backoff_seconds_exponential_and_bounded() -> None:
    assert backoff_seconds(0, base_seconds=1.0, max_seconds=10.0) == 1.0
    assert backoff_seconds(1, base_seconds=1.0, max_seconds=10.0) == 1.0
    assert backoff_seconds(2, base_seconds=1.0, max_seconds=10.0) == 2.0
    assert backoff_seconds(3, base_seconds=1.0, max_seconds=10.0) == 4.0
    assert backoff_seconds(4, base_seconds=1.0, max_seconds=10.0) == 8.0
    assert backoff_seconds(5, base_seconds=1.0, max_seconds=10.0) == 10.0
    assert backoff_seconds(1000, base_seconds=1.0, max_seconds=300.0) == 300.0

    with pytest.raises(ValueError):
        backoff_seconds(1, base_seconds=0.0)
    with pytest.raises(ValueError):
        backoff_seconds(1, max_seconds=-1.0)


def test_stream_message_round_trip() -> None:
    created = "2026-12-26T00:00:00+00:00"
    original = StreamMessage(
        message_id="1700000000000-0",
        stream=TOPIC_RUNS,
        outbox_id=42,
        topic=TOPIC_RUNS,
        aggregate_type="run",
        aggregate_id="00000000-0000-0000-0000-000000000001",
        payload={"run_id": "00000000-0000-0000-0000-000000000001", "attempt": 1},
        created_at=created,
    )
    fields = original.to_stream_fields()
    decoded = StreamMessage.from_stream_fields(
        message_id=original.message_id,
        stream=original.stream,
        fields=fields,
    )
    assert decoded == original


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"topic": TOPIC_RUNS},
        {
            "outbox_id": "not-an-int",
            "topic": TOPIC_RUNS,
            "aggregate_type": "run",
            "aggregate_id": "1",
            "payload": "{}",
            "created_at": "2026-12-26T00:00:00+00:00",
        },
        {
            "outbox_id": "1",
            "topic": TOPIC_RUNS,
            "aggregate_type": "run",
            "aggregate_id": "1",
            "payload": "{not-json",
            "created_at": "2026-12-26T00:00:00+00:00",
        },
        {
            "outbox_id": "1",
            "topic": TOPIC_RUNS,
            "aggregate_type": "run",
            "aggregate_id": "1",
            "payload": "[1, 2, 3]",
            "created_at": "2026-12-26T00:00:00+00:00",
        },
        {
            "outbox_id": "0",
            "topic": TOPIC_RUNS,
            "aggregate_type": "run",
            "aggregate_id": "1",
            "payload": "{}",
            "created_at": "2026-12-26T00:00:00+00:00",
        },
    ],
)
def test_stream_message_rejects_malformed_fields(bad_fields: dict[str, object]) -> None:
    with pytest.raises(StreamMessageDecodeError):
        StreamMessage.from_stream_fields(
            message_id="1-0",
            stream=TOPIC_RUNS,
            fields=bad_fields,
        )


class _FakeScalarResult:
    def __init__(self, rows: list[OutboxEvent]) -> None:
        self._rows = rows

    def all(self) -> list[OutboxEvent]:
        return self._rows


class _FakeSession:
    def __init__(self, store: dict[int, OutboxEvent]) -> None:
        self._store = store
        self.committed = False

    async def scalars(self, _stmt: object) -> _FakeScalarResult:
        return _FakeScalarResult(list(self._store.values()))

    async def execute(self, stmt: object) -> None:
        # Inspect compiled SQLAlchemy UPDATE values without touching a DB.
        params = getattr(stmt, "_values", None)
        if params is None:
            return
        values = {k.name: v.value for k, v in params.items()}
        if "last_error" in values and "available_at" in values:
            for row in self._store.values():
                row.last_error = str(values["last_error"])
                row.available_at = values["available_at"]

    async def commit(self) -> None:
        self.committed = True


async def test_relay_once_failure_records_error_and_pushes_available_at() -> None:
    now_utc = datetime.now(UTC)
    row = OutboxEvent(
        id=7,
        topic=TOPIC_RUNS,
        aggregate_type="run",
        aggregate_id="abc",
        payload={"run_id": "abc"},
        attempts=0,
        available_at=now_utc - timedelta(seconds=5),
        published_at=None,
        last_error=None,
        created_at=now_utc - timedelta(seconds=10),
    )
    store = {7: row}

    @asynccontextmanager
    async def fake_session_factory() -> AsyncIterator[_FakeSession]:
        yield _FakeSession(store)

    async def failing_publisher(_stream: str, _fields: Mapping[str, str]) -> str:
        raise RuntimeError("redis unavailable")

    relay = OutboxRelay(
        session_factory=cast(async_sessionmaker[AsyncSession], fake_session_factory),
        redis_client=cast(Redis, object()),
        publisher=failing_publisher,
        base_backoff_seconds=5.0,
        max_backoff_seconds=60.0,
    )

    before = datetime.now(UTC)
    result = await relay.relay_once()

    assert result.leased == 1
    assert result.published == 0
    assert result.failed == 1
    assert row.attempts == 1
    assert row.published_at is None
    assert row.last_error == "RuntimeError: redis unavailable"
    assert row.available_at >= before + timedelta(seconds=4)
