"""Live PostgreSQL 16 integration tests for the explicit run state machine service."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import datetime

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repomedic.core.config import get_settings
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs import (
    TERMINAL_STATES,
    InvalidStateTransitionError,
    OptimisticLockError,
    Run,
    RunEvent,
    RunNotFoundError,
    RunState,
    append_run_event,
    transition_run_state,
)

pytestmark = pytest.mark.integration

SAMPLE_SHA = "d" * 40


@pytest.fixture
async def db_engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(get_settings().app.database_url, pool_pre_ping=True, future=True)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Yield a session wrapped in an outer transaction that always rolls back."""
    async with db_engine.connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(
            bind=conn,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()


async def _seed_run(
    session: AsyncSession,
    *,
    state: RunState = RunState.QUEUED,
) -> tuple[Repository, Run]:
    suffix = uuid.uuid4().hex[:8]
    repo = Repository(owner="repomedic-sm", name=f"repo-{suffix}")
    session.add(repo)
    await session.flush()

    issue = Issue(
        repository_id=repo.id,
        issue_number=1,
        title="State machine test issue",
        url=f"https://github.com/repomedic-sm/repo-{suffix}/issues/1",
    )
    session.add(issue)
    await session.flush()

    run = Run(
        repository_id=repo.id,
        issue_id=issue.id,
        commit_sha=SAMPLE_SHA,
        state=state.value,
    )
    session.add(run)
    await session.flush()
    return repo, run


async def _fetch_events(session: AsyncSession, run_id: uuid.UUID) -> list[RunEvent]:
    stmt = select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)
    return list((await session.scalars(stmt)).all())


async def test_happy_path_full_lifecycle_with_retry(db_session: AsyncSession) -> None:
    _repo, run = await _seed_run(db_session)
    path: list[RunState] = [
        RunState.INDEXING,
        RunState.RETRIEVING,
        RunState.DIAGNOSING,
        RunState.PATCHING,
        RunState.VERIFYING,
        RunState.DIAGNOSING,
        RunState.PATCHING,
        RunState.VERIFYING,
        RunState.PR_CREATED,
    ]

    expected_version = 1
    first_started_at: datetime | None = None
    prev_state = RunState.QUEUED

    for target in path:
        result = await transition_run_state(
            db_session,
            run_id=run.id,
            to_state=target,
            expected_version=expected_version,
            reason=f"step-{expected_version}",
            metadata={"attempt": 1 if expected_version <= 5 else 2},
        )
        expected_version += 1
        assert result.run.state == target.value
        assert result.run.version == expected_version
        assert result.event.seq == expected_version - 1
        assert result.event.event_type == "run.state_changed"
        assert result.event.payload == {
            "from_state": prev_state.value,
            "to_state": target.value,
            "version": expected_version,
            "reason": f"step-{expected_version - 1}",
            "metadata": {"attempt": 1 if expected_version - 1 <= 5 else 2},
        }

        if prev_state is RunState.QUEUED:
            assert result.run.started_at is not None
            first_started_at = result.run.started_at
        else:
            assert result.run.started_at == first_started_at

        if target is RunState.PR_CREATED:
            assert result.run.completed_at is not None
        else:
            assert result.run.completed_at is None

        prev_state = target

    events = await _fetch_events(db_session, run.id)
    assert [event.seq for event in events] == list(range(1, len(path) + 1))


async def test_unknown_run_id_raises_not_found(db_session: AsyncSession) -> None:
    missing_id = uuid.uuid4()
    with pytest.raises(RunNotFoundError) as exc_info:
        await transition_run_state(
            db_session,
            run_id=missing_id,
            to_state=RunState.INDEXING,
        )
    assert exc_info.value.run_id == missing_id


async def test_append_run_event_unknown_run_id_raises_not_found(
    db_session: AsyncSession,
) -> None:
    missing_id = uuid.uuid4()
    with pytest.raises(RunNotFoundError) as exc_info:
        await append_run_event(
            db_session,
            run_id=missing_id,
            event_type="run.note",
            payload={},
        )
    assert exc_info.value.run_id == missing_id


async def test_invalid_transition_leaves_state_version_and_events_unchanged(
    db_session: AsyncSession,
) -> None:
    _repo, run = await _seed_run(db_session, state=RunState.QUEUED)

    with pytest.raises(InvalidStateTransitionError) as exc_info:
        await transition_run_state(
            db_session,
            run_id=run.id,
            to_state=RunState.PR_CREATED,
            expected_version=1,
        )
    assert exc_info.value.run_id == run.id
    assert exc_info.value.from_state is RunState.QUEUED
    assert exc_info.value.to_state is RunState.PR_CREATED

    assert run.state == RunState.QUEUED.value
    assert run.version == 1
    assert run.started_at is None
    assert run.completed_at is None
    assert await _fetch_events(db_session, run.id) == []


@pytest.mark.parametrize("terminal_state", sorted(TERMINAL_STATES, key=lambda s: s.value))
async def test_terminal_states_reject_further_transitions(
    db_session: AsyncSession,
    terminal_state: RunState,
) -> None:
    _repo, run = await _seed_run(db_session, state=terminal_state)

    with pytest.raises(InvalidStateTransitionError):
        await transition_run_state(
            db_session,
            run_id=run.id,
            to_state=RunState.QUEUED,
        )

    assert run.state == terminal_state.value
    assert run.version == 1
    assert await _fetch_events(db_session, run.id) == []


async def test_stale_expected_version_raises_optimistic_lock_error(
    db_session: AsyncSession,
) -> None:
    _repo, run = await _seed_run(db_session, state=RunState.QUEUED)
    await transition_run_state(
        db_session,
        run_id=run.id,
        to_state=RunState.INDEXING,
        expected_version=1,
    )

    with pytest.raises(OptimisticLockError) as exc_info:
        await transition_run_state(
            db_session,
            run_id=run.id,
            to_state=RunState.RETRIEVING,
            expected_version=1,
        )
    assert exc_info.value.run_id == run.id
    assert exc_info.value.expected_version == 1
    assert exc_info.value.actual_version == 2

    assert run.state == RunState.INDEXING.value
    assert run.version == 2
    events = await _fetch_events(db_session, run.id)
    assert [event.seq for event in events] == [1]


async def test_append_run_event_interleaved_produces_monotonic_seq(
    db_session: AsyncSession,
) -> None:
    _repo, run = await _seed_run(db_session, state=RunState.QUEUED)
    ev1 = await append_run_event(
        db_session,
        run_id=run.id,
        event_type="run.note",
        payload={"message": "enqueued"},
    )
    res1 = await transition_run_state(
        db_session,
        run_id=run.id,
        to_state=RunState.INDEXING,
        expected_version=1,
    )
    ev3 = await append_run_event(
        db_session,
        run_id=run.id,
        event_type="run.note",
        payload={"message": "indexing started"},
    )
    res2 = await transition_run_state(
        db_session,
        run_id=run.id,
        to_state=RunState.FAILED,
        expected_version=2,
        error_message="boom",
    )

    assert [ev1.seq, res1.event.seq, ev3.seq, res2.event.seq] == [1, 2, 3, 4]
    assert res2.run.error_message == "boom"
    assert res2.run.completed_at is not None


async def test_concurrent_workers_for_update_and_optimistic_lock(
    db_engine: AsyncEngine,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None

    try:
        async with session_factory() as setup_session:
            repo, run = await _seed_run(setup_session, state=RunState.QUEUED)
            repo_id = repo.id
            run_id = run.id
            await setup_session.commit()

        assert run_id is not None
        lock_acquired = asyncio.Event()

        async def worker_a() -> None:
            async with session_factory() as session_a:
                await transition_run_state(
                    session_a,
                    run_id=run_id,
                    to_state=RunState.INDEXING,
                    expected_version=1,
                    reason="worker-a",
                )
                lock_acquired.set()
                await asyncio.sleep(0.15)
                await session_a.commit()

        async def worker_b() -> OptimisticLockError:
            await lock_acquired.wait()
            async with session_factory() as session_b:
                try:
                    await transition_run_state(
                        session_b,
                        run_id=run_id,
                        to_state=RunState.FAILED,
                        expected_version=1,
                        error_message="worker-b",
                    )
                    await session_b.commit()
                    pytest.fail("Worker B should have raised OptimisticLockError")
                except OptimisticLockError as exc:
                    await session_b.rollback()
                    return exc

        _a_result, b_error = await asyncio.gather(worker_a(), worker_b())
        assert b_error.run_id == run_id
        assert b_error.expected_version == 1
        assert b_error.actual_version == 2

        async with session_factory() as verify_session:
            final_run = await verify_session.get(Run, run_id)
            assert final_run is not None
            assert final_run.state == RunState.INDEXING.value
            assert final_run.version == 2
            assert final_run.started_at is not None
            assert final_run.completed_at is None
            events = await _fetch_events(verify_session, run_id)
            assert len(events) == 1
            assert events[0].seq == 1
            assert events[0].payload["to_state"] == RunState.INDEXING.value
    finally:
        if repo_id is not None:
            async with session_factory() as cleanup_session:
                await cleanup_session.execute(delete(Repository).where(Repository.id == repo_id))
                await cleanup_session.commit()
