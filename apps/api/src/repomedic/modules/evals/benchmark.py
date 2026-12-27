"""End-to-end resolution benchmark runner (Pass@1, regression rate, latency, and cost)."""

from __future__ import annotations

import json
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.modules.evals.ablation import build_retrieval_query, percentile
from repomedic.modules.evals.curated_suite import materialize_curated_case_repo
from repomedic.modules.evals.dataset import BenchmarkCase, BenchmarkDataset
from repomedic.modules.evals.models import EvalRun, RetrievalMode
from repomedic.modules.indexing.snapshot_store import validate_commit_sha
from repomedic.modules.issues.models import Issue, IssueState
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Patch, Run, RunState, RunStep

if TYPE_CHECKING:
    from repomedic.modules.agent.confidence import ConfidenceGateConfig
    from repomedic.modules.agent.guardrails import GuardrailConfig
    from repomedic.modules.agent.llm import LLMMessage, LLMProvider, LLMResponse
    from repomedic.modules.agent.registry import ToolDefinition
    from repomedic.modules.agent.sandbox_adapter import SandboxAdapter
    from repomedic.modules.indexing.embeddings import EmbeddingProvider

BenchmarkExecutionMode = Literal["deterministic_pipeline_baseline", "live_llm"]

_STAGE_KEYS: tuple[str, ...] = ("diagnosing", "patching", "verifying")
_METRIC_COST_QUANTUM: Decimal = Decimal("0.000001")
_ZERO_COST: Decimal = Decimal("0.000000")


def _q_cost(value: Decimal) -> Decimal:
    return value.quantize(_METRIC_COST_QUANTUM, rounding=ROUND_HALF_UP)


class StageUsageSummary(BaseModel):
    """Aggregated token and Decimal USD cost for one agent lifecycle stage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens: int = Field(ge=0)
    cost_usd: Decimal = Field(ge=Decimal("0"))


class CaseBenchmarkResult(BaseModel):
    """End-to-end execution outcome for one benchmark case."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    package_name: str | None = None
    commit_sha: str
    final_state: RunState
    passed_at_1: bool
    patch_static_valid: bool
    fail_to_pass_passed: bool
    pass_to_pass_passed: bool
    introduced_regression: bool
    steps_used: int = Field(ge=0)
    tokens_used: int = Field(ge=0)
    cost_usd: Decimal = Field(ge=Decimal("0"))
    duration_seconds: float = Field(ge=0.0)
    stage_usage: dict[str, StageUsageSummary]
    termination_reason: str


class E2EBenchmarkSummary(BaseModel):
    """Aggregated SPEC.md §7 end-to-end benchmark metrics."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cases_evaluated: int = Field(ge=1)
    passed_count: int = Field(ge=0)
    patched_count: int = Field(ge=0)
    regression_count: int = Field(ge=0)
    pass_at_1: float = Field(ge=0.0, le=1.0)
    patch_success_rate: float = Field(ge=0.0, le=1.0)
    regression_rate: float = Field(ge=0.0, le=1.0)
    median_resolution_seconds: float = Field(ge=0.0)
    p95_resolution_seconds: float = Field(ge=0.0)
    total_tokens: int = Field(ge=0)
    avg_tokens_per_issue: float = Field(ge=0.0)
    total_cost_usd: Decimal = Field(ge=Decimal("0"))
    avg_cost_usd: Decimal = Field(ge=Decimal("0"))
    stage_avg_tokens: dict[str, float]
    stage_avg_cost_usd: dict[str, Decimal]
    state_counts: dict[str, int]
    by_package: dict[str, dict[str, float]]
    execution_mode: BenchmarkExecutionMode
    retrieval_mode: RetrievalMode
    llm_provider: str
    llm_model: str
    embedding_model: str

    def to_eval_run_metrics(
        self,
        dataset_name: str,
        *,
        execution_note: str,
    ) -> dict[str, object]:
        """Serialize into JSONB-safe dict with exact `EvalsView` metric keys."""
        return {
            "pass_at_1": self.pass_at_1,
            "patch_success_rate": self.patch_success_rate,
            "regression_rate": self.regression_rate,
            "median_resolution_seconds": self.median_resolution_seconds,
            "p95_resolution_seconds": self.p95_resolution_seconds,
            "avg_tokens_per_issue": self.avg_tokens_per_issue,
            "avg_cost_usd": float(_q_cost(self.avg_cost_usd)),
            "total_tokens": self.total_tokens,
            "total_cost_usd": float(_q_cost(self.total_cost_usd)),
            "cases_evaluated": self.cases_evaluated,
            "passed_count": self.passed_count,
            "patched_count": self.patched_count,
            "regression_count": self.regression_count,
            "stage_avg_tokens": self.stage_avg_tokens,
            "stage_avg_cost_usd": {
                stage: float(_q_cost(val)) for stage, val in self.stage_avg_cost_usd.items()
            },
            "state_counts": self.state_counts,
            "by_package": self.by_package,
            "execution_mode": self.execution_mode,
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "embedding_model": self.embedding_model,
            "dataset_name": dataset_name,
            "execution_note": execution_note,
        }


class E2EBenchmarkReport(BaseModel):
    """Complete versioned end-to-end benchmark report."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    dataset_name: str
    execution_mode: BenchmarkExecutionMode
    retrieval_mode: RetrievalMode
    llm_provider: str
    llm_model: str
    embedding_model: str
    started_at: datetime
    completed_at: datetime
    summary: E2EBenchmarkSummary
    per_case: list[CaseBenchmarkResult]


def _extract_package_name(case: BenchmarkCase) -> str | None:
    raw = case.metadata.get("package_name")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _classify_patch_outcome(
    static_valid: bool,
    fail_to_pass_passed: bool | None,
    pass_to_pass_passed: bool | None,
) -> tuple[bool, bool, bool]:
    """Return `(f2p_passed, p2p_passed, introduced_regression)` from nullable Patch columns.

    Only an explicit `pass_to_pass_passed is False` on a statically valid patch counts as a
    Pass-to-Pass regression; `None` (unexecuted/unknown) is never misclassified as a regression.
    """
    f2p_passed = fail_to_pass_passed is True
    p2p_passed = pass_to_pass_passed is True
    introduced_regression = bool(static_valid and pass_to_pass_passed is False)
    return f2p_passed, p2p_passed, introduced_regression


def _empty_stage_usage() -> dict[str, StageUsageSummary]:
    return {stage: StageUsageSummary(tokens=0, cost_usd=_ZERO_COST) for stage in _STAGE_KEYS}


def aggregate_e2e_metrics(
    results: Sequence[CaseBenchmarkResult],
    *,
    execution_mode: BenchmarkExecutionMode,
    retrieval_mode: RetrievalMode,
    llm_provider: str,
    llm_model: str,
    embedding_model: str,
) -> E2EBenchmarkSummary:
    """Aggregate per-case outcomes using exact SPEC.md §7 formulas and Decimal costs."""
    if not results:
        raise ValueError("Cannot aggregate benchmark metrics from empty results")

    count = len(results)
    passed_count = sum(1 for r in results if r.passed_at_1)
    patched_count = sum(1 for r in results if r.patch_static_valid)
    regression_count = sum(1 for r in results if r.introduced_regression)

    pass_at_1 = round(passed_count / count, 6)
    patch_success_rate = round(patched_count / count, 6)
    regression_rate = round(regression_count / patched_count, 6) if patched_count > 0 else 0.0

    durations = [r.duration_seconds for r in results]
    median_s = round(percentile(durations, 50.0), 3)
    p95_s = round(percentile(durations, 95.0), 3)

    total_tokens = sum(r.tokens_used for r in results)
    avg_tokens = round(total_tokens / count, 2)
    total_cost = _q_cost(sum((r.cost_usd for r in results), start=_ZERO_COST))
    avg_cost = _q_cost(total_cost / Decimal(count))

    stage_token_totals: dict[str, int] = dict.fromkeys(_STAGE_KEYS, 0)
    stage_cost_totals: dict[str, Decimal] = dict.fromkeys(_STAGE_KEYS, _ZERO_COST)
    state_counts: dict[str, int] = {}
    grouped: dict[str, list[CaseBenchmarkResult]] = {}

    for r in results:
        state_key = r.final_state.value
        state_counts[state_key] = state_counts.get(state_key, 0) + 1
        pkg_key = r.package_name or "default"
        grouped.setdefault(pkg_key, []).append(r)
        for stage in _STAGE_KEYS:
            usage = r.stage_usage.get(stage)
            if usage is not None:
                stage_token_totals[stage] += usage.tokens
                stage_cost_totals[stage] += usage.cost_usd

    stage_avg_tokens = {
        stage: round(stage_token_totals[stage] / count, 2) for stage in _STAGE_KEYS
    }
    stage_avg_cost_usd = {
        stage: _q_cost(stage_cost_totals[stage] / Decimal(count)) for stage in _STAGE_KEYS
    }

    by_package: dict[str, dict[str, float]] = {}
    for pkg in sorted(grouped):
        bucket = grouped[pkg]
        n = len(bucket)
        p_cnt = sum(1 for r in bucket if r.patch_static_valid)
        reg_cnt = sum(1 for r in bucket if r.introduced_regression)
        by_package[pkg] = {
            "cases": float(n),
            "pass_at_1": round(sum(1 for r in bucket if r.passed_at_1) / n, 6),
            "patch_success_rate": round(p_cnt / n, 6),
            "regression_rate": round(reg_cnt / p_cnt, 6) if p_cnt > 0 else 0.0,
        }

    return E2EBenchmarkSummary(
        cases_evaluated=count,
        passed_count=passed_count,
        patched_count=patched_count,
        regression_count=regression_count,
        pass_at_1=pass_at_1,
        patch_success_rate=patch_success_rate,
        regression_rate=regression_rate,
        median_resolution_seconds=median_s,
        p95_resolution_seconds=p95_s,
        total_tokens=total_tokens,
        avg_tokens_per_issue=avg_tokens,
        total_cost_usd=total_cost,
        avg_cost_usd=avg_cost,
        stage_avg_tokens=stage_avg_tokens,
        stage_avg_cost_usd=stage_avg_cost_usd,
        state_counts=dict(sorted(state_counts.items())),
        by_package=by_package,
        execution_mode=execution_mode,
        retrieval_mode=retrieval_mode,
        llm_provider=llm_provider,
        llm_model=llm_model,
        embedding_model=embedding_model,
    )


class _ScriptedBenchmarkLLM:
    """Deterministic `LLMProvider` exercising hybrid retrieval, Confidence Gate & gold patch."""

    def __init__(
        self,
        *,
        case: BenchmarkCase,
        run_id: uuid.UUID,
        snapshot_id: uuid.UUID,
        model_name: str,
        pricing_model: str = "gemini-2.5-flash",
    ) -> None:
        self._case = case
        self._run_id = run_id
        self._snapshot_id = snapshot_id
        self._model_name = model_name
        self._pricing_model = pricing_model
        self._turn = 0

    @property
    def provider_name(self) -> str:
        return "deterministic"

    @property
    def model_name(self) -> str:
        return self._model_name

    def _usage(self, input_tokens: int, output_tokens: int) -> object:
        from repomedic.modules.agent.llm import LLMUsage
        from repomedic.modules.agent.pricing import calculate_cost_usd

        cost = calculate_cost_usd(
            model_name=self._pricing_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        return LLMUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost_usd=cost,
        )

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
        from repomedic.modules.agent.llm import LLMResponse, LLMToolCall, LLMUsage

        self._turn += 1
        if self._turn == 1:
            usage = self._usage(420, 48)
            assert isinstance(usage, LLMUsage)
            return LLMResponse(
                provider=self.provider_name,
                model=self._model_name,
                content="",
                tool_calls=(
                    LLMToolCall(
                        id=f"bench-search-{self._turn}",
                        name="search_code",
                        arguments={
                            "snapshot_id": str(self._snapshot_id),
                            "commit_sha": self._case.commit_sha,
                            "query": build_retrieval_query(self._case),
                            "top_k": 5,
                            "mode": RetrievalMode.HYBRID.value,
                        },
                    ),
                ),
                usage=usage,
                finish_reason="tool_calls",
                latency_ms=1,
            )

        if self._turn == 2:
            primary_file = self._case.ground_truth_files[0]
            primary_symbol = self._case.ground_truth_symbols[0]
            repro_file = self._case.fail_to_pass_tests[0].partition("::")[0]
            assessment = {
                "root_cause": self._case.issue_title,
                "evidence_refs": [
                    {
                        "file_path": primary_file,
                        "start_line": 1,
                        "end_line": 10,
                        "symbol_name": primary_symbol,
                        "rationale": f"Fault located in {primary_file} ({primary_symbol}).",
                    }
                ],
                "affected_files": list(self._case.ground_truth_files),
                "confidence_score": 0.92,
                "reproduction_plan": f"Add repro test {repro_file} and verify Fail-to-Pass.",
            }
            usage = self._usage(680, 140)
            assert isinstance(usage, LLMUsage)
            return LLMResponse(
                provider=self.provider_name,
                model=self._model_name,
                content=json.dumps(assessment),
                tool_calls=(),
                usage=usage,
                finish_reason="stop",
                latency_ms=1,
            )

        if self._turn == 3:
            if not self._case.repro_test_patch or not self._case.gold_patch:
                raise ValueError(
                    f"Case {self._case.case_id!r} is missing repro_test_patch or gold_patch"
                )
            repro_file = self._case.fail_to_pass_tests[0].partition("::")[0]
            usage = self._usage(860, 220)
            assert isinstance(usage, LLMUsage)
            return LLMResponse(
                provider=self.provider_name,
                model=self._model_name,
                content="",
                tool_calls=(
                    LLMToolCall(
                        id=f"bench-repro-{self._turn}",
                        name="apply_patch",
                        arguments={
                            "run_id": str(self._run_id),
                            "commit_sha": self._case.commit_sha,
                            "unified_diff": self._case.repro_test_patch,
                            "target_files": [repro_file],
                            "rationale": "Add Fail-to-Pass reproduction test.",
                        },
                    ),
                    LLMToolCall(
                        id=f"bench-fix-{self._turn}",
                        name="apply_patch",
                        arguments={
                            "run_id": str(self._run_id),
                            "commit_sha": self._case.commit_sha,
                            "unified_diff": self._case.gold_patch,
                            "target_files": list(self._case.ground_truth_files),
                            "rationale": "Apply minimal fix for diagnosed root cause.",
                        },
                    ),
                ),
                usage=usage,
                finish_reason="tool_calls",
                latency_ms=1,
            )

        usage = self._usage(910, 32)
        assert isinstance(usage, LLMUsage)
        return LLMResponse(
            provider=self.provider_name,
            model=self._model_name,
            content="Patch and reproduction test staged for verification.",
            tool_calls=(),
            usage=usage,
            finish_reason="stop",
            latency_ms=1,
        )


def build_deterministic_case_llm(
    case: BenchmarkCase,
    *,
    run_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    model_name: str = "scripted-gold-baseline-v1",
) -> LLMProvider:
    """Build a scripted `LLMProvider` exercising retrieval, Confidence Gate & gold patch."""
    return _ScriptedBenchmarkLLM(
        case=case,
        run_id=run_id,
        snapshot_id=snapshot_id,
        model_name=model_name,
    )


def _format_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_e2e_benchmark_markdown(report: E2EBenchmarkReport) -> str:
    """Render a clean Markdown report with prominent execution-mode provenance."""
    s = report.summary
    lines: list[str] = [
        "# RepoMedic — End-to-End Resolution Benchmark Report",
        "",
        f"> **Dataset:** `{report.dataset_name}`  ",
        f"> **Execution Mode:** `{report.execution_mode}`  ",
        f"> **LLM Provider / Model:** `{report.llm_provider}` / `{report.llm_model}`  ",
        f"> **Embedding Model:** `{report.embedding_model}` (`{report.retrieval_mode.value}`)  ",
        f"> **Run Window (UTC):** `{report.started_at.isoformat()}` → "
        f"`{report.completed_at.isoformat()}`",
        "",
    ]

    if report.execution_mode == "deterministic_pipeline_baseline":
        lines.extend(
            [
                "> **Provenance Notice (`deterministic_pipeline_baseline`):** "
                "This run validates the full live PostgreSQL + Tree-sitter + hybrid RRF + "
                "Confidence Gate + `AgentOrchestrator` + hardened Docker sandbox two-stage "
                "verification pipeline using scripted gold patches (estimated cost computed "
                "from `gemini-2.5-flash` pricing). It is **NOT** a live autonomous LLM solve "
                "rate. Run `evals/run_benchmark.py --mode live` with `GEMINI_API_KEY` or "
                "`XAI_API_KEY` to measure live LLM `Pass@1`.",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "> **Provenance Notice (`live_llm`):** End-to-end autonomous resolution metrics "
                f"produced by live provider `{report.llm_provider}` (`{report.llm_model}`).",
                "",
            ]
        )

    lines.extend(
        [
            "## Summary Metrics (`SPEC.md` §7)",
            "",
            "| Metric | Value |",
            "| :--- | :---: |",
            f"| Cases Evaluated | {s.cases_evaluated} |",
            f"| `Pass@1` | {_format_pct(s.pass_at_1)} ({s.passed_count}/{s.cases_evaluated}) |",
            f"| Patch Success Rate | {_format_pct(s.patch_success_rate)} "
            f"({s.patched_count}/{s.cases_evaluated}) |",
            f"| Regression Rate (of patched) | {_format_pct(s.regression_rate)} "
            f"({s.regression_count}/{s.patched_count}) |",
            f"| Median / p95 Resolution Time | {s.median_resolution_seconds:.2f}s / "
            f"{s.p95_resolution_seconds:.2f}s |",
            f"| Avg Tokens / Issue | {s.avg_tokens_per_issue:.1f} (total: {s.total_tokens}) |",
            f"| Avg Cost / Issue (USD) | `${_q_cost(s.avg_cost_usd):.4f}` "
            f"(total: `${_q_cost(s.total_cost_usd):.4f}`) |",
            "",
            "## Average Usage by Stage",
            "",
            "| Stage | Avg Tokens | Avg Cost (USD) |",
            "| :--- | :---: | :---: |",
        ]
    )
    for stage in _STAGE_KEYS:
        lines.append(
            f"| `{stage}` | {s.stage_avg_tokens.get(stage, 0.0):.1f} | "
            f"`${_q_cost(s.stage_avg_cost_usd.get(stage, _ZERO_COST)):.4f}` |"
        )

    if s.by_package:
        lines.extend(
            [
                "",
                "## Per-Package Breakdown",
                "",
                "| Package | Cases | `Pass@1` | Patch Success | Regression Rate |",
                "| :--- | :---: | :---: | :---: | :---: |",
            ]
        )
        for pkg, entry in sorted(s.by_package.items()):
            lines.append(
                f"| `{pkg}` | {int(entry['cases'])} | {_format_pct(entry['pass_at_1'])} | "
                f"{_format_pct(entry['patch_success_rate'])} | "
                f"{_format_pct(entry['regression_rate'])} |"
            )

    lines.extend(
        [
            "",
            "## Final State Counts",
            "",
            "| State | Count |",
            "| :--- | :---: |",
        ]
    )
    for state, count in sorted(s.state_counts.items()):
        lines.append(f"| `{state}` | {count} |")

    mode_flag = "deterministic" if report.execution_mode == "deterministic_pipeline_baseline" else (
        "live"
    )
    lines.extend(
        [
            "",
            "## Reproducible Command",
            "",
            "```powershell",
            "Set-Location apps/api",
            rf".\.venv\Scripts\python.exe ..\..\evals\run_benchmark.py --mode {mode_flag}",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def save_e2e_benchmark_json(report: E2EBenchmarkReport, path: Path) -> None:
    """Write canonical sorted JSON benchmark report with LF line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(
        report.model_dump(mode="json"),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(rendered)
        handle.write("\n")


def save_e2e_benchmark_markdown(report: E2EBenchmarkReport, path: Path) -> None:
    """Write Markdown benchmark report with LF line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = render_e2e_benchmark_markdown(report).replace("\r\n", "\n")
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def _default_repo_resolver(case: BenchmarkCase, work_root: Path) -> tuple[Path, str]:
    if case.source != "curated":
        raise ValueError(
            f"Case {case.case_id!r} has source={case.source!r}; "
            "a custom repo_resolver is required for non-curated benchmark cases"
        )
    return materialize_curated_case_repo(case.case_id, work_root)


def _compute_stage_usage(steps: Sequence[RunStep]) -> dict[str, StageUsageSummary]:
    token_totals: dict[str, int] = dict.fromkeys(_STAGE_KEYS, 0)
    cost_totals: dict[str, Decimal] = dict.fromkeys(_STAGE_KEYS, _ZERO_COST)
    for step in steps:
        key = step.state.lower()
        if key in token_totals:
            token_totals[key] += int(step.input_tokens) + int(step.output_tokens)
            cost_totals[key] += Decimal(step.cost_usd)
    return {
        stage: StageUsageSummary(
            tokens=token_totals[stage],
            cost_usd=_q_cost(cost_totals[stage]),
        )
        for stage in _STAGE_KEYS
    }


async def run_e2e_benchmark(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    dataset: BenchmarkDataset,
    sandbox_adapter: SandboxAdapter,
    embedding_provider: EmbeddingProvider,
    execution_mode: BenchmarkExecutionMode = "deterministic_pipeline_baseline",
    llm_provider_factory: Callable[[BenchmarkCase, uuid.UUID, uuid.UUID], LLMProvider]
    | None = None,
    repo_resolver: Callable[[BenchmarkCase, Path], tuple[Path, str]] | None = None,
    guardrail_config: GuardrailConfig | None = None,
    confidence_config: ConfidenceGateConfig | None = None,
    keep_runs: bool = False,
) -> E2EBenchmarkReport:
    """Execute end-to-end `AgentOrchestrator` benchmark cases against live Postgres & sandbox."""
    if not dataset.cases:
        raise ValueError("dataset.cases must not be empty")
    if execution_mode == "live_llm" and llm_provider_factory is None:
        raise ValueError("llm_provider_factory is required when execution_mode='live_llm'")

    from repomedic.modules.agent.orchestrator import AgentOrchestrator
    from repomedic.modules.agent.registry import ToolRegistry
    from repomedic.modules.indexing.indexer import index_snapshot

    resolver = repo_resolver if repo_resolver is not None else _default_repo_resolver
    started_at = datetime.now(UTC)
    run_owner = f"eval-bench-{uuid.uuid4().hex[:8]}"
    created_repo_ids: list[uuid.UUID] = []
    results: list[CaseBenchmarkResult] = []
    observed_provider: str | None = None
    observed_model: str | None = None

    with tempfile.TemporaryDirectory(prefix="repomedic-e2e-bench-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        repos_root = tmp_root / "repos"
        cache_root = tmp_root / "snapshots"
        repos_root.mkdir(parents=True, exist_ok=True)
        cache_root.mkdir(parents=True, exist_ok=True)

        try:
            for case in dataset.cases:
                t0 = time.perf_counter()
                repo_dir, materialized_sha = resolver(case, repos_root)
                expected_sha = validate_commit_sha(case.commit_sha)
                actual_sha = validate_commit_sha(materialized_sha)
                if actual_sha != expected_sha:
                    raise ValueError(
                        f"Commit SHA mismatch for {case.case_id}: "
                        f"expected={expected_sha} actual={actual_sha}"
                    )

                async with session_factory() as session:
                    repo = Repository(
                        owner=run_owner,
                        name=case.case_id[:128],
                        default_branch="main",
                    )
                    session.add(repo)
                    await session.commit()
                    repo_id = repo.id
                created_repo_ids.append(repo_id)

                snap = await index_snapshot(
                    session_factory=session_factory,
                    repository_id=repo_id,
                    commit_sha=expected_sha,
                    source_url_or_path=str(repo_dir),
                    cache_root=cache_root,
                    embedding_provider=embedding_provider,
                )

                async with session_factory() as session:
                    issue = Issue(
                        repository_id=repo_id,
                        issue_number=case.issue_number,
                        title=case.issue_title[:512],
                        body=case.issue_body,
                        state=IssueState.OPEN.value,
                        url=f"https://evals.repomedic.local/{case.repo_slug}/issues/{case.issue_number}",
                    )
                    session.add(issue)
                    await session.flush()
                    run = Run(
                        repository_id=repo_id,
                        issue_id=issue.id,
                        repo_snapshot_id=snap.snapshot_id,
                        commit_sha=expected_sha,
                        state=RunState.RETRIEVING.value,
                    )
                    session.add(run)
                    await session.commit()
                    run_id = run.id

                if llm_provider_factory is not None:
                    llm_provider = llm_provider_factory(case, run_id, snap.snapshot_id)
                else:
                    llm_provider = build_deterministic_case_llm(
                        case,
                        run_id=run_id,
                        snapshot_id=snap.snapshot_id,
                    )
                if observed_provider is None:
                    observed_provider = llm_provider.provider_name
                    observed_model = llm_provider.model_name

                orchestrator = AgentOrchestrator(
                    session_factory=session_factory,
                    llm_provider=llm_provider,
                    tool_registry=ToolRegistry(),
                    sandbox_adapter=sandbox_adapter,
                    cache_root=cache_root,
                    embedding_provider=embedding_provider,
                    guardrail_config=guardrail_config,
                    confidence_config=confidence_config,
                )
                orch_result = await orchestrator.run(run_id)
                duration_s = time.perf_counter() - t0

                async with session_factory() as session:
                    latest_patch = await session.scalar(
                        select(Patch)
                        .where(Patch.run_id == run_id)
                        .order_by(Patch.created_at.desc(), Patch.id.desc())
                        .limit(1)
                    )
                    steps = list(
                        (
                            await session.scalars(
                                select(RunStep)
                                .where(RunStep.run_id == run_id)
                                .order_by(RunStep.step_number.asc())
                            )
                        ).all()
                    )

                patch_static_valid = bool(latest_patch.static_valid) if latest_patch else False
                f2p_passed, p2p_passed, introduced_regression = _classify_patch_outcome(
                    patch_static_valid,
                    latest_patch.fail_to_pass_passed if latest_patch is not None else None,
                    latest_patch.pass_to_pass_passed if latest_patch is not None else None,
                )
                passed_at_1 = bool(
                    orch_result.final_state in (RunState.VERIFYING, RunState.PR_CREATED)
                    and patch_static_valid
                    and f2p_passed
                    and p2p_passed
                )
                stage_usage = _compute_stage_usage(steps)
                results.append(
                    CaseBenchmarkResult(
                        case_id=case.case_id,
                        package_name=_extract_package_name(case),
                        commit_sha=expected_sha,
                        final_state=orch_result.final_state,
                        passed_at_1=passed_at_1,
                        patch_static_valid=patch_static_valid,
                        fail_to_pass_passed=f2p_passed,
                        pass_to_pass_passed=p2p_passed,
                        introduced_regression=introduced_regression,
                        steps_used=orch_result.steps_used,
                        tokens_used=orch_result.tokens_used,
                        cost_usd=_q_cost(orch_result.cost_usd),
                        duration_seconds=round(duration_s, 3),
                        stage_usage=stage_usage,
                        termination_reason=orch_result.termination_reason,
                    )
                )
        finally:
            if not keep_runs and created_repo_ids:
                async with session_factory() as session:
                    await session.execute(
                        delete(Repository).where(Repository.id.in_(created_repo_ids))
                    )
                    await session.commit()

    completed_at = datetime.now(UTC)
    llm_provider_name = observed_provider or "unknown"
    llm_model_name = observed_model or "unknown"
    summary = aggregate_e2e_metrics(
        results,
        execution_mode=execution_mode,
        retrieval_mode=RetrievalMode.HYBRID,
        llm_provider=llm_provider_name,
        llm_model=llm_model_name,
        embedding_model=embedding_provider.model_name,
    )
    return E2EBenchmarkReport(
        schema_version=1,
        dataset_name=dataset.dataset_name,
        execution_mode=execution_mode,
        retrieval_mode=RetrievalMode.HYBRID,
        llm_provider=llm_provider_name,
        llm_model=llm_model_name,
        embedding_model=embedding_provider.model_name,
        started_at=started_at,
        completed_at=completed_at,
        summary=summary,
        per_case=results,
    )


async def persist_benchmark_eval_run(
    session_factory: async_sessionmaker[AsyncSession],
    report: E2EBenchmarkReport,
    *,
    run_name: str | None = None,
) -> uuid.UUID:
    """Persist one `EvalRun` row summarizing an `E2EBenchmarkReport`."""
    resolved_name = (
        run_name
        or f"{report.dataset_name} ({report.execution_mode}, {report.llm_model})"
    )[:255]
    execution_note = (
        f"E2E benchmark ({report.execution_mode}) via {report.llm_provider}/{report.llm_model} "
        f"with embeddings={report.embedding_model}"
    )
    row = EvalRun(
        name=resolved_name,
        dataset_name=report.dataset_name,
        retrieval_mode=report.retrieval_mode.value,
        commit_sha=None,
        metrics=report.summary.to_eval_run_metrics(
            report.dataset_name,
            execution_note=execution_note,
        ),
        started_at=report.started_at,
        completed_at=report.completed_at,
    )
    async with session_factory() as session:
        session.add(row)
        await session.commit()
        return row.id
