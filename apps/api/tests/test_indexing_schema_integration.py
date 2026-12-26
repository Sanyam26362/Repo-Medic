"""Live PostgreSQL 16 + pgvector integration tests for Phase 2.1 indexing schema."""

from __future__ import annotations

import math
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from repomedic.core.config import get_settings
from repomedic.modules.indexing.models import (
    EMBEDDING_DIMENSIONS,
    ChunkKind,
    CodeChunk,
    CodeSymbol,
    SymbolEntryKind,
    SymbolKind,
)
from repomedic.modules.repos.models import Repository, RepoSnapshot, SnapshotStatus

pytestmark = pytest.mark.integration

SAMPLE_SHA = "d" * 40


def _basis_vector(index: int, dims: int = EMBEDDING_DIMENSIONS) -> list[float]:
    vec = [0.0] * dims
    vec[index] = 1.0
    return vec


def _blended_vector(weights: dict[int, float], dims: int = EMBEDDING_DIMENSIONS) -> list[float]:
    vec = [0.0] * dims
    for idx, weight in weights.items():
        vec[idx] = weight
    norm = math.sqrt(sum(val * val for val in vec))
    return [val / norm for val in vec]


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


async def _seed_snapshot(
    session: AsyncSession,
    *,
    commit_sha: str = SAMPLE_SHA,
) -> RepoSnapshot:
    suffix = uuid.uuid4().hex[:8]
    repo = Repository(
        owner="repomedic-indexing-test",
        name=f"repo-{suffix}",
    )
    session.add(repo)
    await session.flush()

    snapshot = RepoSnapshot(
        repository_id=repo.id,
        commit_sha=commit_sha,
        status=SnapshotStatus.READY.value,
        index_version=1,
    )
    session.add(snapshot)
    await session.flush()
    return snapshot


async def test_code_chunk_search_tsv_generated_and_queryable(db_session: AsyncSession) -> None:
    snapshot = await _seed_snapshot(db_session)
    chunk = CodeChunk(
        snapshot_id=snapshot.id,
        commit_sha=SAMPLE_SHA,
        file_path="src/parser.py",
        chunk_kind=ChunkKind.FUNCTION.value,
        symbol_name="parse_invoice",
        qualified_name="src.parser.parse_invoice",
        start_line=10,
        end_line=22,
        content="def parse_invoice(raw: str) -> dict:\n    return {'total': 0}\n",
        content_sha256="1" * 64,
        embedding_model="gemini-embedding-001",
        embedding=_basis_vector(0),
    )
    db_session.add(chunk)
    await db_session.flush()

    stmt = select(CodeChunk.id, CodeChunk.search_tsv).where(
        CodeChunk.snapshot_id == snapshot.id,
        CodeChunk.search_tsv.op("@@")(func.plainto_tsquery("english", "parse_invoice")),
    )
    row = (await db_session.execute(stmt)).one()
    assert row.id == chunk.id
    assert row.search_tsv is not None


async def test_code_chunk_cosine_distance_query(db_session: AsyncSession) -> None:
    snapshot = await _seed_snapshot(db_session)
    near_chunk = CodeChunk(
        snapshot_id=snapshot.id,
        commit_sha=SAMPLE_SHA,
        file_path="src/near.py",
        chunk_kind=ChunkKind.FUNCTION.value,
        symbol_name="near_fn",
        qualified_name="src.near.near_fn",
        start_line=1,
        end_line=2,
        content="def near_fn() -> int:\n    return 1\n",
        content_sha256="2" * 64,
        embedding_model="gemini-embedding-001",
        embedding=_blended_vector({0: 0.95, 1: 0.05}),
    )
    far_chunk = CodeChunk(
        snapshot_id=snapshot.id,
        commit_sha=SAMPLE_SHA,
        file_path="src/far.py",
        chunk_kind=ChunkKind.FUNCTION.value,
        symbol_name="far_fn",
        qualified_name="src.far.far_fn",
        start_line=1,
        end_line=2,
        content="def far_fn() -> int:\n    return 2\n",
        content_sha256="3" * 64,
        embedding_model="gemini-embedding-001",
        embedding=_basis_vector(1),
    )
    db_session.add_all([near_chunk, far_chunk])
    await db_session.flush()

    query_vec = _basis_vector(0)
    distance = CodeChunk.embedding.cosine_distance(query_vec).label("distance")
    stmt = (
        select(CodeChunk.id, distance)
        .where(CodeChunk.snapshot_id == snapshot.id)
        .order_by(distance.asc())
    )
    rows = (await db_session.execute(stmt)).all()
    assert [row.id for row in rows] == [near_chunk.id, far_chunk.id]
    assert rows[0].distance < rows[1].distance
    assert math.isclose(rows[1].distance, 1.0, abs_tol=1e-6)


async def test_code_symbol_definition_and_reference_round_trip(db_session: AsyncSession) -> None:
    snapshot = await _seed_snapshot(db_session)
    definition = CodeSymbol(
        snapshot_id=snapshot.id,
        commit_sha=SAMPLE_SHA,
        symbol_name="compute_total",
        qualified_name="billing.compute_total",
        entry_kind=SymbolEntryKind.DEFINITION.value,
        symbol_kind=SymbolKind.FUNCTION.value,
        file_path="billing.py",
        start_line=5,
        end_line=12,
        signature="def compute_total(items: list[int]) -> int:",
        docstring="Sum line items.",
    )
    reference = CodeSymbol(
        snapshot_id=snapshot.id,
        commit_sha=SAMPLE_SHA,
        symbol_name="compute_total",
        qualified_name="billing.compute_total",
        entry_kind=SymbolEntryKind.REFERENCE.value,
        symbol_kind=SymbolKind.CALL.value,
        file_path="checkout.py",
        start_line=20,
        end_line=20,
        enclosing_symbol="checkout.finalize",
        context="total = compute_total(cart.items)",
    )
    db_session.add_all([definition, reference])
    await db_session.flush()

    defs = (
        await db_session.scalars(
            select(CodeSymbol).where(
                CodeSymbol.snapshot_id == snapshot.id,
                CodeSymbol.symbol_name == "compute_total",
                CodeSymbol.entry_kind == SymbolEntryKind.DEFINITION.value,
            )
        )
    ).all()
    refs = (
        await db_session.scalars(
            select(CodeSymbol).where(
                CodeSymbol.snapshot_id == snapshot.id,
                CodeSymbol.symbol_name == "compute_total",
                CodeSymbol.entry_kind == SymbolEntryKind.REFERENCE.value,
            )
        )
    ).all()
    assert [row.id for row in defs] == [definition.id]
    assert [row.id for row in refs] == [reference.id]


async def test_code_chunk_end_line_before_start_line_rejected(db_session: AsyncSession) -> None:
    snapshot = await _seed_snapshot(db_session)
    db_session.add(
        CodeChunk(
            snapshot_id=snapshot.id,
            commit_sha=SAMPLE_SHA,
            file_path="src/bad.py",
            chunk_kind=ChunkKind.FUNCTION.value,
            start_line=10,
            end_line=5,
            content="def bad(): pass\n",
            content_sha256="4" * 64,
            embedding_model="gemini-embedding-001",
            embedding=_basis_vector(0),
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_code_chunk_invalid_chunk_kind_rejected(db_session: AsyncSession) -> None:
    snapshot = await _seed_snapshot(db_session)
    db_session.add(
        CodeChunk(
            snapshot_id=snapshot.id,
            commit_sha=SAMPLE_SHA,
            file_path="src/bad_kind.py",
            chunk_kind="not_a_kind",
            start_line=1,
            end_line=2,
            content="x = 1\n",
            content_sha256="5" * 64,
            embedding_model="gemini-embedding-001",
            embedding=_basis_vector(0),
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_code_chunk_duplicate_span_rejected(db_session: AsyncSession) -> None:
    snapshot = await _seed_snapshot(db_session)
    kwargs = {
        "snapshot_id": snapshot.id,
        "commit_sha": SAMPLE_SHA,
        "file_path": "src/dup.py",
        "chunk_kind": ChunkKind.FUNCTION.value,
        "start_line": 1,
        "end_line": 3,
        "content": "def dup():\n    return 1\n",
        "content_sha256": "6" * 64,
        "embedding_model": "gemini-embedding-001",
        "embedding": _basis_vector(0),
    }
    db_session.add(CodeChunk(**kwargs))
    await db_session.flush()

    db_session.add(CodeChunk(**kwargs))
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_code_chunk_wrong_embedding_dimension_rejected(db_session: AsyncSession) -> None:
    snapshot = await _seed_snapshot(db_session)
    db_session.add(
        CodeChunk(
            snapshot_id=snapshot.id,
            commit_sha=SAMPLE_SHA,
            file_path="src/bad_dim.py",
            chunk_kind=ChunkKind.FUNCTION.value,
            start_line=1,
            end_line=2,
            content="x = 1\n",
            content_sha256="7" * 64,
            embedding_model="gemini-embedding-001",
            embedding=[0.1] * 10,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError)):
        await db_session.flush()


@pytest.mark.parametrize(
    ("entry_kind", "symbol_kind"),
    [
        ("invalid_entry", SymbolKind.FUNCTION.value),
        (SymbolEntryKind.DEFINITION.value, "invalid_symbol"),
    ],
)
async def test_code_symbol_invalid_enum_values_rejected(
    db_session: AsyncSession,
    entry_kind: str,
    symbol_kind: str,
) -> None:
    snapshot = await _seed_snapshot(db_session)
    db_session.add(
        CodeSymbol(
            snapshot_id=snapshot.id,
            commit_sha=SAMPLE_SHA,
            symbol_name="foo",
            entry_kind=entry_kind,
            symbol_kind=symbol_kind,
            file_path="src/foo.py",
            start_line=1,
            end_line=1,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
