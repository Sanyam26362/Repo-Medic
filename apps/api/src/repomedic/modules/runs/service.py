"""Transactional PostgreSQL service for run state transitions and event appends.

Callers own the transaction boundary: functions in this module call `session.flush()`
and never `session.commit()` so state changes, events, and future outbox writes can
be committed atomically together.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis
from sqlalchemy import event as sa_event
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from repomedic.core.logging import get_logger
from repomedic.modules.runs.models import Run, RunEvent, RunState
from repomedic.modules.runs.pubsub import publish_run_events
from repomedic.modules.runs.schemas import RunEventResponse
from repomedic.modules.runs.state_machine import (
    OptimisticLockError,
    RunNotFoundError,
    is_terminal,
    validate_transition,
)

logger = get_logger(__name__)

_PENDING_RUN_EVENTS_KEY = "repomedic_pending_run_events"
_PENDING_RUN_EVENTS_HOOK_KEY = "repomedic_pending_run_events_hook"


def _on_after_rollback(sync_session: Session) -> None:
    """Discard any flushed-but-uncommitted run events when a transaction rolls back."""
    sync_session.info.pop(_PENDING_RUN_EVENTS_KEY, None)


def _track_pending_run_event(session: AsyncSession, event: RunEvent) -> None:
    """Track a flushed RunEvent on `session.info` for post-commit Pub/Sub publishing."""
    sync_session: Session | None = getattr(session, "sync_session", None)
    if sync_session is None:
        return
    if not sync_session.info.get(_PENDING_RUN_EVENTS_HOOK_KEY):
        sa_event.listen(sync_session, "after_rollback", _on_after_rollback)
        sync_session.info[_PENDING_RUN_EVENTS_HOOK_KEY] = True
    pending: list[RunEvent] = sync_session.info.setdefault(_PENDING_RUN_EVENTS_KEY, [])
    pending.append(event)


def pop_pending_run_events(session: AsyncSession) -> list[RunEvent]:
    """Pop and return pending flushed `RunEvent` rows tracked on `session`."""
    sync_session: Session | None = getattr(session, "sync_session", None)
    if sync_session is None:
        return []
    raw = sync_session.info.pop(_PENDING_RUN_EVENTS_KEY, None)
    if not raw:
        return []
    return list(raw)


def clear_pending_run_events(session: AsyncSession) -> None:
    """Discard any pending flushed `RunEvent` rows tracked on `session`."""
    sync_session: Session | None = getattr(session, "sync_session", None)
    if sync_session is None:
        return
    sync_session.info.pop(_PENDING_RUN_EVENTS_KEY, None)


async def commit_and_publish_run_events(
    session: AsyncSession,
    redis_client: Redis | None = None,
) -> int:
    """Commit the current DB transaction, then best-effort publish tracked `RunEvent`s.

    Snapshots pending events into immutable `RunEventResponse` objects prior to
    commit so publishing never touches expired ORM state, and never publishes
    if `session.commit()` fails.
    """
    pending = pop_pending_run_events(session)
    snapshots = [RunEventResponse.model_validate(ev) for ev in pending]
    await session.commit()
    return await publish_run_events(redis_client, snapshots)


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """Result returned by `transition_run_state`."""

    run: Run
    event: RunEvent


async def _lock_run(session: AsyncSession, run_id: uuid.UUID) -> Run:
    """Fetch and row-lock a run using SELECT ... FOR UPDATE, refreshing any cached state."""
    stmt = (
        select(Run)
        .where(Run.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    run = await session.scalar(stmt)
    if run is None:
        raise RunNotFoundError(run_id=run_id)
    return run


async def _next_event_seq(session: AsyncSession, run_id: uuid.UUID) -> int:
    """Compute the next per-run monotonic sequence number under the caller's row lock."""
    stmt = select(func.coalesce(func.max(RunEvent.seq), 0) + 1).where(
        RunEvent.run_id == run_id
    )
    result = await session.execute(stmt)
    return int(result.scalar_one())


async def append_run_event(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    event_type: str,
    payload: dict[str, object],
    lock_run: bool = True,
) -> RunEvent:
    """Append a monotonic `RunEvent` row for `run_id` within the caller's transaction."""
    if lock_run:
        await _lock_run(session, run_id)

    next_seq = await _next_event_seq(session, run_id)
    event = RunEvent(
        run_id=run_id,
        seq=next_seq,
        event_type=event_type,
        payload=dict(payload),
    )
    session.add(event)
    await session.flush()
    _track_pending_run_event(session, event)
    return event


async def transition_run_state(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    to_state: RunState,
    expected_version: int | None = None,
    reason: str | None = None,
    error_message: str | None = None,
    metadata: dict[str, object] | None = None,
) -> TransitionResult:
    """Atomically validate and apply a run state transition plus its `run.state_changed` event."""
    run = await _lock_run(session, run_id)

    if expected_version is not None and run.version != expected_version:
        raise OptimisticLockError(
            run_id=run.id,
            expected_version=expected_version,
            actual_version=run.version,
        )

    from_state = RunState(run.state)
    validate_transition(from_state, to_state, run_id=run.id)

    now_utc = datetime.now(UTC)
    run.state = to_state.value
    run.version += 1
    run.updated_at = now_utc

    if from_state is RunState.QUEUED and run.started_at is None:
        run.started_at = now_utc

    if is_terminal(to_state):
        run.completed_at = now_utc

    if error_message is not None:
        run.error_message = error_message

    event_payload: dict[str, object] = {
        "from_state": from_state.value,
        "to_state": to_state.value,
        "version": run.version,
    }
    if reason is not None:
        event_payload["reason"] = reason
    if error_message is not None:
        event_payload["error_message"] = error_message
    if metadata is not None:
        event_payload["metadata"] = dict(metadata)

    event = await append_run_event(
        session,
        run_id=run.id,
        event_type="run.state_changed",
        payload=event_payload,
        lock_run=False,
    )

    logger.info(
        "run.state_changed",
        run_id=str(run.id),
        commit_sha=run.commit_sha,
        from_state=from_state.value,
        to_state=to_state.value,
        version=run.version,
    )
    return TransitionResult(run=run, event=event)
