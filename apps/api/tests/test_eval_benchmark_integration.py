"""Live PostgreSQL 16 + Docker sandbox integration tests for Phase 8.3 E2E benchmark."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

import docker
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from sqlalchemy import delete, func, select

from repomedic.core.config import AppSettings, SandboxSettings, Settings, get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.main import create_app
from repomedic.modules.agent.llm import (
    LLMMessage,
    LLMProvider,
    LLMResponse,
    LLMToolCall,
    LLMUsage,
)
from repomedic.modules.agent.registry import ToolDefinition
from repomedic.modules.evals import (
    BenchmarkCase,
    BenchmarkDataset,
    EvalRun,
    build_deterministic_case_llm,
    filter_benchmark_cases,
    load_benchmark_dataset,
    persist_benchmark_eval_run,
    run_e2e_benchmark,
)
from repomedic.modules.indexing.embeddings import HashEmbeddingProvider
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Patch, Run, RunState
from repomedic.modules.sandbox import DockerSandboxAdapter

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
CURATED_MANIFEST = REPO_ROOT / "evals" / "datasets" / "curated_python_36.json"
CASE_PASS = "ledgerflow-discount-divisor"
CASE_REGRESS = "ledgerflow-subtotal-missing-qty"
CASE_LOW_CONF = "textkit-slug-keeps-trailing-hyphen"

_REGRESSING_TOTALS_DIFF = (
    "--- a/src/ledgerflow/totals.py\n"
    "+++ b/src/ledgerflow/totals.py\n"
    "@@ -11,10 +11,10 @@\n"
    " \n"
    " def compute_subtotal(invoice: Invoice) -> Decimal:\n"
    '     """Return the pre-tax subtotal rounded to cents."""\n'
    '     total = Decimal("0.00")\n'
    "     for item in invoice.items:\n"
    "         if item.quantity < 0:\n"
    '             raise BillingError("quantity must be non-negative")\n'
    "-        total += item.unit_price\n"
    "+        total += item.unit_price * item.quantity + Decimal(\"1.00\")\n"
    "     return total.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)\n"
)


def _assert_no_leaked_sandbox_containers() -> None:
    client = docker.from_env()
    try:
        remaining = client.containers.list(all=True, filters={"label": "repomedic.sandbox=true"})
        assert remaining == [], f"Leaked sandbox containers: {[c.id for c in remaining]}"
    finally:
        client.close()


class _RegressingPatchLLM:
    def __init__(self, case: BenchmarkCase, run_id: uuid.UUID) -> None:
        self._case = case
        self._run_id = run_id
        self._turn = 0

    @property
    def provider_name(self) -> str:
        return "test-scripted"

    @property
    def model_name(self) -> str:
        return "test-mixed-v1"

    async def complete(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition] = (),
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int = 4096,
    ) -> LLMResponse:
        _ = (messages, tools, response_schema, temperature, max_output_tokens)
        self._turn += 1
        usage = LLMUsage(
            input_tokens=100,
            output_tokens=40,
            total_tokens=140,
            cost_usd=Decimal("0.0005"),
        )
        if self._turn == 1:
            assessment = {
                "root_cause": "Subtotal calculation defect.",
                "evidence_refs": [
                    {
                        "file_path": self._case.ground_truth_files[0],
                        "start_line": 1,
                        "end_line": 10,
                        "symbol_name": self._case.ground_truth_symbols[0],
                        "rationale": "Defect in compute_subtotal.",
                    }
                ],
                "affected_files": list(self._case.ground_truth_files),
                "confidence_score": 0.90,
                "reproduction_plan": "Run pytest on subtotal repro and regression suite.",
            }
            return LLMResponse(
                provider=self.provider_name,
                model=self.model_name,
                content=json.dumps(assessment),
                usage=usage,
                finish_reason="stop",
                latency_ms=1,
            )
        if self._turn == 2:
            assert self._case.repro_test_patch is not None
            repro_file = self._case.fail_to_pass_tests[0].partition("::")[0]
            return LLMResponse(
                provider=self.provider_name,
                model=self.model_name,
                content="",
                tool_calls=(
                    LLMToolCall(
                        id="reg-1",
                        name="apply_patch",
                        arguments={
                            "run_id": str(self._run_id),
                            "commit_sha": self._case.commit_sha,
                            "unified_diff": self._case.repro_test_patch,
                            "target_files": [repro_file],
                            "rationale": "Add repro test.",
                        },
                    ),
                    LLMToolCall(
                        id="reg-2",
                        name="apply_patch",
                        arguments={
                            "run_id": str(self._run_id),
                            "commit_sha": self._case.commit_sha,
                            "unified_diff": _REGRESSING_TOTALS_DIFF,
                            "target_files": list(self._case.ground_truth_files),
                            "rationale": "Deliberately regressing patch for benchmark test.",
                        },
                    ),
                ),
                usage=usage,
                finish_reason="tool_calls",
                latency_ms=1,
            )
        return LLMResponse(
            provider=self.provider_name,
            model=self.model_name,
            content="Done.",
            usage=usage,
            finish_reason="stop",
            latency_ms=1,
        )


class _LowConfidenceLLM:
    def __init__(self, case: BenchmarkCase) -> None:
        self._case = case

    @property
    def provider_name(self) -> str:
        return "test-scripted"

    @property
    def model_name(self) -> str:
        return "test-mixed-v1"

    async def complete(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition] = (),
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int = 4096,
    ) -> LLMResponse:
        _ = (messages, tools, response_schema, temperature, max_output_tokens)
        assessment = {
            "root_cause": "Uncertain root cause.",
            "evidence_refs": [
                {
                    "file_path": self._case.ground_truth_files[0],
                    "start_line": 1,
                    "end_line": 5,
                    "symbol_name": self._case.ground_truth_symbols[0],
                    "rationale": "Low confidence guess.",
                }
            ],
            "affected_files": list(self._case.ground_truth_files),
            "confidence_score": 0.25,
            "reproduction_plan": "Unclear.",
        }
        return LLMResponse(
            provider=self.provider_name,
            model=self.model_name,
            content=json.dumps(assessment),
            usage=LLMUsage(
                input_tokens=90,
                output_tokens=30,
                total_tokens=120,
                cost_usd=Decimal("0.0004"),
            ),
            finish_reason="stop",
            latency_ms=1,
        )


async def test_run_e2e_benchmark_mixed_outcomes_persist_and_cleanup() -> None:
    full = load_benchmark_dataset(CURATED_MANIFEST)
    subset = filter_benchmark_cases(full, case_ids=(CASE_PASS, CASE_REGRESS, CASE_LOW_CONF))
    assert len(subset) == 3
    dataset_name = f"bench-int-{uuid.uuid4().hex[:8]}"
    dataset = BenchmarkDataset(
        dataset_name=dataset_name,
        description="3-case mixed-outcome live Docker integration test.",
        cases=subset,
    )

    def _factory(
        case: BenchmarkCase,
        run_id: uuid.UUID,
        snapshot_id: uuid.UUID,
    ) -> LLMProvider:
        if case.case_id == CASE_PASS:
            return build_deterministic_case_llm(
                case,
                run_id=run_id,
                snapshot_id=snapshot_id,
                model_name="test-mixed-v1",
            )
        if case.case_id == CASE_REGRESS:
            return _RegressingPatchLLM(case, run_id)
        return _LowConfidenceLLM(case)

    settings = get_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    sandbox = DockerSandboxAdapter(settings=SandboxSettings(timeout_seconds=30))
    persisted_eval_id: uuid.UUID | None = None

    try:
        async with session_factory() as session:
            repos_before = int(await session.scalar(select(func.count(Repository.id))) or 0)
            runs_before = int(await session.scalar(select(func.count(Run.id))) or 0)
            patches_before = int(await session.scalar(select(func.count(Patch.id))) or 0)

        report = await run_e2e_benchmark(
            session_factory=session_factory,
            dataset=dataset,
            sandbox_adapter=sandbox,
            embedding_provider=HashEmbeddingProvider(),
            execution_mode="deterministic_pipeline_baseline",
            llm_provider_factory=_factory,
            keep_runs=False,
        )

        by_id = {r.case_id: r for r in report.per_case}
        assert by_id[CASE_PASS].passed_at_1 is True
        assert by_id[CASE_PASS].final_state is RunState.VERIFYING
        assert by_id[CASE_PASS].patch_static_valid is True
        assert by_id[CASE_PASS].introduced_regression is False

        assert by_id[CASE_REGRESS].patch_static_valid is True
        assert by_id[CASE_REGRESS].passed_at_1 is False
        assert by_id[CASE_REGRESS].introduced_regression is True

        assert by_id[CASE_LOW_CONF].final_state is RunState.LOW_CONFIDENCE
        assert by_id[CASE_LOW_CONF].patch_static_valid is False
        assert by_id[CASE_LOW_CONF].passed_at_1 is False
        assert by_id[CASE_LOW_CONF].introduced_regression is False

        s = report.summary
        assert s.cases_evaluated == 3
        assert s.pass_at_1 == pytest.approx(1.0 / 3.0, abs=1e-5)
        assert s.patch_success_rate == pytest.approx(2.0 / 3.0, abs=1e-5)
        assert s.regression_rate == pytest.approx(0.5, abs=1e-5)
        assert s.stage_avg_tokens["diagnosing"] > 0
        assert s.stage_avg_tokens["patching"] > 0

        async with session_factory() as session:
            assert int(await session.scalar(select(func.count(Repository.id))) or 0) == repos_before
            assert int(await session.scalar(select(func.count(Run.id))) or 0) == runs_before
            assert int(await session.scalar(select(func.count(Patch.id))) or 0) == patches_before

        persisted_eval_id = await persist_benchmark_eval_run(session_factory, report)
        app = create_app(Settings(app=AppSettings(app_env="test")))
        app.state.session_factory = session_factory
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/evals", params={"dataset_name": dataset_name})
        assert resp.status_code == 200
        rows = resp.json()
        assert len(rows) == 1
        assert rows[0]["metrics"]["pass_at_1"] == pytest.approx(1.0 / 3.0, abs=1e-5)
        assert rows[0]["metrics"]["regression_rate"] == pytest.approx(0.5, abs=1e-5)
        _assert_no_leaked_sandbox_containers()
    finally:
        sandbox.close()
        if persisted_eval_id is not None:
            async with session_factory() as session:
                await session.execute(delete(EvalRun).where(EvalRun.id == persisted_eval_id))
                await session.commit()
        await engine.dispose()
