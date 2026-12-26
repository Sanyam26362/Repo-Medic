"""Live PostgreSQL 16 + pgvector integration tests for Phase 1.1 schema."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from repomedic.core.config import get_settings
from repomedic.modules.evals.models import EvalRun, RetrievalMode
from repomedic.modules.github.models import PullRequest, WebhookDelivery
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository, RepoSnapshot, SnapshotStatus
from repomedic.modules.runs.models import OutboxEvent, Patch, Run, RunEvent, RunState, RunStep

pytestmark = pytest.mark.integration

SAMPLE_SHA = "a" * 40


@pytest.fixture
async def db_engine() -> AsyncIterator[AsyncEngine]:
    database_url = get_settings().app.database_url
    engine = create_async_engine(database_url, pool_pre_ping=True, future=True)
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


async def _seed_repo_issue_run(
    session: AsyncSession,
    *,
    commit_sha: str = SAMPLE_SHA,
) -> tuple[Repository, RepoSnapshot, Issue, Run]:
    suffix = uuid.uuid4().hex[:8]
    repo = Repository(
        owner="repomedic-test",
        name=f"repo-{suffix}",
        installation_id=123456,
    )
    session.add(repo)
    await session.flush()

    snapshot = RepoSnapshot(
        repository_id=repo.id,
        commit_sha=commit_sha,
        status=SnapshotStatus.READY.value,
        index_version=1,
    )
    issue = Issue(
        repository_id=repo.id,
        issue_number=42,
        title="Fix edge case in parser",
        body="Raises ValueError on empty input.",
        url=f"https://github.com/repomedic-test/repo-{suffix}/issues/42",
        labels=["bug"],
    )
    session.add_all([snapshot, issue])
    await session.flush()

    run = Run(
        repository_id=repo.id,
        issue_id=issue.id,
        repo_snapshot_id=snapshot.id,
        commit_sha=commit_sha,
        state=RunState.QUEUED.value,
        max_tokens=50_000,
        max_cost_usd=Decimal("1.0000"),
    )
    session.add(run)
    await session.flush()
    return repo, snapshot, issue, run


async def test_pgvector_extension_intact(db_session: AsyncSession) -> None:
    result = await db_session.execute(
        text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
    )
    assert result.scalar() == 1


async def test_full_orm_crud_round_trip(db_session: AsyncSession) -> None:
    repo, snapshot, issue, run = await _seed_repo_issue_run(db_session)

    step = RunStep(
        run_id=run.id,
        step_number=1,
        state=RunState.DIAGNOSING.value,
        tool_name="search_code",
        args_hash="b" * 64,
        input_payload={"query": "parse"},
        output_payload={"matches": 2},
        input_tokens=120,
        output_tokens=30,
        cost_usd=Decimal("0.0015"),
        duration_ms=85,
    )
    event = RunEvent(
        run_id=run.id,
        seq=1,
        event_type="state_transition",
        payload={"from": "QUEUED", "to": "INDEXING"},
    )
    outbox = OutboxEvent(
        topic="repomedic.indexing",
        aggregate_type="run",
        aggregate_id=str(run.id),
        payload={"run_id": str(run.id), "commit_sha": SAMPLE_SHA},
    )
    patch = Patch(
        run_id=run.id,
        commit_sha=SAMPLE_SHA,
        unified_diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-pass\n+return None\n",
        diff_sha256="c" * 64,
        files_changed=["app.py"],
        static_valid=True,
        static_errors=[],
        fail_to_pass_passed=True,
        pass_to_pass_passed=True,
        verification_logs={"summary": "2 passed"},
    )
    session_objects = [step, event, outbox, patch]
    db_session.add_all(session_objects)
    await db_session.flush()

    pr = PullRequest(
        run_id=run.id,
        repository_id=repo.id,
        patch_id=patch.id,
        commit_sha=SAMPLE_SHA,
        branch_name="repomedic/issue-42",
        pr_number=7,
        pr_url=f"https://github.com/{repo.owner}/{repo.name}/pull/7",
    )
    delivery = WebhookDelivery(
        delivery_id=f"deliv-{uuid.uuid4().hex}",
        event_type="issues",
        signature_valid=True,
        payload={"action": "opened"},
    )
    eval_run = EvalRun(
        name="baseline-hybrid",
        dataset_name="pytest-mini",
        retrieval_mode=RetrievalMode.HYBRID.value,
        commit_sha=SAMPLE_SHA,
        metrics={"recall_at_5": 0.85},
    )
    db_session.add_all([pr, delivery, eval_run])
    await db_session.flush()

    assert isinstance(event.id, int)
    assert isinstance(outbox.id, int)
    assert run.version == 1
    assert run.max_steps == 15
    assert snapshot.repository_id == repo.id
    assert issue.repository_id == repo.id
    fetched_pr = await db_session.scalar(select(PullRequest).where(PullRequest.id == pr.id))
    assert fetched_pr is not None
    assert fetched_pr.patch_id == patch.id


async def test_duplicate_webhook_delivery_id_rejected(db_session: AsyncSession) -> None:
    delivery_id = f"dup-{uuid.uuid4().hex}"
    db_session.add(
        WebhookDelivery(
            delivery_id=delivery_id,
            event_type="issues",
            signature_valid=True,
            payload={},
        )
    )
    await db_session.flush()

    db_session.add(
        WebhookDelivery(
            delivery_id=delivery_id,
            event_type="issues",
            signature_valid=True,
            payload={},
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_duplicate_repo_snapshot_commit_sha_rejected(db_session: AsyncSession) -> None:
    repo, _snapshot, _issue, _run = await _seed_repo_issue_run(db_session)

    db_session.add(
        RepoSnapshot(
            repository_id=repo.id,
            commit_sha=SAMPLE_SHA,
            status=SnapshotStatus.PENDING.value,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_duplicate_run_event_seq_rejected(db_session: AsyncSession) -> None:
    _repo, _snapshot, _issue, run = await _seed_repo_issue_run(db_session)
    db_session.add(RunEvent(run_id=run.id, seq=1, event_type="a", payload={}))
    await db_session.flush()

    db_session.add(RunEvent(run_id=run.id, seq=1, event_type="b", payload={}))
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_invalid_run_state_rejected(db_session: AsyncSession) -> None:
    repo, snapshot, issue, _run = await _seed_repo_issue_run(db_session)
    db_session.add(
        Run(
            repository_id=repo.id,
            issue_id=issue.id,
            repo_snapshot_id=snapshot.id,
            commit_sha=SAMPLE_SHA,
            state="INVALID_STATE",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


@pytest.mark.parametrize(
    ("cost_usd", "steps_used"),
    [
        (Decimal("-0.0001"), 0),
        (Decimal("0.0000"), -1),
    ],
)
async def test_negative_run_cost_or_steps_rejected(
    db_session: AsyncSession,
    cost_usd: Decimal,
    steps_used: int,
) -> None:
    repo, snapshot, issue, _run = await _seed_repo_issue_run(db_session)
    db_session.add(
        Run(
            repository_id=repo.id,
            issue_id=issue.id,
            repo_snapshot_id=snapshot.id,
            commit_sha=SAMPLE_SHA,
            state=RunState.QUEUED.value,
            cost_usd=cost_usd,
            steps_used=steps_used,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_missing_repository_fk_rejected(db_session: AsyncSession) -> None:
    repo, _snapshot, issue, _run = await _seed_repo_issue_run(db_session)
    assert repo.id != uuid.UUID(int=0)
    db_session.add(
        Run(
            repository_id=uuid.uuid4(),
            issue_id=issue.id,
            commit_sha=SAMPLE_SHA,
            state=RunState.QUEUED.value,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
