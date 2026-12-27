"""Offline unit tests for Phase 8.3 E2E benchmark metrics, provenance, and validation."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.modules.agent.sandbox_adapter import MockSandboxAdapter
from repomedic.modules.evals import (
    BenchmarkCase,
    BenchmarkDataset,
    CaseBenchmarkResult,
    E2EBenchmarkReport,
    RetrievalMode,
    StageUsageSummary,
    aggregate_e2e_metrics,
    render_e2e_benchmark_markdown,
    run_e2e_benchmark,
)
from repomedic.modules.evals.benchmark import _classify_patch_outcome
from repomedic.modules.indexing.embeddings import HashEmbeddingProvider
from repomedic.modules.runs.models import RunState


def _case_result(
    case_id: str,
    *,
    pkg: str,
    state: RunState,
    passed: bool,
    patched: bool,
    regression: bool,
    duration: float,
    diag_tok: int,
    diag_cost: str,
    patch_tok: int,
    patch_cost: str,
) -> CaseBenchmarkResult:
    total_tok = diag_tok + patch_tok
    total_cost = Decimal(diag_cost) + Decimal(patch_cost)
    return CaseBenchmarkResult(
        case_id=case_id,
        package_name=pkg,
        commit_sha="a" * 40,
        final_state=state,
        passed_at_1=passed,
        patch_static_valid=patched,
        fail_to_pass_passed=passed,
        pass_to_pass_passed=patched and not regression,
        introduced_regression=regression,
        steps_used=3,
        tokens_used=total_tok,
        cost_usd=total_cost,
        duration_seconds=duration,
        stage_usage={
            "diagnosing": StageUsageSummary(tokens=diag_tok, cost_usd=Decimal(diag_cost)),
            "patching": StageUsageSummary(tokens=patch_tok, cost_usd=Decimal(patch_cost)),
            "verifying": StageUsageSummary(tokens=0, cost_usd=Decimal("0")),
        },
        termination_reason="test",
    )


def test_aggregate_e2e_metrics_exact_formulas_and_eval_run_keys() -> None:
    results = [
        _case_result(
            "c1",
            pkg="ledgerflow",
            state=RunState.VERIFYING,
            passed=True,
            patched=True,
            regression=False,
            duration=10.0,
            diag_tok=100,
            diag_cost="0.0010",
            patch_tok=50,
            patch_cost="0.0020",
        ),
        _case_result(
            "c2",
            pkg="ledgerflow",
            state=RunState.VERIFYING,
            passed=False,
            patched=True,
            regression=True,
            duration=20.0,
            diag_tok=200,
            diag_cost="0.0030",
            patch_tok=100,
            patch_cost="0.0040",
        ),
        _case_result(
            "c3",
            pkg="cronpulse",
            state=RunState.LOW_CONFIDENCE,
            passed=False,
            patched=False,
            regression=False,
            duration=30.0,
            diag_tok=300,
            diag_cost="0.0050",
            patch_tok=0,
            patch_cost="0.0000",
        ),
    ]
    summary = aggregate_e2e_metrics(
        results,
        execution_mode="deterministic_pipeline_baseline",
        retrieval_mode=RetrievalMode.HYBRID,
        llm_provider="deterministic",
        llm_model="scripted-gold-baseline-v1",
        embedding_model="hash-embedding-v1",
    )
    assert summary.cases_evaluated == 3
    assert summary.passed_count == 1
    assert summary.patched_count == 2
    assert summary.regression_count == 1
    assert summary.pass_at_1 == pytest.approx(1.0 / 3.0, abs=1e-6)
    assert summary.patch_success_rate == pytest.approx(2.0 / 3.0, abs=1e-6)
    assert summary.regression_rate == pytest.approx(0.5, abs=1e-6)
    assert summary.median_resolution_seconds == pytest.approx(20.0)
    assert summary.p95_resolution_seconds == pytest.approx(29.0)
    assert summary.total_tokens == 750
    assert summary.avg_tokens_per_issue == pytest.approx(250.0)
    assert summary.total_cost_usd == Decimal("0.015000")
    assert summary.avg_cost_usd == Decimal("0.005000")
    assert summary.stage_avg_tokens["diagnosing"] == pytest.approx(200.0)
    assert summary.stage_avg_tokens["patching"] == pytest.approx(50.0)
    assert summary.stage_avg_cost_usd["diagnosing"] == Decimal("0.003000")
    assert summary.stage_avg_cost_usd["patching"] == Decimal("0.002000")
    assert summary.state_counts == {"LOW_CONFIDENCE": 1, "VERIFYING": 2}
    assert summary.by_package["ledgerflow"]["regression_rate"] == pytest.approx(0.5)
    assert summary.by_package["cronpulse"]["regression_rate"] == pytest.approx(0.0)

    metrics = summary.to_eval_run_metrics("ds-test", execution_note="note")
    for key in (
        "pass_at_1",
        "patch_success_rate",
        "regression_rate",
        "median_resolution_seconds",
        "p95_resolution_seconds",
        "avg_tokens_per_issue",
        "avg_cost_usd",
        "total_tokens",
        "total_cost_usd",
        "cases_evaluated",
        "passed_count",
        "patched_count",
        "regression_count",
        "stage_avg_tokens",
        "stage_avg_cost_usd",
        "state_counts",
        "by_package",
        "execution_mode",
        "llm_provider",
        "llm_model",
        "embedding_model",
        "dataset_name",
        "execution_note",
    ):
        assert key in metrics
    assert isinstance(metrics["avg_cost_usd"], float)

    now = datetime(2026, 12, 27, 0, 0, tzinfo=UTC)
    report_det = E2EBenchmarkReport(
        dataset_name="ds-test",
        execution_mode="deterministic_pipeline_baseline",
        retrieval_mode=RetrievalMode.HYBRID,
        llm_provider="deterministic",
        llm_model="scripted-gold-baseline-v1",
        embedding_model="hash-embedding-v1",
        started_at=now,
        completed_at=now,
        summary=summary,
        per_case=results,
    )
    md_det = render_e2e_benchmark_markdown(report_det)
    assert "deterministic_pipeline_baseline" in md_det
    assert "NOT" in md_det
    assert "`diagnosing`" in md_det
    assert "`patching`" in md_det
    assert "ledgerflow" in md_det

    live_summary = summary.model_copy(
        update={
            "execution_mode": "live_llm",
            "llm_provider": "gemini",
            "llm_model": "gemini-2.5-flash",
        }
    )
    report_live = report_det.model_copy(
        update={
            "execution_mode": "live_llm",
            "llm_provider": "gemini",
            "llm_model": "gemini-2.5-flash",
            "summary": live_summary,
        }
    )
    md_live = render_e2e_benchmark_markdown(report_live)
    assert "Provenance Notice (`live_llm`)" in md_live
    assert "gemini-2.5-flash" in md_live


async def test_benchmark_zero_patched_and_validation_errors() -> None:
    unpatched = _case_result(
        "c-none",
        pkg="textkit",
        state=RunState.LOW_CONFIDENCE,
        passed=False,
        patched=False,
        regression=False,
        duration=2.0,
        diag_tok=50,
        diag_cost="0.0005",
        patch_tok=0,
        patch_cost="0.0000",
    )
    summary = aggregate_e2e_metrics(
        [unpatched],
        execution_mode="live_llm",
        retrieval_mode=RetrievalMode.HYBRID,
        llm_provider="gemini",
        llm_model="gemini-2.5-flash",
        embedding_model="gemini-embedding-001",
    )
    assert summary.patched_count == 0
    assert summary.regression_rate == 0.0

    with pytest.raises(ValueError, match="empty results"):
        aggregate_e2e_metrics(
            [],
            execution_mode="live_llm",
            retrieval_mode=RetrievalMode.HYBRID,
            llm_provider="gemini",
            llm_model="gemini-2.5-flash",
            embedding_model="hash-embedding-v1",
        )

    case = BenchmarkCase(
        case_id="remote-1",
        source="swebench_lite",
        repo_slug="org/repo",
        repo_url="https://github.com/org/repo.git",
        commit_sha="a" * 40,
        issue_number=1,
        issue_title="Bug",
        issue_body="Details",
        category="logic",
        ground_truth_files=["src/a.py"],
        ground_truth_symbols=["fn"],
        fail_to_pass_tests=["tests/test_a.py"],
    )
    ds = BenchmarkDataset(dataset_name="r", description="r", cases=[case])

    async def _unused_sf() -> None:
        raise AssertionError("session_factory must not be called")

    unused_sf = cast(async_sessionmaker[AsyncSession], _unused_sf)
    with pytest.raises(ValueError, match="llm_provider_factory is required"):
        await run_e2e_benchmark(
            session_factory=unused_sf,
            dataset=ds,
            sandbox_adapter=MockSandboxAdapter(),
            embedding_provider=HashEmbeddingProvider(),
            execution_mode="live_llm",
            llm_provider_factory=None,
        )

    with pytest.raises(ValueError, match="custom repo_resolver is required"):
        await run_e2e_benchmark(
            session_factory=unused_sf,
            dataset=ds,
            sandbox_adapter=MockSandboxAdapter(),
            embedding_provider=HashEmbeddingProvider(),
            execution_mode="deterministic_pipeline_baseline",
            repo_resolver=None,
        )


def test_classify_patch_outcome_handles_nullable_p2p_accurately() -> None:
    # None (unexecuted) must NOT be misclassified as a Pass-to-Pass regression.
    assert _classify_patch_outcome(True, True, None) == (True, False, False)
    assert _classify_patch_outcome(True, None, None) == (False, False, False)
    # Explicit False on a statically valid patch IS a regression.
    assert _classify_patch_outcome(True, True, False) == (True, False, True)
    # Static-invalid patch never counts as a regression.
    assert _classify_patch_outcome(False, False, False) == (False, False, False)
    # Passing patch.
    assert _classify_patch_outcome(True, True, True) == (True, True, False)
