"""Offline and live contract tests verifying checked-in reports match EvalsView & /api/evals."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete

from repomedic.core.config import AppSettings, Settings, get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.main import create_app
from repomedic.modules.evals import (
    AblationReport,
    E2EBenchmarkReport,
    EvalRun,
    EvalRunResponse,
    RetrievalMode,
    persist_ablation_eval_runs,
    persist_benchmark_eval_run,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
ABLATION_JSON = REPO_ROOT / "evals" / "reports" / "retrieval_ablation.json"
BENCHMARK_JSON = REPO_ROOT / "evals" / "reports" / "e2e_benchmark.json"


def _load_checked_in_reports() -> tuple[AblationReport, E2EBenchmarkReport]:
    ablation = AblationReport.model_validate(json.loads(ABLATION_JSON.read_text(encoding="utf-8")))
    benchmark = E2EBenchmarkReport.model_validate(
        json.loads(BENCHMARK_JSON.read_text(encoding="utf-8"))
    )
    return ablation, benchmark


def test_checked_in_reports_validate_and_expose_evals_view_keys() -> None:
    ablation, benchmark = _load_checked_in_reports()

    assert len(ablation.summaries) == 3
    assert set(ablation.summaries.keys()) == {
        RetrievalMode.VECTOR,
        RetrievalMode.LEXICAL,
        RetrievalMode.HYBRID,
    }
    assert benchmark.summary.cases_evaluated == 36
    assert benchmark.summary.pass_at_1 == pytest.approx(1.0)
    assert benchmark.summary.patch_success_rate == pytest.approx(1.0)
    assert benchmark.summary.regression_rate == pytest.approx(0.0)

    ablation_metrics = ablation.summaries[RetrievalMode.HYBRID].to_eval_run_metrics(
        ablation.dataset_name,
        execution_note="contract check",
    )
    assert "recall_at_5" in ablation_metrics
    assert "embedding_model" in ablation_metrics
    assert isinstance(ablation_metrics["embedding_model"], str)

    bench_metrics = benchmark.summary.to_eval_run_metrics(
        benchmark.dataset_name,
        execution_note="contract check",
    )
    for key in (
        "pass_at_1",
        "patch_success_rate",
        "regression_rate",
        "median_resolution_seconds",
        "p95_resolution_seconds",
        "avg_tokens_per_issue",
        "avg_cost_usd",
        "embedding_model",
        "execution_mode",
        "llm_model",
    ):
        assert key in bench_metrics, f"Missing EvalsView key {key!r}"


@pytest.mark.integration
@pytest.mark.parametrize("order", ["ablation_then_benchmark", "benchmark_then_ablation"])
async def test_persisted_reports_roundtrip_via_api_in_both_orders(order: str) -> None:
    ablation, benchmark = _load_checked_in_reports()
    dataset_name = f"contract-{uuid.uuid4().hex[:8]}"
    scoped_ablation = ablation.model_copy(update={"dataset_name": dataset_name})
    scoped_benchmark = benchmark.model_copy(update={"dataset_name": dataset_name})

    settings = get_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    created_ids: list[uuid.UUID] = []

    try:
        if order == "ablation_then_benchmark":
            abl_ids = await persist_ablation_eval_runs(session_factory, scoped_ablation)
            created_ids.extend(abl_ids.values())
            bench_id = await persist_benchmark_eval_run(session_factory, scoped_benchmark)
            created_ids.append(bench_id)
        else:
            bench_id = await persist_benchmark_eval_run(session_factory, scoped_benchmark)
            created_ids.append(bench_id)
            abl_ids = await persist_ablation_eval_runs(session_factory, scoped_ablation)
            created_ids.extend(abl_ids.values())

        assert len(created_ids) == 4

        app = create_app(Settings(app=AppSettings(app_env="test")))
        app.state.session_factory = session_factory
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            list_resp = await client.get("/api/evals", params={"dataset_name": dataset_name})
            assert list_resp.status_code == 200
            payload = list_resp.json()
            assert len(payload) == 4
            for item in payload:
                parsed = EvalRunResponse.model_validate(item)
                assert parsed.dataset_name == dataset_name

            single_resp = await client.get(f"/api/evals/{bench_id}")
            assert single_resp.status_code == 200
            bench_parsed = EvalRunResponse.model_validate(single_resp.json())
            assert bench_parsed.metrics["pass_at_1"] == pytest.approx(1.0)
            assert bench_parsed.metrics["execution_mode"] == "deterministic_pipeline_baseline"
            assert bench_parsed.metrics["llm_model"] == "scripted-gold-baseline-v1"

            # Verify hybrid E2E headline selection would find bench_id regardless of insert order.
            hybrid_with_pass = [
                row
                for row in payload
                if row["retrieval_mode"] == "hybrid" and row["metrics"].get("pass_at_1") is not None
            ]
            assert len(hybrid_with_pass) == 1
            assert hybrid_with_pass[0]["id"] == str(bench_id)
    finally:
        if created_ids:
            async with session_factory() as session:
                await session.execute(delete(EvalRun).where(EvalRun.id.in_(created_ids)))
                await session.commit()
        await engine.dispose()
