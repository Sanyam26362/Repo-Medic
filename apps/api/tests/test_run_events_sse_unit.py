"""Offline unit tests for run event Redis Pub/Sub publishing and native FastAPI SSE."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from fastapi.sse import ServerSentEvent
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.config import AppSettings, Settings
from repomedic.main import create_app
from repomedic.modules.runs.pubsub import (
    parse_last_event_id,
    publish_run_events,
    run_events_channel,
    stream_run_events,
)
from repomedic.modules.runs.schemas import RunEventResponse


def _make_event(
    run_id: uuid.UUID,
    seq: int,
    event_type: str = "run.state_changed",
    payload: dict[str, object] | None = None,
) -> RunEventResponse:
    return RunEventResponse(
        id=100 + seq,
        run_id=run_id,
        seq=seq,
        event_type=event_type,
        payload=payload if payload is not None else {"seq": seq},
        created_at=datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=seq),
    )


class _FakeRedisPublisher:
    def __init__(self, *, fail_on_seqs: set[int] | None = None) -> None:
        self.published: list[tuple[str, str]] = []
        self._fail_on_seqs = fail_on_seqs or set()

    async def publish(self, channel: str, message: str) -> int:
        parsed = json.loads(message)
        if parsed.get("seq") in self._fail_on_seqs:
            raise ConnectionError("transient redis publish error")
        self.published.append((channel, message))
        return 1


class _FakePubSub:
    def __init__(
        self,
        messages: list[dict[str, Any] | None],
        call_log: list[str] | None = None,
        *,
        sleep_on_none: float = 0.01,
    ) -> None:
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        for msg in messages:
            self._queue.put_nowait(msg)
        self._call_log = call_log if call_log is not None else []
        self._sleep_on_none = sleep_on_none
        self.subscribed_channels: list[str] = []
        self.unsubscribed_channels: list[str] = []
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self._call_log.append(f"subscribe:{channel}")
        self.subscribed_channels.append(channel)

    async def get_message(
        self,
        ignore_subscribe_messages: bool = False,
        timeout: float | None = 0.0,  # noqa: ASYNC109 - matches redis PubSub.get_message
    ) -> dict[str, Any] | None:
        _ = ignore_subscribe_messages
        if self._queue.empty():
            await asyncio.sleep(min(self._sleep_on_none, timeout or 0.01))
            return None
        item = self._queue.get_nowait()
        if item is None and self._sleep_on_none > 0:
            await asyncio.sleep(min(self._sleep_on_none, timeout or 0.01))
        return item

    async def unsubscribe(self, channel: str) -> None:
        self._call_log.append(f"unsubscribe:{channel}")
        self.unsubscribed_channels.append(channel)

    async def aclose(self) -> None:
        self._call_log.append("aclose")
        self.closed = True


class _FakePubSubRedis:
    def __init__(self, pubsub: _FakePubSub) -> None:
        self._pubsub = pubsub

    def pubsub(self) -> _FakePubSub:
        return self._pubsub


class _FakeScalarsResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    def __init__(
        self,
        events: list[RunEventResponse],
        *,
        run_exists: bool = True,
        run_state: str = "DIAGNOSING",
        call_log: list[str] | None = None,
    ) -> None:
        self._events = events
        self._run_exists = run_exists
        self._run_state = run_state
        self._call_log = call_log if call_log is not None else []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def scalars(self, stmt: Any) -> _FakeScalarsResult:
        # Extract `after_seq` bound parameter from SQLAlchemy RunEvent query.
        compiled = stmt.compile()
        params = compiled.params
        after_seq = 0
        for key, value in params.items():
            if key.startswith("seq") and isinstance(value, int):
                after_seq = value
                break
        self._call_log.append(f"db_query_after:{after_seq}")
        filtered = [ev for ev in self._events if ev.seq > after_seq]
        filtered.sort(key=lambda e: e.seq)
        return _FakeScalarsResult(filtered)

    async def scalar(self, stmt: Any) -> Any:
        text = str(stmt)
        if "runs.state" in text:
            return self._run_state if self._run_exists else None
        return uuid.uuid4() if self._run_exists else None


def _make_session_factory(
    events: list[RunEventResponse],
    *,
    run_exists: bool = True,
    run_state: str = "DIAGNOSING",
    call_log: list[str] | None = None,
) -> async_sessionmaker[AsyncSession]:
    def _factory() -> _FakeSession:
        return _FakeSession(
            events,
            run_exists=run_exists,
            run_state=run_state,
            call_log=call_log,
        )

    return cast(async_sessionmaker[AsyncSession], _factory)


def _make_test_settings() -> Settings:
    return Settings(
        app=AppSettings(
            app_env="test",
            service_name="repomedic-api",
            database_url="postgresql+asyncpg://user:pass@localhost:5432/test",
            redis_url="redis://localhost:6379/0",
            otel_enabled=False,
        )
    )


def test_run_events_channel_format() -> None:
    run_id = uuid.uuid4()
    assert run_events_channel(run_id) == f"runs:{run_id}:events"


@pytest.mark.parametrize(
    ("header", "after_seq", "expected"),
    [
        (None, 0, 0),
        (None, 7, 7),
        ("0", 0, 0),
        ("0", 5, 0),  # Header takes precedence over after_seq
        ("42", 0, 42),
        (" 42 ", 9, 42),
    ],
)
def test_parse_last_event_id_valid(header: str | None, after_seq: int, expected: int) -> None:
    assert parse_last_event_id(header, after_seq=after_seq) == expected


@pytest.mark.parametrize(
    ("header", "after_seq"),
    [
        ("", 0),
        ("   ", 0),
        ("-1", 0),
        ("+1", 0),
        ("abc", 0),
        ("1.5", 0),
        ("²", 0),
        (None, -1),
    ],
)
def test_parse_last_event_id_invalid(header: str | None, after_seq: int) -> None:
    with pytest.raises(ValueError):
        parse_last_event_id(header, after_seq=after_seq)


async def test_publish_run_events_orders_by_seq_and_serializes_json() -> None:
    run_id = uuid.uuid4()
    ev3 = _make_event(run_id, 3)
    ev1 = _make_event(run_id, 1)
    ev2 = _make_event(run_id, 2)
    fake_redis = _FakeRedisPublisher()

    count = await publish_run_events(cast(Redis, fake_redis), [ev3, ev1, ev2])

    assert count == 3
    expected_channel = f"runs:{run_id}:events"
    assert [ch for ch, _ in fake_redis.published] == [expected_channel] * 3
    assert [json.loads(msg)["seq"] for _, msg in fake_redis.published] == [1, 2, 3]
    assert fake_redis.published[0][1] == ev1.model_dump_json()


async def test_publish_run_events_handles_none_empty_and_transient_error() -> None:
    run_id = uuid.uuid4()
    assert await publish_run_events(None, [_make_event(run_id, 1)]) == 0
    fake_redis = _FakeRedisPublisher(fail_on_seqs={2})
    assert await publish_run_events(cast(Redis, fake_redis), []) == 0

    count = await publish_run_events(
        cast(Redis, fake_redis),
        [_make_event(run_id, 1), _make_event(run_id, 2), _make_event(run_id, 3)],
    )
    assert count == 2
    assert [json.loads(msg)["seq"] for _, msg in fake_redis.published] == [1, 3]


async def test_stream_subscribe_before_replay_dedupe_gap_recovery_and_malformed_skip() -> None:
    run_id = uuid.uuid4()
    channel = run_events_channel(run_id)
    call_log: list[str] = []

    db_events: list[RunEventResponse] = [
        _make_event(run_id, 1),
        _make_event(run_id, 2),
    ]
    # Live messages:
    # - duplicate seq=2 (must be skipped)
    # - malformed JSON (must be skipped without crashing)
    # - wrong payload type (must be skipped)
    # - mismatched run_id (must be skipped)
    # - gap seq=4 (triggers DB catch-up recovering seq=3,4 in exact order)
    # - out-of-order late seq=3 (must be skipped as duplicate)
    # - seq=5 (normal live delivery)
    other_run_id = uuid.uuid4()
    ev3 = _make_event(run_id, 3)
    ev4 = _make_event(run_id, 4)
    ev5 = _make_event(run_id, 5)
    ev_terminal = _make_event(
        run_id,
        6,
        event_type="run.state_changed",
        payload={"from_state": "VERIFYING", "to_state": "PR_CREATED", "version": 6},
    )
    ev_pr_created = _make_event(
        run_id,
        7,
        event_type="github.pr_created",
        payload={"pr_number": 9},
    )

    pubsub = _FakePubSub(
        [
            {"type": "message", "data": db_events[1].model_dump_json()},
            {"type": "message", "data": "{not-valid-json"},
            {"type": "message", "data": 12345},
            {"type": "message", "data": b"\xff\xfe"},
            {"type": "message", "data": _make_event(other_run_id, 99).model_dump_json()},
            {"type": "message", "data": ev4.model_dump_json()},
            {"type": "message", "data": ev3.model_dump_json()},
            {"type": "message", "data": ev5.model_dump_json()},
            {"type": "message", "data": ev_terminal.model_dump_json()},
        ],
        call_log=call_log,
    )
    fake_redis = _FakePubSubRedis(pubsub)

    emitted: list[ServerSentEvent] = []
    stream: AsyncIterator[ServerSentEvent] = stream_run_events(
        run_id=run_id,
        session_factory=_make_session_factory(db_events, call_log=call_log),
        redis_client=cast(Redis, fake_redis),
        last_event_id=1,
        close_on_terminal=True,
        keepalive_interval_seconds=10.0,
        poll_timeout_seconds=0.05,
    )
    async for item in stream:
        emitted.append(item)
        if item.id == "2":
            # Simulate seq=3,4 committed to DB before gap notification seq=4 arrives.
            db_events.extend([ev3, ev4])
        if item.id == "5":
            # Simulate co-committed PR_CREATED + github.pr_created in DB.
            db_events.extend([ev_terminal, ev_pr_created])

    assert call_log[0] == f"subscribe:{channel}"
    assert call_log[1] == "db_query_after:1"
    assert [ev.id for ev in emitted] == ["2", "3", "4", "5", "6", "7"]
    assert emitted[-1].event == "github.pr_created"
    assert pubsub.unsubscribed_channels == [channel]
    assert pubsub.closed is True


async def test_stream_emits_keepalive_and_cleans_up_on_disconnect_and_cancel() -> None:
    run_id = uuid.uuid4()
    channel = run_events_channel(run_id)
    pubsub = _FakePubSub([None, None, None], sleep_on_none=0.02)
    fake_redis = _FakePubSubRedis(pubsub)
    checks = 0

    async def _is_disconnected() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 5

    emitted: list[ServerSentEvent] = []
    async for item in stream_run_events(
        run_id=run_id,
        session_factory=_make_session_factory([]),
        redis_client=cast(Redis, fake_redis),
        last_event_id=0,
        is_disconnected=_is_disconnected,
        keepalive_interval_seconds=0.03,
        poll_timeout_seconds=0.02,
    ):
        emitted.append(item)

    assert any(item.comment == "keepalive" for item in emitted)
    assert pubsub.unsubscribed_channels == [channel]
    assert pubsub.closed is True

    # Verify cancellation cleanup as well.
    cancel_pubsub = _FakePubSub([None] * 10, sleep_on_none=0.05)
    cancel_gen = stream_run_events(
        run_id=run_id,
        session_factory=_make_session_factory([]),
        redis_client=cast(Redis, _FakePubSubRedis(cancel_pubsub)),
        keepalive_interval_seconds=0.02,
        poll_timeout_seconds=0.02,
    )
    first = await anext(cancel_gen)
    assert first.comment == "keepalive"
    assert isinstance(cancel_gen, AsyncGenerator)
    await cancel_gen.aclose()
    assert cancel_pubsub.unsubscribed_channels == [channel]
    assert cancel_pubsub.closed is True


async def test_openapi_routes_and_sse_error_responses() -> None:
    app = create_app(_make_test_settings())
    openapi = app.openapi()
    paths = openapi["paths"]
    assert "/api/runs/{run_id}/events" in paths
    assert "application/json" in paths["/api/runs/{run_id}/events"]["get"]["responses"]["200"][
        "content"
    ]
    assert "/api/runs/{run_id}/events/stream" in paths
    assert "text/event-stream" in paths["/api/runs/{run_id}/events/stream"]["get"]["responses"][
        "200"
    ]["content"]

    app.state.session_factory = _make_session_factory([], run_exists=False)
    app.state.redis_client = _FakePubSubRedis(_FakePubSub([]))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        run_id = uuid.uuid4()
        bad_header_resp = await client.get(
            f"/api/runs/{run_id}/events/stream",
            headers={"Last-Event-ID": "not-a-number"},
        )
        assert bad_header_resp.status_code == 400

        neg_header_resp = await client.get(
            f"/api/runs/{run_id}/events/stream",
            headers={"Last-Event-ID": "-5"},
        )
        assert neg_header_resp.status_code == 400

        not_found_resp = await client.get(
            f"/api/runs/{run_id}/events/stream",
            headers={"Last-Event-ID": "0"},
        )
        assert not_found_resp.status_code == 404
