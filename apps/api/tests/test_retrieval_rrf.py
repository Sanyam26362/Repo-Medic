"""Offline unit tests for RRF fusion math and path prefix sanitization."""

from __future__ import annotations

import math
import uuid
from collections.abc import Sequence
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from repomedic.modules.evals.models import RetrievalMode
from repomedic.modules.indexing import (
    DEFAULT_RRF_K,
    EMBEDDING_DIMENSIONS,
    EmbeddingTaskType,
    RetrievalError,
    SnapshotCommitMismatchError,
    build_lexical_tsquery_expression,
    escape_like,
    fuse_rrf_rankings,
    normalize_path_prefix,
    search_code,
)


def test_fuse_rrf_rankings_exact_math_and_consensus_boost() -> None:
    id_both = uuid.uuid4()
    id_vec_only = uuid.uuid4()
    id_lex_only = uuid.uuid4()

    fused = fuse_rrf_rankings(
        vector_ids=[id_both, id_vec_only],
        lexical_ids=[id_both, id_lex_only],
        k=DEFAULT_RRF_K,
    )

    assert set(fused.keys()) == {id_both, id_vec_only, id_lex_only}
    assert math.isclose(fused[id_both].rrf_score, (1.0 / 61.0) + (1.0 / 61.0), abs_tol=1e-12)
    assert fused[id_both].vector_rank == 1
    assert fused[id_both].lexical_rank == 1

    assert math.isclose(fused[id_vec_only].rrf_score, 1.0 / 62.0, abs_tol=1e-12)
    assert fused[id_vec_only].vector_rank == 2
    assert fused[id_vec_only].lexical_rank is None

    assert math.isclose(fused[id_lex_only].rrf_score, 1.0 / 62.0, abs_tol=1e-12)
    assert fused[id_lex_only].vector_rank is None
    assert fused[id_lex_only].lexical_rank == 2

    # Consensus hit beats single-ranker hits, including a #1-only hit with lower rank elsewhere.
    single_top = uuid.uuid4()
    fused_compare = fuse_rrf_rankings(
        vector_ids=[single_top, id_both],
        lexical_ids=[id_both],
        k=60,
    )
    assert fused_compare[id_both].rrf_score > fused_compare[single_top].rrf_score


def test_fuse_rrf_rankings_disjoint_deduplicates_and_validates_k() -> None:
    id_a = uuid.uuid4()
    id_b = uuid.uuid4()

    fused = fuse_rrf_rankings(
        vector_ids=[id_a, id_a],
        lexical_ids=[id_b],
        k=10,
    )
    assert fused[id_a].vector_rank == 1
    assert fused[id_a].lexical_rank is None
    assert math.isclose(fused[id_a].rrf_score, 1.0 / 11.0, abs_tol=1e-12)
    assert fused[id_b].vector_rank is None
    assert fused[id_b].lexical_rank == 1
    assert math.isclose(fused[id_b].rrf_score, 1.0 / 11.0, abs_tol=1e-12)

    with pytest.raises(ValueError, match="rrf k must be >= 1"):
        fuse_rrf_rankings([id_a], [id_b], k=0)
    with pytest.raises(ValueError, match="rrf k must be >= 1"):
        fuse_rrf_rankings([id_a], [id_b], k=-5)


def test_normalize_path_prefix_and_escape_like() -> None:
    assert normalize_path_prefix("src/billing_v1/") == "src/billing_v1/"
    assert normalize_path_prefix("./src\\billing_v1/tax.py") == "src/billing_v1/tax.py"
    assert escape_like("src/a_b%c\\d.py") == r"src/a\_b\%c\\d.py"


@pytest.mark.parametrize(
    "bad_prefix",
    [
        "",
        "   ",
        "./",
        "../escape",
        "src/../../escape",
        "/abs/path",
        "\\abs\\path",
        "src/mod\x00.py",
    ],
)
def test_normalize_path_prefix_rejects_unsafe_values(bad_prefix: str) -> None:
    with pytest.raises(RetrievalError):
        normalize_path_prefix(bad_prefix)


async def test_search_code_embeds_query_before_opening_db_transaction() -> None:
    events: list[str] = []

    class _FakeSession:
        def __init__(self) -> None:
            self._in_tx = False

        def in_transaction(self) -> bool:
            return self._in_tx

        async def scalar(self, _stmt: object) -> object:
            self._in_tx = True
            events.append("db_scalar")
            return None

        async def execute(self, _stmt: object) -> object:
            self._in_tx = True
            events.append("db_execute")
            return None

    fake_session = _FakeSession()

    class _OrderCheckingEmbedder:
        @property
        def model_name(self) -> str:
            return "order-check-embedder"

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
            assert fake_session.in_transaction() is False
            events.append("embed_texts")
            vec = [0.0] * EMBEDDING_DIMENSIONS
            vec[0] = 1.0
            return [vec]

    with pytest.raises(SnapshotCommitMismatchError):
        await search_code(
            cast(AsyncSession, fake_session),
            snapshot_id=uuid.uuid4(),
            commit_sha="a" * 40,
            query="find invoice discount",
            mode=RetrievalMode.HYBRID,
            embedding_provider=_OrderCheckingEmbedder(),
        )

    assert events == ["embed_texts", "db_scalar"]


def test_build_lexical_tsquery_expression_splitting_sanitization_and_cap() -> None:
    # snake_case, camelCase, acronyms, stopwords, 1-char tokens, and deduplication.
    expr = build_lexical_tsquery_expression(
        "The computeTaxAmount and compute_tax_amount for x in HTTPServerResponse"
    )
    assert expr == "compute | tax | amount | http | server | response"

    # tsquery operators and punctuation can never survive into output.
    injected = build_lexical_tsquery_expression("foo & (bar | !baz):* 'qux' -- alpha; beta/gamma")
    assert injected == "foo | bar | baz | qux | alpha | beta | gamma"
    for bad in ("&", "!", "(", ")", ":", "*", "'", ";", "/"):
        assert bad not in injected

    # Pure punctuation / stopwords / single chars return None.
    assert build_lexical_tsquery_expression("!!! && || () :* ???") is None
    assert build_lexical_tsquery_expression("the and of to in a x") is None
    assert build_lexical_tsquery_expression("   ") is None

    # Enforces max_terms cap preserving first-seen order.
    many = " ".join(f"term{i:02d}" for i in range(50))
    capped = build_lexical_tsquery_expression(many, max_terms=5)
    assert capped == "term00 | term01 | term02 | term03 | term04"

    with pytest.raises(ValueError, match="max_terms must be >= 1"):
        build_lexical_tsquery_expression("invoice", max_terms=0)
