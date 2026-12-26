"""Post-commit Redis Pub/Sub publisher and native FastAPI SSE stream for run events."""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

from fastapi.sse import ServerSentEvent
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.logging import get_logger
from repomedic.modules.runs.models import Run, RunEvent, RunState
from repomedic.modules.runs.schemas import RunEventResponse
from repomedic.modules.runs.state_machine import TERMINAL_STATES

logger = get_logger(__name__)

DEFAULT_KEEPALIVE_INTERVAL_SECONDS = 15.0
DEFAULT_POLL_TIMEOUT_SECONDS = 0.5
DEFAULT_REPLAY_BATCH_SIZE = 200

_TERMINAL_STATE_VALUES: frozenset[str] = frozenset(state.value for state in TERMINAL_STATES)


def run_events_channel(run_id: uuid.UUID) -> str:
    """Return the Redis Pub/Sub channel name for a run's live event stream."""
    return f"runs:{run_id}:events"


def parse_last_event_id(last_event_id: str | None, after_seq: int = 0) -> int:
    """Parse SSE `Last-Event-ID` header (takes precedence over `after_seq`).

    Raises `ValueError` for blank, malformed, or negative values.
    """
    if after_seq < 0:
        raise ValueError("after_seq must be a non-negative integer")
    if last_event_id is None:
        return after_seq
    raw = last_event_id.strip()
    if not raw or not raw.isascii() or not raw.isdigit():
        raise ValueError(f"Invalid Last-Event-ID header value: {last_event_id!r}")
    return int(raw)


async def publish_run_events(
    redis_client: Redis | None,
    events: Sequence[RunEvent | RunEventResponse],
) -> int:
    """Best-effort post-commit Redis PUBLISH of run events in ascending `seq` order.

    Logs a structured warning on transient Redis failures and never raises so an
    already-committed PostgreSQL transaction cannot fail because of Pub/Sub.
    """
    if redis_client is None or not events:
        return 0

    validated = [
        ev if isinstance(ev, RunEventResponse) else RunEventResponse.model_validate(ev)
        for ev in events
    ]
    validated.sort(key=lambda item: (str(item.run_id), item.seq))

    published = 0
    for item in validated:
        channel = run_events_channel(item.run_id)
        try:
            await redis_client.publish(channel, item.model_dump_json())
            published += 1
        except Exception as exc:  # noqa: BLE001 - best-effort post-commit notification
            logger.warning(
                "run_events.pubsub_publish_failed",
                run_id=str(item.run_id),
                seq=item.seq,
                event_type=item.event_type,
                channel=channel,
                error=f"{type(exc).__name__}: {exc}",
            )
    return published


def _to_server_sent_event(event: RunEventResponse) -> ServerSentEvent:
    return ServerSentEvent(
        id=str(event.seq),
        event=event.event_type,
        data=event.model_dump(mode="json"),
    )


def _is_terminal_state_event(event: RunEventResponse) -> bool:
    if event.event_type != "run.state_changed":
        return False
    to_state = event.payload.get("to_state")
    return isinstance(to_state, str) and to_state in _TERMINAL_STATE_VALUES


async def _fetch_events_after(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: uuid.UUID,
    after_seq: int,
    limit: int,
    check_terminal: bool,
) -> tuple[list[RunEventResponse], bool]:
    """Read one ordered replay batch from PostgreSQL in a short-lived session."""
    async with session_factory() as session:
        stmt = (
            select(RunEvent)
            .where(RunEvent.run_id == run_id, RunEvent.seq > after_seq)
            .order_by(RunEvent.seq.asc())
            .limit(limit)
        )
        rows = (await session.scalars(stmt)).all()
        is_terminal_now = False
        if check_terminal:
            state_value = await session.scalar(select(Run.state).where(Run.id == run_id))
            if isinstance(state_value, str):
                try:
                    is_terminal_now = RunState(state_value) in TERMINAL_STATES
                except ValueError:
                    is_terminal_now = False
    return [RunEventResponse.model_validate(row) for row in rows], is_terminal_now


async def _replay_all_after(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: uuid.UUID,
    after_seq: int,
    batch_size: int,
    check_terminal: bool,
) -> tuple[list[RunEventResponse], bool]:
    """Fetch all rows strictly after `after_seq` across short-lived DB sessions."""
    collected: list[RunEventResponse] = []
    cursor = after_seq
    is_terminal_now = False
    while True:
        batch, is_terminal_now = await _fetch_events_after(
            session_factory,
            run_id=run_id,
            after_seq=cursor,
            limit=batch_size,
            check_terminal=check_terminal,
        )
        if not batch:
            break
        collected.extend(batch)
        cursor = batch[-1].seq
        if len(batch) < batch_size:
            break
    return collected, is_terminal_now


async def stream_run_events(
    *,
    run_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    last_event_id: int = 0,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    close_on_terminal: bool = False,
    keepalive_interval_seconds: float = DEFAULT_KEEPALIVE_INTERVAL_SECONDS,
    poll_timeout_seconds: float = DEFAULT_POLL_TIMEOUT_SECONDS,
    replay_batch_size: int = DEFAULT_REPLAY_BATCH_SIZE,
) -> AsyncIterator[ServerSentEvent]:
    """Stream run events using subscribe-before-replay, `seq` dedupe, and gap recovery.

    Subscribes to Redis Pub/Sub channel `runs:{run_id}:events` BEFORE reading
    PostgreSQL so zero events committed during replay are lost. Never holds a
    database session open across yields or Pub/Sub waits.
    """
    channel = run_events_channel(run_id)
    last_sent_seq = last_event_id
    pubsub = redis_client.pubsub()
    subscribed = False
    try:
        # Subscribe FIRST so events committed during the initial DB replay are buffered.
        await pubsub.subscribe(channel)
        subscribed = True

        # Replay all missed rows from PostgreSQL in short session(s).
        initial_events, is_terminal_now = await _replay_all_after(
            session_factory,
            run_id=run_id,
            after_seq=last_sent_seq,
            batch_size=replay_batch_size,
            check_terminal=close_on_terminal,
        )
        for ev in initial_events:
            if ev.seq <= last_sent_seq:
                continue
            yield _to_server_sent_event(ev)
            last_sent_seq = ev.seq

        if close_on_terminal and is_terminal_now:
            return

        last_activity = time.monotonic()
        while True:
            if is_disconnected is not None and await is_disconnected():
                return

            if keepalive_interval_seconds > 0:
                elapsed = time.monotonic() - last_activity
                remaining_keepalive = max(0.0, keepalive_interval_seconds - elapsed)
                effective_timeout = min(poll_timeout_seconds, remaining_keepalive)
            else:
                effective_timeout = poll_timeout_seconds

            message = await pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=effective_timeout,
            )
            if message is None:
                if is_disconnected is not None and await is_disconnected():
                    return
                if (
                    keepalive_interval_seconds > 0
                    and (time.monotonic() - last_activity) >= keepalive_interval_seconds
                ):
                    yield ServerSentEvent(comment="keepalive")
                    last_activity = time.monotonic()
                continue

            if message.get("type") != "message":
                continue

            raw_data = message.get("data")
            try:
                if isinstance(raw_data, bytes):
                    json_text = raw_data.decode("utf-8")
                elif isinstance(raw_data, str):
                    json_text = raw_data
                else:
                    raise TypeError(f"Unsupported Pub/Sub payload type: {type(raw_data).__name__}")
                event = RunEventResponse.model_validate_json(json_text)
            except (ValidationError, ValueError, TypeError, UnicodeDecodeError) as exc:
                logger.warning(
                    "run_events.pubsub_malformed_message",
                    run_id=str(run_id),
                    channel=channel,
                    error=f"{type(exc).__name__}: {exc}",
                )
                continue

            if event.run_id != run_id:
                logger.warning(
                    "run_events.pubsub_run_id_mismatch",
                    expected_run_id=str(run_id),
                    received_run_id=str(event.run_id),
                    channel=channel,
                )
                continue

            if event.seq <= last_sent_seq:
                continue

            saw_terminal = False
            if event.seq > last_sent_seq + 1:
                # Gap or out-of-order notification: catch up from PostgreSQL in exact seq order.
                recovered, is_terminal_now = await _replay_all_after(
                    session_factory,
                    run_id=run_id,
                    after_seq=last_sent_seq,
                    batch_size=replay_batch_size,
                    check_terminal=close_on_terminal,
                )
                for rec in recovered:
                    if rec.seq <= last_sent_seq:
                        continue
                    yield _to_server_sent_event(rec)
                    last_sent_seq = rec.seq
                    last_activity = time.monotonic()
                    if _is_terminal_state_event(rec):
                        saw_terminal = True
                if close_on_terminal and is_terminal_now:
                    saw_terminal = True

            if event.seq > last_sent_seq:
                yield _to_server_sent_event(event)
                last_sent_seq = event.seq
                last_activity = time.monotonic()
                if _is_terminal_state_event(event):
                    saw_terminal = True

            if close_on_terminal and saw_terminal:
                # Drain any co-committed trailing events (e.g., github.pr_created after PR_CREATED).
                trailing, _ = await _replay_all_after(
                    session_factory,
                    run_id=run_id,
                    after_seq=last_sent_seq,
                    batch_size=replay_batch_size,
                    check_terminal=False,
                )
                for rec in trailing:
                    if rec.seq <= last_sent_seq:
                        continue
                    yield _to_server_sent_event(rec)
                    last_sent_seq = rec.seq
                return
    finally:
        if subscribed:
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe(channel)
        with contextlib.suppress(Exception):
            await pubsub.aclose()
