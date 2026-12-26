"""Live PostgreSQL 16 + Redis 7 integration tests for Phase 2.3 indexing pipeline."""

from __future__ import annotations

import asyncio
import subprocess
import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repomedic.core.config import get_settings
from repomedic.core.redis import create_redis_client
from repomedic.core.streams import (
    TOPIC_RUNS,
    dlq_stream_name,
    ensure_consumer_group,
    read_group_messages,
)
from repomedic.modules.indexing import (
    EMBEDDING_DIMENSIONS,
    CodeChunk,
    CodeSymbol,
    EmbeddingError,
    EmbeddingTaskType,
    HashEmbeddingProvider,
    handle_indexing_message,
    index_snapshot,
)
from repomedic.modules.indexing.indexer import _mark_snapshot_failed
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository, RepoSnapshot, SnapshotStatus
from repomedic.modules.runs import (
    OutboxEvent,
    OutboxRelay,
    Run,
    RunEvent,
    RunState,
    WorkerStreamSpec,
    enqueue_outbox_event,
)

pytestmark = pytest.mark.integration


def _git(repo_dir: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _create_fixture_repo(repo_dir: Path) -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "--quiet")
    _git(repo_dir, "config", "user.name", "RepoMedic Test")
    _git(repo_dir, "config", "user.email", "test@repomedic.local")
    _git(repo_dir, "config", "core.autocrlf", "false")

    (repo_dir / "pkg").mkdir()
    (repo_dir / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo_dir / "pkg" / "calc.py").write_text(
        '"""Arithmetic helpers."""\n\n\ndef add(a: int, b: int) -> int:\n    """Add two ints."""\n'
        "    return a + b\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "commit 1")
    commit_1 = _git(repo_dir, "rev-parse", "HEAD")

    (repo_dir / "pkg" / "calc.py").write_text(
        '"""Arithmetic helpers v2."""\n\n\ndef add(a: int, b: int) -> int:\n'
        '    """Add two ints."""\n    return a + b\n\n\ndef multiply(a: int, b: int) -> int:\n'
        "    return a * b\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "commit 2")
    commit_2 = _git(repo_dir, "rev-parse", "HEAD")

    return commit_1, commit_2


class _SpyEmbeddingProvider:
    def __init__(self) -> None:
        self._inner = HashEmbeddingProvider()
        self.calls: int = 0

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def dimensions(self) -> int:
        return self._inner.dimensions

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: EmbeddingTaskType = EmbeddingTaskType.RETRIEVAL_DOCUMENT,
    ) -> list[list[float]]:
        self.calls += 1
        return await self._inner.embed_texts(texts, task_type=task_type)


class _FailingEmbeddingProvider:
    @property
    def model_name(self) -> str:
        return "failing-embedding-test"

    @property
    def dimensions(self) -> int:
        return EMBEDDING_DIMENSIONS

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: EmbeddingTaskType = EmbeddingTaskType.RETRIEVAL_DOCUMENT,
    ) -> list[list[float]]:
        _ = (texts, task_type)
        raise EmbeddingError("simulated provider outage")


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


async def _seed_repo(session_factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        repo = Repository(owner="repomedic-idx-test", name=f"repo-{suffix}")
        session.add(repo)
        await session.commit()
        return repo.id


async def _cleanup(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    repo_ids: list[uuid.UUID],
    outbox_ids: list[int] | None = None,
    run_ids: list[uuid.UUID] | None = None,
) -> None:
    async with session_factory() as session:
        if outbox_ids:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.id.in_(outbox_ids)))
        if run_ids:
            await session.execute(
                delete(OutboxEvent).where(
                    OutboxEvent.aggregate_type == "run",
                    OutboxEvent.aggregate_id.in_([str(rid) for rid in run_ids]),
                )
            )
        if repo_ids:
            await session.execute(delete(Repository).where(Repository.id.in_(repo_ids)))
        await session.commit()


async def test_index_snapshot_idempotency_force_and_commit_isolation(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_dir = tmp_path / "fixture_repo"
    cache_root = tmp_path / "cache"
    commit_1, commit_2 = _create_fixture_repo(repo_dir)
    repo_id = await _seed_repo(session_factory)
    spy = _SpyEmbeddingProvider()

    try:
        first = await index_snapshot(
            session_factory=session_factory,
            repository_id=repo_id,
            commit_sha=commit_1,
            source_url_or_path=str(repo_dir),
            cache_root=cache_root,
            embedding_provider=spy,
        )
        assert first.status == SnapshotStatus.READY
        assert first.reused_existing is False
        assert first.embedding_model == "hash-embedding-v1"
        assert first.chunks_count >= 2
        assert first.symbols_count >= 1
        assert spy.calls == 1

        # Idempotent re-index skips embedding entirely.
        reused = await index_snapshot(
            session_factory=session_factory,
            repository_id=repo_id,
            commit_sha=commit_1,
            source_url_or_path=str(repo_dir),
            cache_root=cache_root,
            embedding_provider=spy,
        )
        assert reused.reused_existing is True
        assert reused.snapshot_id == first.snapshot_id
        assert reused.chunks_count == first.chunks_count
        assert reused.symbols_count == first.symbols_count
        assert spy.calls == 1

        # Force re-index cleanly replaces rows without UniqueViolation.
        forced = await index_snapshot(
            session_factory=session_factory,
            repository_id=repo_id,
            commit_sha=commit_1,
            source_url_or_path=str(repo_dir),
            cache_root=cache_root,
            embedding_provider=spy,
            force_reindex=True,
        )
        assert forced.reused_existing is False
        assert forced.status == SnapshotStatus.READY
        assert forced.chunks_count == first.chunks_count
        assert spy.calls == 2

        # Second commit coexists cleanly with zero cross-commit leakage.
        second = await index_snapshot(
            session_factory=session_factory,
            repository_id=repo_id,
            commit_sha=commit_2,
            source_url_or_path=str(repo_dir),
            cache_root=cache_root,
            embedding_provider=spy,
        )
        assert second.snapshot_id != first.snapshot_id
        assert second.chunks_count > first.chunks_count

        async with session_factory() as session:
            c1_shas = set(
                (
                    await session.scalars(
                        select(CodeChunk.commit_sha).where(
                            CodeChunk.snapshot_id == first.snapshot_id
                        )
                    )
                ).all()
            )
            c2_shas = set(
                (
                    await session.scalars(
                        select(CodeChunk.commit_sha).where(
                            CodeChunk.snapshot_id == second.snapshot_id
                        )
                    )
                ).all()
            )
            s1_shas = set(
                (
                    await session.scalars(
                        select(CodeSymbol.commit_sha).where(
                            CodeSymbol.snapshot_id == first.snapshot_id
                        )
                    )
                ).all()
            )
            s2_shas = set(
                (
                    await session.scalars(
                        select(CodeSymbol.commit_sha).where(
                            CodeSymbol.snapshot_id == second.snapshot_id
                        )
                    )
                ).all()
            )
            assert c1_shas == {commit_1}
            assert c2_shas == {commit_2}
            assert s1_shas == {commit_1}
            assert s2_shas == {commit_2}
    finally:
        await _cleanup(session_factory, repo_ids=[repo_id])


async def test_index_snapshot_failure_marks_failed_and_recovers(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_dir = tmp_path / "fixture_repo"
    cache_root = tmp_path / "cache"
    commit_1, _commit_2 = _create_fixture_repo(repo_dir)
    repo_id = await _seed_repo(session_factory)

    try:
        with pytest.raises(EmbeddingError, match="simulated provider outage"):
            await index_snapshot(
                session_factory=session_factory,
                repository_id=repo_id,
                commit_sha=commit_1,
                source_url_or_path=str(repo_dir),
                cache_root=cache_root,
                embedding_provider=_FailingEmbeddingProvider(),
            )

        async with session_factory() as session:
            snapshot = await session.scalar(
                select(RepoSnapshot).where(
                    RepoSnapshot.repository_id == repo_id,
                    RepoSnapshot.commit_sha == commit_1,
                )
            )
            assert snapshot is not None
            assert snapshot.status == SnapshotStatus.FAILED.value
            chunk_count = int(
                (
                    await session.execute(
                        select(func.count(CodeChunk.id)).where(CodeChunk.snapshot_id == snapshot.id)
                    )
                ).scalar_one()
            )
            assert chunk_count == 0

        recovered = await index_snapshot(
            session_factory=session_factory,
            repository_id=repo_id,
            commit_sha=commit_1,
            source_url_or_path=str(repo_dir),
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
        )
        assert recovered.status == SnapshotStatus.READY
        assert recovered.reused_existing is False
        assert recovered.chunks_count >= 2
    finally:
        await _cleanup(session_factory, repo_ids=[repo_id])


async def test_indexer_worker_end_to_end_transitions_and_enqueues_runs_outbox(
    db_engine: AsyncEngine,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_dir = tmp_path / "fixture_repo"
    cache_root = tmp_path / "cache"
    commit_1, _commit_2 = _create_fixture_repo(repo_dir)
    repo_id = await _seed_repo(session_factory)
    stream = f"test:repomedic.indexing:{uuid.uuid4().hex}"
    group = f"test-indexer-{uuid.uuid4().hex[:8]}"
    outbox_ids: list[int] = []
    run_id: uuid.UUID | None = None

    try:
        async with session_factory() as session:
            issue = Issue(
                repository_id=repo_id,
                issue_number=99,
                title="Fix add edge case",
                url="https://github.com/repomedic-idx-test/repo/issues/99",
            )
            session.add(issue)
            await session.flush()

            run = Run(
                repository_id=repo_id,
                issue_id=issue.id,
                commit_sha=commit_1,
                state=RunState.QUEUED.value,
            )
            session.add(run)
            await session.flush()
            run_id = run.id

            ob = await enqueue_outbox_event(
                session,
                topic=stream,
                aggregate_type="run",
                aggregate_id=str(run.id),
                payload={
                    "run_id": str(run.id),
                    "repository_id": str(repo_id),
                    "commit_sha": commit_1,
                    "source_url": str(repo_dir),
                },
            )
            outbox_ids.append(ob.id)
            await session.commit()

        relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        relay_result = await relay.relay_once()
        assert relay_result.published >= 1

        await ensure_consumer_group(redis_client, stream, group)
        messages = await read_group_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="indexer-test-1",
            count=1,
            block_ms=100,
        )
        assert len(messages) == 1

        spec = WorkerStreamSpec(
            worker_name="indexer",
            stream=stream,
            group=group,
            event_type="worker.indexing_completed",
        )
        ok = await handle_indexing_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=messages[0],
            spec=spec,
            consumer="indexer-test-1",
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
        )
        assert ok is True

        pending = await redis_client.xpending(stream, group)
        assert int(pending["pending"]) == 0

        async with session_factory() as session:
            run_after = await session.get(Run, run_id)
            assert run_after is not None
            assert run_after.state == RunState.RETRIEVING.value
            assert run_after.repo_snapshot_id is not None

            events = list(
                (
                    await session.scalars(
                        select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)
                    )
                ).all()
            )
            state_changes = [
                (e.payload["from_state"], e.payload["to_state"])
                for e in events
                if e.event_type == "run.state_changed"
            ]
            assert state_changes == [
                ("QUEUED", "INDEXING"),
                ("INDEXING", "RETRIEVING"),
            ]
            assert any(e.event_type == "worker.indexing_completed" for e in events)

            next_outbox = list(
                (
                    await session.scalars(
                        select(OutboxEvent).where(
                            OutboxEvent.topic == TOPIC_RUNS,
                            OutboxEvent.aggregate_id == str(run_id),
                        )
                    )
                ).all()
            )
            assert len(next_outbox) == 1
            assert next_outbox[0].payload["snapshot_id"] == str(run_after.repo_snapshot_id)
            assert next_outbox[0].payload["commit_sha"] == commit_1
            outbox_ids.extend(row.id for row in next_outbox)

        # Redelivery after RETRIEVING should idempotently ACK without duplicate events.
        ok_redelivery = await handle_indexing_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=messages[0],
            spec=spec,
            consumer="indexer-test-2",
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
        )
        assert ok_redelivery is True
    finally:
        await redis_client.delete(stream, dlq_stream_name(stream))
        await _cleanup(
            session_factory,
            repo_ids=[repo_id],
            outbox_ids=outbox_ids,
            run_ids=[run_id] if run_id is not None else None,
        )


async def test_concurrent_index_snapshot_and_mark_failed_guard(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_dir = tmp_path / "fixture_repo"
    cache_root = tmp_path / "cache"
    commit_1, _commit_2 = _create_fixture_repo(repo_dir)
    repo_id = await _seed_repo(session_factory)
    provider = HashEmbeddingProvider()

    try:
        res_a, res_b = await asyncio.gather(
            index_snapshot(
                session_factory=session_factory,
                repository_id=repo_id,
                commit_sha=commit_1,
                source_url_or_path=str(repo_dir),
                cache_root=cache_root,
                embedding_provider=provider,
            ),
            index_snapshot(
                session_factory=session_factory,
                repository_id=repo_id,
                commit_sha=commit_1,
                source_url_or_path=str(repo_dir),
                cache_root=cache_root,
                embedding_provider=provider,
            ),
        )
        assert res_a.snapshot_id == res_b.snapshot_id
        assert res_a.status == SnapshotStatus.READY
        assert res_b.status == SnapshotStatus.READY
        assert res_a.chunks_count == res_b.chunks_count
        assert res_a.symbols_count == res_b.symbols_count
        assert res_a.chunks_count >= 2

        # Calling _mark_snapshot_failed on a READY snapshot must never clobber it.
        await _mark_snapshot_failed(session_factory, res_a.snapshot_id)

        async with session_factory() as session:
            snapshot = await session.get(RepoSnapshot, res_a.snapshot_id)
            assert snapshot is not None
            assert snapshot.status == SnapshotStatus.READY.value
            chunk_count = int(
                (
                    await session.execute(
                        select(func.count(CodeChunk.id)).where(
                            CodeChunk.snapshot_id == res_a.snapshot_id
                        )
                    )
                ).scalar_one()
            )
            symbol_count = int(
                (
                    await session.execute(
                        select(func.count(CodeSymbol.id)).where(
                            CodeSymbol.snapshot_id == res_a.snapshot_id
                        )
                    )
                ).scalar_one()
            )
            assert chunk_count == res_a.chunks_count
            assert symbol_count == res_a.symbols_count
    finally:
        await _cleanup(session_factory, repo_ids=[repo_id])


async def test_indexer_worker_dlq_transitions_run_to_failed(
    db_engine: AsyncEngine,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_dir = tmp_path / "fixture_repo"
    cache_root = tmp_path / "cache"
    commit_1, _commit_2 = _create_fixture_repo(repo_dir)
    repo_id = await _seed_repo(session_factory)
    stream = f"test:repomedic.indexing.dlq:{uuid.uuid4().hex}"
    dlq_stream = dlq_stream_name(stream)
    group = f"test-indexer-dlq-{uuid.uuid4().hex[:8]}"
    outbox_ids: list[int] = []
    run_id: uuid.UUID | None = None

    try:
        async with session_factory() as session:
            issue = Issue(
                repository_id=repo_id,
                issue_number=101,
                title="Trigger DLQ failure",
                url="https://github.com/repomedic-idx-test/repo/issues/101",
            )
            session.add(issue)
            await session.flush()

            run = Run(
                repository_id=repo_id,
                issue_id=issue.id,
                commit_sha=commit_1,
                state=RunState.QUEUED.value,
            )
            session.add(run)
            await session.flush()
            run_id = run.id

            ob = await enqueue_outbox_event(
                session,
                topic=stream,
                aggregate_type="run",
                aggregate_id=str(run.id),
                payload={
                    "run_id": str(run.id),
                    "repository_id": str(repo_id),
                    "commit_sha": commit_1,
                    "source_url": str(repo_dir),
                },
            )
            outbox_ids.append(ob.id)
            await session.commit()

        relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        await relay.relay_once()

        await ensure_consumer_group(redis_client, stream, group)
        messages = await read_group_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="indexer-dlq-1",
            count=1,
            block_ms=100,
        )
        assert len(messages) == 1

        spec = WorkerStreamSpec(
            worker_name="indexer",
            stream=stream,
            group=group,
            event_type="worker.indexing_completed",
            max_deliveries=1,
        )
        ok = await handle_indexing_message(
            session_factory=session_factory,
            redis_client=redis_client,
            raw_message=messages[0],
            spec=spec,
            consumer="indexer-dlq-1",
            cache_root=cache_root,
            embedding_provider=_FailingEmbeddingProvider(),
        )
        assert ok is False

        pending = await redis_client.xpending(stream, group)
        assert int(pending["pending"]) == 0
        dlq_entries = await redis_client.xrange(dlq_stream)
        assert dlq_entries is not None
        assert len(dlq_entries) == 1

        async with session_factory() as session:
            run_after = await session.get(Run, run_id)
            assert run_after is not None
            assert run_after.state == RunState.FAILED.value
            assert run_after.completed_at is not None
            assert run_after.error_message is not None
            assert "simulated provider outage" in run_after.error_message

            events = list(
                (
                    await session.scalars(
                        select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)
                    )
                ).all()
            )
            state_changes = [
                (e.payload["from_state"], e.payload["to_state"])
                for e in events
                if e.event_type == "run.state_changed"
            ]
            assert state_changes == [
                ("QUEUED", "INDEXING"),
                ("INDEXING", "FAILED"),
            ]
            failed_event = next(
                e
                for e in events
                if e.event_type == "run.state_changed" and e.payload["to_state"] == "FAILED"
            )
            assert failed_event.payload["reason"] == "indexing_dead_lettered"
    finally:
        await redis_client.delete(stream, dlq_stream)
        await _cleanup(
            session_factory,
            repo_ids=[repo_id],
            outbox_ids=outbox_ids,
            run_ids=[run_id] if run_id is not None else None,
        )
