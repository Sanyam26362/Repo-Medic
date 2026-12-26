"""Live PostgreSQL 16 + Redis 7 integration tests for Phase 6.1 run events SSE."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from dataclasses import dataclass

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.config import AppSettings, Settings, get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.core.redis import create_redis_client
from repomedic.main import create_app
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Run, RunEvent, RunState
from repomedic.modules.runs.pubsub import (
    publish_run_events,
    run_events_channel,
    stream_run_events,
)
from repomedic.modules.runs.schemas import RunEventResponse
from repomedic.modules.runs.service import (
    append_run_event,
    commit_and_publish_run_events,
    transition_run_state,
)

pytestmark = pytest.mark.integration

_COMMIT_SHA = "a" * 40


@dataclass(frozen=True, slots=True)
class _ParsedSseFrame:
    event: str | None
    id: str | None
    data: dict[str, object] | None
    comment: str | None


def _parse_sse_block(block: str) -> _ParsedSseFrame | None:
    event: str | None = None
    event_id: str | None = None
    data_lines: list[str] = []
    comment: str | None = None
    for line in block.splitlines():
        if line.startswith(":"):
            comment = line[1:].strip()
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("id:"):
            event_id = line[3:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    if event is None and event_id is None and not data_lines and comment is None:
        return None
    data: dict[str, object] | None = None
    if data_lines:
        parsed = json.loads("\n".join(data_lines))
        assert isinstance(parsed, dict)
        data = {str(k): v for k, v in parsed.items()}
    return _ParsedSseFrame(event=event, id=event_id, data=data, comment=comment)


async def _wait_for_subscriber(
    redis_client: Redis,
    channel: str,
    *,
    timeout_seconds: float = 2.0,
    poll_interval_seconds: float = 0.02,
) -> None:
    """Poll Redis `PUBSUB NUMSUB` until at least one subscriber is attached to `channel`."""
    max_attempts = max(1, int(timeout_seconds / poll_interval_seconds))
    async with asyncio.timeout(timeout_seconds):
        for _ in range(max_attempts):
            counts = await redis_client.pubsub_numsub(channel)
            if counts and int(counts[0][1]) >= 1:
                return
            await asyncio.sleep(poll_interval_seconds)
    raise TimeoutError(f"Timed out waiting for subscriber on channel {channel!r}")


def _make_settings() -> Settings:
    base = get_settings()
    return Settings(
        app=AppSettings(
            app_env="test",
            service_name="repomedic-api",
            database_url=base.app.database_url,
            redis_url=base.app.redis_url,
            otel_enabled=False,
        )
    )


async def _seed_repo_issue_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        repo = Repository(
            owner=f"sse-owner-{suffix}",
            name=f"sse-repo-{suffix}",
            default_branch="main",
            is_active=True,
        )
        session.add(repo)
        await session.flush()

        issue = Issue(
            repository_id=repo.id,
            issue_number=1,
            title=f"SSE test issue {suffix}",
            body="Repro body",
            url=f"https://github.com/{repo.owner}/{repo.name}/issues/1",
        )
        session.add(issue)
        await session.flush()

        run = Run(
            repository_id=repo.id,
            issue_id=issue.id,
            commit_sha=_COMMIT_SHA,
            state=RunState.QUEUED.value,
        )
        session.add(run)
        await session.commit()
        return repo.id, issue.id, run.id


async def _cleanup_repo(
    session_factory: async_sessionmaker[AsyncSession],
    repo_id: uuid.UUID,
) -> None:
    async with session_factory() as session:
        await session.execute(delete(Repository).where(Repository.id == repo_id))
        await session.commit()


async def test_sse_live_tailing_replay_and_close_on_terminal() -> None:
    settings = _make_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    redis_client = create_redis_client(settings.app.redis_url)
    repo_id: uuid.UUID | None = None

    try:
        repo_id, _issue_id, run_id = await _seed_repo_issue_run(session_factory)
        async with session_factory() as session:
            await append_run_event(
                session,
                run_id=run_id,
                event_type="run.queued",
                payload={"step": 1},
            )
            await append_run_event(
                session,
                run_id=run_id,
                event_type="worker.indexing_received",
                payload={"step": 2},
            )
            published_initial = await commit_and_publish_run_events(session, redis_client)
        assert published_initial == 2

        app = create_app(settings)
        # Bind state directly without running lifespan (lifespan would overwrite our handles).
        app.state.db_engine = engine
        app.state.session_factory = session_factory
        app.state.redis_client = redis_client

        channel = run_events_channel(run_id)
        received_frames: list[_ParsedSseFrame] = []

        async def _publish_live_transitions() -> None:
            await _wait_for_subscriber(redis_client, channel)
            async with session_factory() as tx:
                await transition_run_state(
                    tx,
                    run_id=run_id,
                    to_state=RunState.INDEXING,
                    reason="live_start",
                )
                await transition_run_state(
                    tx,
                    run_id=run_id,
                    to_state=RunState.FAILED,
                    reason="live_terminal",
                    error_message="synthetic failure",
                )
                count = await commit_and_publish_run_events(tx, redis_client)
                assert count == 2

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # httpx.ASGITransport buffers streaming bodies before yielding chunks, so start the
            # publisher task BEFORE entering client.stream(...) to avoid deadlocking.
            publisher_task = asyncio.create_task(_publish_live_transitions())
            try:
                async with (
                    asyncio.timeout(5.0),
                    client.stream(
                        "GET",
                        f"/api/runs/{run_id}/events/stream",
                        params={"close_on_terminal": "true"},
                        headers={"Last-Event-ID": "1"},
                    ) as response,
                ):
                    assert response.status_code == 200
                    assert response.headers["content-type"].startswith("text/event-stream")
                    assert response.headers["cache-control"] == "no-cache"
                    assert response.headers["x-accel-buffering"] == "no"

                    buffer = ""
                    async for chunk in response.aiter_text():
                        buffer += chunk
                        while "\n\n" in buffer:
                            raw_block, buffer = buffer.split("\n\n", 1)
                            frame = _parse_sse_block(raw_block)
                            if frame is not None and frame.data is not None:
                                received_frames.append(frame)
            except BaseException:
                publisher_task.cancel()
                raise
            finally:
                with contextlib.suppress(asyncio.CancelledError):
                    await publisher_task

            # Existing JSON REST endpoint stays untouched and returns all 4 events.
            json_resp = await client.get(f"/api/runs/{run_id}/events")
            assert json_resp.status_code == 200
            assert [ev["seq"] for ev in json_resp.json()] == [1, 2, 3, 4]

        assert [f.id for f in received_frames] == ["2", "3", "4"]
        assert [f.event for f in received_frames] == [
            "worker.indexing_received",
            "run.state_changed",
            "run.state_changed",
        ]
        assert received_frames[1].data is not None
        assert received_frames[1].data["seq"] == 3
        assert received_frames[2].data is not None
        assert received_frames[2].data["seq"] == 4
        payload_last = received_frames[2].data["payload"]
        assert isinstance(payload_last, dict)
        assert payload_last["to_state"] == "FAILED"
    finally:
        if repo_id is not None:
            await _cleanup_repo(session_factory, repo_id)
        await redis_client.aclose()
        await engine.dispose()


async def test_sse_reconnect_duplicate_suppression_and_rollback_isolation() -> None:
    settings = _make_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    redis_client = create_redis_client(settings.app.redis_url)
    repo_id: uuid.UUID | None = None

    try:
        repo_id, _issue_id, run_id = await _seed_repo_issue_run(session_factory)
        channel = run_events_channel(run_id)

        # 1. Rollback isolation: subscribe first, flush event, rollback -> 0 Pub/Sub messages.
        rollback_sub = redis_client.pubsub()
        await rollback_sub.subscribe(channel)
        try:
            async with session_factory() as session:
                await append_run_event(
                    session,
                    run_id=run_id,
                    event_type="run.should_rollback",
                    payload={"rolled_back": True},
                )
                await session.rollback()
                # Even calling commit_and_publish_run_events afterward must publish 0 messages.
                assert await commit_and_publish_run_events(session, redis_client) == 0

            leaked = await rollback_sub.get_message(ignore_subscribe_messages=True, timeout=0.2)
            assert leaked is None
        finally:
            await rollback_sub.unsubscribe(channel)
            await rollback_sub.aclose()

        # 2. Seed seq=1,2 (non-terminal) and prove duplicate Pub/Sub suppression during live tail.
        async with session_factory() as session:
            ev1 = await append_run_event(
                session,
                run_id=run_id,
                event_type="run.queued",
                payload={"seq": 1},
            )
            ev2 = await append_run_event(
                session,
                run_id=run_id,
                event_type="run.note",
                payload={"seq": 2},
            )
            await commit_and_publish_run_events(session, redis_client)
            ev2_snapshot = RunEventResponse.model_validate(ev2)
            assert ev1.seq == 1 and ev2.seq == 2

        async def _publish_dup_then_transitions() -> None:
            await _wait_for_subscriber(redis_client, channel)
            # Duplicate of already-replayed seq=2 delivered over live Pub/Sub must be suppressed.
            await publish_run_events(redis_client, [ev2_snapshot])
            async with session_factory() as tx:
                await transition_run_state(
                    tx,
                    run_id=run_id,
                    to_state=RunState.INDEXING,
                    reason="reconnect_step",
                )
                await transition_run_state(
                    tx,
                    run_id=run_id,
                    to_state=RunState.FAILED,
                    reason="reconnect_done",
                )
                await commit_and_publish_run_events(tx, redis_client)

        dup_task = asyncio.create_task(_publish_dup_then_transitions())
        seen_ids: list[str | None] = []
        async with asyncio.timeout(5.0):
            async for sse_item in stream_run_events(
                run_id=run_id,
                session_factory=session_factory,
                redis_client=redis_client,
                last_event_id=1,
                close_on_terminal=True,
                keepalive_interval_seconds=1.0,
                poll_timeout_seconds=0.1,
            ):
                seen_ids.append(sse_item.id)
        await dup_task
        assert seen_ids == ["2", "3", "4"]

        # 3. Reconnect with Last-Event-ID: 2 -> exact replay of 3,4 with zero gaps/duplicates.
        replayed = []
        async for sse_item in stream_run_events(
            run_id=run_id,
            session_factory=session_factory,
            redis_client=redis_client,
            last_event_id=2,
            close_on_terminal=True,
            keepalive_interval_seconds=1.0,
            poll_timeout_seconds=0.1,
        ):
            replayed.append(sse_item)
        assert [item.id for item in replayed] == ["3", "4"]

        # Also verify rolled-back event never persisted in Postgres.
        async with session_factory() as session:
            event_types = list(
                (
                    await session.scalars(
                        select(RunEvent.event_type)
                        .where(RunEvent.run_id == run_id)
                        .order_by(RunEvent.seq.asc())
                    )
                ).all()
            )
        assert "run.should_rollback" not in event_types
        assert len(event_types) == 4
    finally:
        if repo_id is not None:
            await _cleanup_repo(session_factory, repo_id)
        await redis_client.aclose()
        await engine.dispose()
