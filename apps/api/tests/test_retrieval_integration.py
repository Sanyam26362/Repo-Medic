"""Live PostgreSQL 16 + pgvector integration tests for Phase 2.4 hybrid retrieval."""

from __future__ import annotations

import math
import subprocess
import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repomedic.core.config import get_settings
from repomedic.modules.evals.models import RetrievalMode
from repomedic.modules.indexing import (
    DEFAULT_RRF_K,
    EMBEDDING_DIMENSIONS,
    EmbeddingError,
    EmbeddingTaskType,
    HashEmbeddingProvider,
    SnapshotCommitMismatchError,
    SymbolKind,
    get_references,
    get_symbol,
    index_snapshot,
    search_code,
)
from repomedic.modules.repos.models import Repository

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


def _create_two_commit_fixture(repo_dir: Path) -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "--quiet")
    _git(repo_dir, "config", "user.name", "RepoMedic Test")
    _git(repo_dir, "config", "user.email", "test@repomedic.local")
    _git(repo_dir, "config", "core.autocrlf", "false")

    (repo_dir / "billing_v1").mkdir()
    (repo_dir / "billing_v1" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo_dir / "billing_v1" / "discounts.py").write_text(
        '''"""Invoice discount calculations."""


def calculate_invoice_discount(subtotal: int, percent: int) -> int:
    """Compute integer discount amount for an invoice."""
    return (subtotal * percent) // 100
''',
        encoding="utf-8",
        newline="\n",
    )
    (repo_dir / "billingXv1").mkdir()
    (repo_dir / "billingXv1" / "discounts.py").write_text(
        '''"""Decoy module proving underscore in path_prefix is escaped."""


def calculate_invoice_discount(subtotal: int, percent: int) -> int:
    """Decoy discount implementation."""
    return 0
''',
        encoding="utf-8",
        newline="\n",
    )
    (repo_dir / "billing_v1" / "billing.py").write_text(
        '''"""Invoice totals."""

from .discounts import calculate_invoice_discount


def compute_tax(subtotal: int, discount_pct: int) -> int:
    """Compute tax after applying invoice discount."""
    discount = calculate_invoice_discount(subtotal, discount_pct)
    return max(0, subtotal - discount)
''',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "commit 1")
    commit_1 = _git(repo_dir, "rev-parse", "HEAD")

    (repo_dir / "billing_v1" / "refunds.py").write_text(
        '''"""Refund workflow added in commit 2."""


def issue_refund(amount: int) -> str:
    """Issue a refund for an invoice."""
    return f"refund:{amount}"
''',
        encoding="utf-8",
        newline="\n",
    )
    (repo_dir / "billing_v1" / "billing.py").write_text(
        '''"""Invoice totals v2."""

from .discounts import calculate_invoice_discount
from .refunds import issue_refund


def compute_tax(subtotal: int, discount_pct: int) -> int:
    """Compute tax after applying invoice discount and refund hook."""
    discount = calculate_invoice_discount(subtotal, discount_pct)
    if subtotal < 0:
        issue_refund(abs(subtotal))
    return max(0, subtotal - discount)
''',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "commit 2")
    commit_2 = _git(repo_dir, "rev-parse", "HEAD")
    return commit_1, commit_2


class _FailingEmbeddingProvider:
    @property
    def model_name(self) -> str:
        return "failing-query-embedder"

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
        raise EmbeddingError("query embedding outage")


@pytest.fixture
async def db_engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(get_settings().app.database_url, pool_pre_ping=True, future=True)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _seed_and_index(
    session_factory: async_sessionmaker[AsyncSession],
    repo_dir: Path,
) -> tuple[uuid.UUID, uuid.UUID, str, uuid.UUID, str]:
    commit_1, commit_2 = _create_two_commit_fixture(repo_dir)
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        repo = Repository(owner="repomedic-ret-test", name=f"repo-{suffix}")
        session.add(repo)
        await session.commit()
        repo_id = repo.id

    provider = HashEmbeddingProvider()
    cache_root = repo_dir.parent / "cache"
    snap_1 = await index_snapshot(
        session_factory=session_factory,
        repository_id=repo_id,
        commit_sha=commit_1,
        source_url_or_path=str(repo_dir),
        cache_root=cache_root,
        embedding_provider=provider,
    )
    snap_2 = await index_snapshot(
        session_factory=session_factory,
        repository_id=repo_id,
        commit_sha=commit_2,
        source_url_or_path=str(repo_dir),
        cache_root=cache_root,
        embedding_provider=provider,
    )
    return repo_id, snap_1.snapshot_id, commit_1, snap_2.snapshot_id, commit_2


async def test_three_mode_retrieval_rrf_path_prefix_and_punctuation_query(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id, snap_1_id, commit_1, _snap_2_id, _commit_2 = await _seed_and_index(
        session_factory,
        tmp_path / "repo",
    )
    provider = HashEmbeddingProvider()

    try:
        async with session_factory() as session:
            vec_resp = await search_code(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                query="calculate_invoice_discount",
                mode=RetrievalMode.VECTOR,
                embedding_provider=provider,
                top_k=5,
            )
            assert vec_resp.effective_mode == RetrievalMode.VECTOR
            assert vec_resp.degraded_to_lexical is False
            assert len(vec_resp.hits) >= 1
            assert all(h.vector_rank is not None and h.lexical_rank is None for h in vec_resp.hits)

            lex_resp = await search_code(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                query="calculate_invoice_discount",
                mode=RetrievalMode.LEXICAL,
                top_k=5,
            )
            assert lex_resp.effective_mode == RetrievalMode.LEXICAL
            assert len(lex_resp.hits) >= 1
            assert all(h.lexical_rank is not None and h.vector_rank is None for h in lex_resp.hits)

            hyb_resp = await search_code(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                query="calculate_invoice_discount",
                mode=RetrievalMode.HYBRID,
                path_prefix="billing_v1/",
                embedding_provider=provider,
                top_k=5,
            )
            assert hyb_resp.effective_mode == RetrievalMode.HYBRID
            assert hyb_resp.degraded_to_lexical is False
            assert len(hyb_resp.hits) >= 1
            # Underscore must NOT behave as a LIKE wildcard (must exclude billingXv1/).
            assert all(h.file_path.startswith("billing_v1/") for h in hyb_resp.hits)
            assert all("billingXv1/" not in h.file_path for h in hyb_resp.hits)

            top = hyb_resp.hits[0]
            assert top.vector_rank is not None
            assert top.lexical_rank is not None
            expected_rrf = (1.0 / (DEFAULT_RRF_K + top.vector_rank)) + (
                1.0 / (DEFAULT_RRF_K + top.lexical_rank)
            )
            assert math.isclose(top.rrf_score, expected_rrf, abs_tol=1e-12)

            # Raw punctuation/code query must not crash plainto_tsquery.
            punct_resp = await search_code(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                query='def parse(x): raise ValueError("bad")',
                mode=RetrievalMode.HYBRID,
                embedding_provider=provider,
                top_k=5,
            )
            assert punct_resp.effective_mode == RetrievalMode.HYBRID
    finally:
        async with session_factory() as session:
            await session.execute(delete(Repository).where(Repository.id == repo_id))
            await session.commit()


async def test_commit_sha_isolation_and_snapshot_mismatch(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id, snap_1_id, commit_1, snap_2_id, commit_2 = await _seed_and_index(
        session_factory,
        tmp_path / "repo",
    )
    provider = HashEmbeddingProvider()

    try:
        async with session_factory() as session:
            for mode in (RetrievalMode.VECTOR, RetrievalMode.LEXICAL, RetrievalMode.HYBRID):
                resp_c1 = await search_code(
                    session,
                    snapshot_id=snap_1_id,
                    commit_sha=commit_1,
                    query="issue_refund",
                    mode=mode,
                    embedding_provider=provider,
                    top_k=10,
                )
                assert all("refunds.py" not in h.file_path for h in resp_c1.hits)
                assert all(h.symbol_name != "issue_refund" for h in resp_c1.hits)

            # Commit 2 DOES contain issue_refund.
            resp_c2 = await search_code(
                session,
                snapshot_id=snap_2_id,
                commit_sha=commit_2,
                query="issue_refund",
                mode=RetrievalMode.HYBRID,
                embedding_provider=provider,
                top_k=5,
            )
            assert any(h.file_path == "billing_v1/refunds.py" for h in resp_c2.hits)

            assert (
                await get_symbol(
                    session,
                    snapshot_id=snap_1_id,
                    commit_sha=commit_1,
                    symbol_name="issue_refund",
                )
                == []
            )
            assert (
                await get_references(
                    session,
                    snapshot_id=snap_1_id,
                    commit_sha=commit_1,
                    symbol_name="issue_refund",
                )
                == []
            )

            with pytest.raises(SnapshotCommitMismatchError):
                await search_code(
                    session,
                    snapshot_id=snap_1_id,
                    commit_sha=commit_2,
                    query="compute_tax",
                    embedding_provider=provider,
                )
            with pytest.raises(SnapshotCommitMismatchError):
                await get_symbol(
                    session,
                    snapshot_id=snap_1_id,
                    commit_sha=commit_2,
                    symbol_name="compute_tax",
                )
            with pytest.raises(SnapshotCommitMismatchError):
                await get_references(
                    session,
                    snapshot_id=snap_1_id,
                    commit_sha=commit_2,
                    symbol_name="compute_tax",
                )
    finally:
        async with session_factory() as session:
            await session.execute(delete(Repository).where(Repository.id == repo_id))
            await session.commit()


async def test_embedding_outage_degrades_hybrid_but_fails_vector(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id, snap_1_id, commit_1, _snap_2_id, _commit_2 = await _seed_and_index(
        session_factory,
        tmp_path / "repo",
    )
    failing = _FailingEmbeddingProvider()

    try:
        async with session_factory() as session:
            hyb = await search_code(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                query="calculate_invoice_discount",
                mode=RetrievalMode.HYBRID,
                embedding_provider=failing,
                top_k=5,
            )
            assert hyb.requested_mode == RetrievalMode.HYBRID
            assert hyb.effective_mode == RetrievalMode.LEXICAL
            assert hyb.degraded_to_lexical is True
            assert len(hyb.hits) >= 1
            assert all(h.vector_rank is None and h.lexical_rank is not None for h in hyb.hits)

            with pytest.raises(EmbeddingError, match="query embedding outage"):
                await search_code(
                    session,
                    snapshot_id=snap_1_id,
                    commit_sha=commit_1,
                    query="calculate_invoice_discount",
                    mode=RetrievalMode.VECTOR,
                    embedding_provider=failing,
                    top_k=5,
                )
    finally:
        async with session_factory() as session:
            await session.execute(delete(Repository).where(Repository.id == repo_id))
            await session.commit()


async def test_get_symbol_and_get_references_return_definitions_and_usages(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id, snap_1_id, commit_1, _snap_2_id, _commit_2 = await _seed_and_index(
        session_factory,
        tmp_path / "repo",
    )

    try:
        async with session_factory() as session:
            defs = await get_symbol(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                symbol_name="calculate_invoice_discount",
                file_path="billing_v1/discounts.py",
            )
            assert len(defs) == 1
            d = defs[0]
            assert d.qualified_name == "billing_v1.discounts.calculate_invoice_discount"
            assert d.signature == (
                "def calculate_invoice_discount(subtotal: int, percent: int) -> int:"
            )
            assert d.docstring == "Compute integer discount amount for an invoice."
            assert d.body is not None
            assert "def calculate_invoice_discount" in d.body

            refs = await get_references(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                symbol_name="calculate_invoice_discount",
            )
            ref_kinds = {(r.file_path, r.symbol_kind) for r in refs}
            assert ("billing_v1/billing.py", SymbolKind.IMPORT.value) in ref_kinds
            assert ("billing_v1/billing.py", SymbolKind.CALL.value) in ref_kinds
            call_ref = next(
                r
                for r in refs
                if r.file_path == "billing_v1/billing.py" and r.symbol_kind == SymbolKind.CALL.value
            )
            assert call_ref.enclosing_symbol == "billing_v1.billing.compute_tax"
            assert call_ref.line >= 1
            assert call_ref.context is not None
            assert "calculate_invoice_discount" in call_ref.context
    finally:
        async with session_factory() as session:
            await session.execute(delete(Repository).where(Repository.id == repo_id))
            await session.commit()


async def test_prose_bug_report_lexical_or_and_tsquery_operator_injection(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    session_factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    repo_id, snap_1_id, commit_1, _snap_2_id, _commit_2 = await _seed_and_index(
        session_factory,
        tmp_path / "repo",
    )
    provider = HashEmbeddingProvider()
    prose_query = (
        "Customers are prematurely receiving wrong totals when discount percentage "
        "is applied to an invoice subtotal during nightly reconciliation jobs."
    )

    try:
        async with session_factory() as session:
            lex = await search_code(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                query=prose_query,
                mode=RetrievalMode.LEXICAL,
                top_k=5,
            )
            assert len(lex.hits) >= 1
            assert any("discounts.py" in h.file_path for h in lex.hits)
            assert all(h.lexical_rank is not None for h in lex.hits)

            hyb = await search_code(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                query=prose_query,
                mode=RetrievalMode.HYBRID,
                embedding_provider=provider,
                top_k=5,
            )
            assert len(hyb.hits) >= 1
            assert any(h.vector_rank is not None and h.lexical_rank is not None for h in hyb.hits)

            # Raw tsquery operator injection must execute safely without SQL/syntax errors.
            op_inj = await search_code(
                session,
                snapshot_id=snap_1_id,
                commit_sha=commit_1,
                query="foo & (bar | !baz):* !!!",
                mode=RetrievalMode.LEXICAL,
                top_k=5,
            )
            assert op_inj.effective_mode == RetrievalMode.LEXICAL
    finally:
        async with session_factory() as session:
            await session.execute(delete(Repository).where(Repository.id == repo_id))
            await session.commit()
