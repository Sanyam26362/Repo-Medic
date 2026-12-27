"""Offline unit tests for Phase 8.2 retrieval ablation scoring, aggregation, and formatting."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.modules.evals import (
    AblationReport,
    BenchmarkCase,
    BenchmarkDataset,
    RetrievalMode,
    aggregate_mode_metrics,
    build_retrieval_query,
    percentile,
    render_ablation_markdown,
    run_retrieval_ablation,
    score_case_retrieval,
)
from repomedic.modules.indexing.embeddings import HashEmbeddingProvider
from repomedic.modules.indexing.retrieval import CodeSearchHit, SearchCodeResponse


def _make_case(
    case_id: str = "ledgerflow-case-1",
    *,
    pkg: str = "ledgerflow",
    gt_files: list[str] | None = None,
    gt_symbols: list[str] | None = None,
) -> BenchmarkCase:
    return BenchmarkCase(
        case_id=case_id,
        source="curated",
        repo_slug=f"repomedic-evals/{pkg}",
        commit_sha="a" * 40,
        issue_number=1,
        issue_title="Sales tax inflated on exempt line items",
        issue_body="Invoices containing exempt services compute an inflated tax value.",
        category="logic",
        ground_truth_files=gt_files or ["src/ledgerflow/totals.py"],
        ground_truth_symbols=gt_symbols or ["compute_tax_amount"],
        fail_to_pass_tests=["tests/test_repro_tax.py"],
        pass_to_pass_tests=["tests/test_totals.py"],
        gold_patch="--- a/src/ledgerflow/totals.py\n+++ b/src/ledgerflow/totals.py\n",
        metadata={"package_name": pkg},
    )


def _make_hit(
    file_path: str,
    symbol_name: str | None = None,
    qualified_name: str | None = None,
) -> CodeSearchHit:
    return CodeSearchHit(
        chunk_id=uuid.uuid4(),
        file_path=file_path,
        chunk_kind="function",
        start_line=1,
        end_line=10,
        symbol_name=symbol_name,
        qualified_name=qualified_name,
        snippet="def example(): pass",
        rrf_score=0.016,
        vector_rank=1,
        lexical_rank=1,
        vector_distance=0.1,
        lexical_score=0.5,
    )


def _make_response(
    hits: list[CodeSearchHit],
    *,
    requested: RetrievalMode = RetrievalMode.HYBRID,
    effective: RetrievalMode = RetrievalMode.HYBRID,
    degraded: bool = False,
) -> SearchCodeResponse:
    return SearchCodeResponse(
        snapshot_id=uuid.uuid4(),
        commit_sha="a" * 40,
        requested_mode=requested,
        effective_mode=effective,
        degraded_to_lexical=degraded,
        hits=hits,
    )


def test_build_retrieval_query_never_leaks_ground_truth() -> None:
    case = _make_case(
        gt_files=["src/secret_dir/hidden_target_file.py"],
        gt_symbols=["_very_specific_hidden_fn"],
    )
    query = build_retrieval_query(case)
    assert case.issue_title in query
    assert case.issue_body in query
    assert "hidden_target_file.py" not in query
    assert "_very_specific_hidden_fn" not in query
    assert "--- a/" not in query


def test_score_case_retrieval_ranks_and_cutoff() -> None:
    case = _make_case()

    # Rank-1 file + exact symbol hit.
    r1 = score_case_retrieval(
        case,
        _make_response([_make_hit("src/ledgerflow/totals.py", "compute_tax_amount")]),
        latency_ms=12.5,
    )
    assert r1.file_hit_rank == 1
    assert r1.symbol_hit_rank == 1
    assert r1.file_recall_at_1 == 1.0
    assert r1.file_recall_at_5 == 1.0
    assert r1.symbol_recall_at_5 == 1.0
    assert r1.reciprocal_rank == 1.0

    # Rank-3 file hit + qualified suffix symbol match.
    r3 = score_case_retrieval(
        case,
        _make_response(
            [
                _make_hit("src/ledgerflow/errors.py", "BillingError"),
                _make_hit("src/ledgerflow/models.py", "Invoice"),
                _make_hit(
                    "src/ledgerflow/totals.py",
                    None,
                    "ledgerflow.totals.compute_tax_amount",
                ),
            ]
        ),
        latency_ms=20.0,
    )
    assert r3.file_hit_rank == 3
    assert r3.symbol_hit_rank == 3
    assert r3.file_recall_at_1 == 0.0
    assert r3.file_recall_at_5 == 1.0
    assert r3.symbol_recall_at_5 == 1.0
    assert r3.reciprocal_rank == pytest.approx(1.0 / 3.0, abs=1e-5)

    # Hit at rank 6 is beyond top_k=5 and must count as a miss.
    miss_hits = [_make_hit(f"src/ledgerflow/other_{i}.py", f"fn_{i}") for i in range(5)]
    miss_hits.append(_make_hit("src/ledgerflow/totals.py", "compute_tax_amount"))
    r_miss = score_case_retrieval(case, _make_response(miss_hits), latency_ms=5.0, top_k=5)
    assert r_miss.file_hit_rank is None
    assert r_miss.symbol_hit_rank is None
    assert r_miss.file_recall_at_5 == 0.0
    assert r_miss.symbol_recall_at_5 == 0.0
    assert r_miss.reciprocal_rank == 0.0

    # Empty hits.
    r_empty = score_case_retrieval(case, _make_response([]), latency_ms=1.0)
    assert r_empty.file_hit_rank is None
    assert r_empty.retrieved_files == []
    assert r_empty.reciprocal_rank == 0.0


def test_percentile_aggregation_eval_run_metrics_and_markdown() -> None:
    assert percentile([], 50.0) == 0.0
    assert percentile([7.0], 95.0) == 7.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 50.0) == pytest.approx(25.0)
    assert percentile([10.0, 20.0, 30.0, 40.0], 95.0) == pytest.approx(38.5)
    with pytest.raises(ValueError, match="pct must be between 0 and 100"):
        percentile([1.0], 101.0)

    c1 = _make_case("pkg-a-1", pkg="pkg_a")
    c2 = _make_case("pkg-b-1", pkg="pkg_b", gt_files=["src/pkg_b/mod.py"], gt_symbols=["fn_b"])
    res_1 = score_case_retrieval(
        c1,
        _make_response(
            [_make_hit("src/ledgerflow/totals.py", "compute_tax_amount")],
            requested=RetrievalMode.HYBRID,
            effective=RetrievalMode.LEXICAL,
            degraded=True,
        ),
        latency_ms=10.0,
    )
    res_2 = score_case_retrieval(
        c2,
        _make_response([_make_hit("src/pkg_b/distractor.py", "other")]),
        latency_ms=30.0,
    )

    summary = aggregate_mode_metrics(
        retrieval_mode=RetrievalMode.HYBRID,
        results=[res_1, res_2],
        embedding_model="hash-embedding-v1",
        rrf_k=60,
        top_k=5,
    )
    assert summary.cases_evaluated == 2
    assert summary.recall_at_1 == 0.5
    assert summary.recall_at_5 == 0.5
    assert summary.symbol_recall_at_5 == 0.5
    assert summary.mrr_at_5 == 0.5
    assert summary.file_hits_at_5 == 1
    assert summary.symbol_hits_at_5 == 1
    assert summary.degraded_cases == 1
    assert summary.median_latency_ms == 20.0
    assert summary.p95_latency_ms == 29.0
    assert summary.by_package["pkg_a"]["recall_at_5"] == 1.0
    assert summary.by_package["pkg_b"]["recall_at_5"] == 0.0

    metrics = summary.to_eval_run_metrics("test-ds", execution_note="unit test")
    for key in (
        "recall_at_5",
        "recall_at_1",
        "symbol_recall_at_5",
        "mrr_at_5",
        "file_hits_at_5",
        "symbol_hits_at_5",
        "cases_evaluated",
        "degraded_cases",
        "median_latency_ms",
        "p95_latency_ms",
        "by_package",
        "embedding_model",
        "rrf_k",
        "top_k",
        "dataset_name",
        "execution_note",
    ):
        assert key in metrics

    now = datetime(2026, 12, 27, 0, 0, tzinfo=UTC)
    report = AblationReport(
        dataset_name="test-ds",
        embedding_model="hash-embedding-v1",
        rrf_k=60,
        top_k=5,
        started_at=now,
        completed_at=now,
        summaries={
            RetrievalMode.VECTOR: summary.model_copy(
                update={"retrieval_mode": RetrievalMode.VECTOR, "degraded_cases": 0}
            ),
            RetrievalMode.LEXICAL: summary.model_copy(
                update={"retrieval_mode": RetrievalMode.LEXICAL, "degraded_cases": 0}
            ),
            RetrievalMode.HYBRID: summary,
        },
        per_case={
            RetrievalMode.VECTOR: [res_1, res_2],
            RetrievalMode.LEXICAL: [res_1, res_2],
            RetrievalMode.HYBRID: [res_1, res_2],
        },
    )
    md = render_ablation_markdown(report)
    assert "`vector`" in md
    assert "`lexical`" in md
    assert "`hybrid`" in md
    assert "hash-embedding-v1" in md
    assert "pkg_a" in md
    assert "pkg_b" in md


async def test_ablation_validation_errors() -> None:
    with pytest.raises(ValueError, match="empty results"):
        aggregate_mode_metrics(
            retrieval_mode=RetrievalMode.HYBRID,
            results=[],
            embedding_model="hash-embedding-v1",
        )

    case = _make_case()
    ds = BenchmarkDataset(dataset_name="d", description="d", cases=[case])

    async def _unused_sf() -> None:
        raise AssertionError("session_factory must not be called on invalid args")

    unused_sf = cast(async_sessionmaker[AsyncSession], _unused_sf)

    with pytest.raises(ValueError, match="top_k"):
        await run_retrieval_ablation(
            session_factory=unused_sf,
            dataset=ds,
            embedding_provider=HashEmbeddingProvider(),
            top_k=0,
        )

    with pytest.raises(ValueError, match="rrf_k"):
        await run_retrieval_ablation(
            session_factory=unused_sf,
            dataset=ds,
            embedding_provider=HashEmbeddingProvider(),
            rrf_k=0,
        )

    remote_case = case.model_copy(
        update={
            "source": "swebench_lite",
            "repo_url": "https://github.com/org/repo.git",
        }
    )
    remote_ds = BenchmarkDataset(dataset_name="r", description="r", cases=[remote_case])
    with pytest.raises(ValueError, match="custom repo_resolver is required"):
        await run_retrieval_ablation(
            session_factory=unused_sf,
            dataset=remote_ds,
            embedding_provider=HashEmbeddingProvider(),
            repo_resolver=None,
        )
