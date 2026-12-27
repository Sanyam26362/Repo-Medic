"""Automated 3-way Recall@5 retrieval ablation runner (vector vs lexical vs hybrid AST+RRF)."""

from __future__ import annotations

import json
import math
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.modules.evals.curated_suite import materialize_curated_case_repo
from repomedic.modules.evals.dataset import BenchmarkCase, BenchmarkDataset
from repomedic.modules.evals.models import EvalRun, RetrievalMode
from repomedic.modules.indexing.snapshot_store import validate_commit_sha
from repomedic.modules.repos.models import Repository

if TYPE_CHECKING:
    from repomedic.modules.indexing.embeddings import EmbeddingProvider
    from repomedic.modules.indexing.retrieval import CodeSearchHit, SearchCodeResponse

_DEFAULT_RRF_K: int = 60
_MAX_TOP_K: int = 50

DEFAULT_ABLATION_MODES: tuple[RetrievalMode, ...] = (
    RetrievalMode.VECTOR,
    RetrievalMode.LEXICAL,
    RetrievalMode.HYBRID,
)


class CaseRetrievalResult(BaseModel):
    """Per-case retrieval ranking and recall outcome for one mode."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    package_name: str | None = None
    commit_sha: str
    requested_mode: RetrievalMode
    effective_mode: RetrievalMode
    degraded_to_lexical: bool
    latency_ms: float = Field(ge=0.0)
    file_hit_rank: int | None = Field(default=None, ge=1)
    symbol_hit_rank: int | None = Field(default=None, ge=1)
    file_recall_at_1: float = Field(ge=0.0, le=1.0)
    file_recall_at_5: float = Field(ge=0.0, le=1.0)
    symbol_recall_at_5: float = Field(ge=0.0, le=1.0)
    reciprocal_rank: float = Field(ge=0.0, le=1.0)
    retrieved_files: list[str] = Field(default_factory=list)
    retrieved_symbols: list[str] = Field(default_factory=list)


class ModeAblationSummary(BaseModel):
    """Aggregated retrieval metrics for a single `RetrievalMode`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    retrieval_mode: RetrievalMode
    cases_evaluated: int = Field(ge=1)
    recall_at_1: float = Field(ge=0.0, le=1.0)
    recall_at_5: float = Field(ge=0.0, le=1.0)
    symbol_recall_at_5: float = Field(ge=0.0, le=1.0)
    mrr_at_5: float = Field(ge=0.0, le=1.0)
    file_hits_at_5: int = Field(ge=0)
    symbol_hits_at_5: int = Field(ge=0)
    degraded_cases: int = Field(ge=0)
    median_latency_ms: float = Field(ge=0.0)
    p95_latency_ms: float = Field(ge=0.0)
    by_package: dict[str, dict[str, float]] = Field(default_factory=dict)
    embedding_model: str
    rrf_k: int = Field(ge=1)
    top_k: int = Field(ge=1, le=_MAX_TOP_K)

    def to_eval_run_metrics(
        self,
        dataset_name: str,
        *,
        execution_note: str,
    ) -> dict[str, object]:
        """Serialize into a JSONB-safe dict matching `EvalsView` metric keys."""
        return {
            "recall_at_5": self.recall_at_5,
            "recall_at_1": self.recall_at_1,
            "symbol_recall_at_5": self.symbol_recall_at_5,
            "mrr_at_5": self.mrr_at_5,
            "file_hits_at_5": self.file_hits_at_5,
            "symbol_hits_at_5": self.symbol_hits_at_5,
            "cases_evaluated": self.cases_evaluated,
            "degraded_cases": self.degraded_cases,
            "median_latency_ms": self.median_latency_ms,
            "p95_latency_ms": self.p95_latency_ms,
            "by_package": self.by_package,
            "embedding_model": self.embedding_model,
            "rrf_k": self.rrf_k,
            "top_k": self.top_k,
            "dataset_name": dataset_name,
            "execution_note": execution_note,
        }


class AblationReport(BaseModel):
    """Complete versioned 3-way retrieval ablation report."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    dataset_name: str
    embedding_model: str
    rrf_k: int = Field(ge=1)
    top_k: int = Field(ge=1, le=_MAX_TOP_K)
    started_at: datetime
    completed_at: datetime
    summaries: dict[RetrievalMode, ModeAblationSummary]
    per_case: dict[RetrievalMode, list[CaseRetrievalResult]]


def build_retrieval_query(case: BenchmarkCase) -> str:
    """Build a blind retrieval query strictly from issue title and body (no ground truth)."""
    title = case.issue_title.strip()
    body = case.issue_body.strip()
    if title and body:
        return f"{title}\n\n{body}"
    return title or body


def _hit_matches_symbol(hit: CodeSearchHit, target_symbols: frozenset[str]) -> bool:
    if hit.symbol_name and hit.symbol_name in target_symbols:
        return True
    if hit.qualified_name:
        if hit.qualified_name in target_symbols:
            return True
        for sym in target_symbols:
            if hit.qualified_name.endswith(f".{sym}"):
                return True
    return False


def _extract_package_name(case: BenchmarkCase) -> str | None:
    raw = case.metadata.get("package_name")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def score_case_retrieval(
    case: BenchmarkCase,
    response: SearchCodeResponse,
    *,
    latency_ms: float,
    top_k: int = 5,
) -> CaseRetrievalResult:
    """Score one `SearchCodeResponse` against a case's ground-truth files and symbols."""
    if not (1 <= top_k <= _MAX_TOP_K):
        raise ValueError(f"top_k must be between 1 and {_MAX_TOP_K}, got {top_k}")
    if latency_ms < 0:
        raise ValueError(f"latency_ms must be >= 0, got {latency_ms}")

    window = response.hits[:top_k]
    target_files = frozenset(case.ground_truth_files)
    target_symbols = frozenset(case.ground_truth_symbols)

    file_hit_rank: int | None = None
    symbol_hit_rank: int | None = None
    retrieved_files: list[str] = []
    retrieved_symbols: list[str] = []

    for rank, hit in enumerate(window, start=1):
        retrieved_files.append(hit.file_path)
        label = hit.qualified_name or hit.symbol_name or ""
        if label:
            retrieved_symbols.append(label)
        if file_hit_rank is None and hit.file_path in target_files:
            file_hit_rank = rank
        if symbol_hit_rank is None and _hit_matches_symbol(hit, target_symbols):
            symbol_hit_rank = rank

    file_recall_at_1 = 1.0 if file_hit_rank == 1 else 0.0
    file_recall_at_5 = 1.0 if file_hit_rank is not None and file_hit_rank <= 5 else 0.0
    symbol_recall_at_5 = 1.0 if symbol_hit_rank is not None and symbol_hit_rank <= 5 else 0.0
    reciprocal_rank = (1.0 / file_hit_rank) if file_hit_rank is not None else 0.0

    return CaseRetrievalResult(
        case_id=case.case_id,
        package_name=_extract_package_name(case),
        commit_sha=response.commit_sha,
        requested_mode=response.requested_mode,
        effective_mode=response.effective_mode,
        degraded_to_lexical=response.degraded_to_lexical,
        latency_ms=round(latency_ms, 3),
        file_hit_rank=file_hit_rank,
        symbol_hit_rank=symbol_hit_rank,
        file_recall_at_1=file_recall_at_1,
        file_recall_at_5=file_recall_at_5,
        symbol_recall_at_5=symbol_recall_at_5,
        reciprocal_rank=round(reciprocal_rank, 6),
        retrieved_files=retrieved_files,
        retrieved_symbols=retrieved_symbols,
    )


def percentile(values: Sequence[float], pct: float) -> float:
    """Deterministic linear-interpolation percentile (pct in [0, 100])."""
    if not (0.0 <= pct <= 100.0):
        raise ValueError(f"pct must be between 0 and 100, got {pct}")
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return ordered[lo] + frac * (ordered[hi] - ordered[lo])


def aggregate_mode_metrics(
    *,
    retrieval_mode: RetrievalMode,
    results: Sequence[CaseRetrievalResult],
    embedding_model: str,
    rrf_k: int = _DEFAULT_RRF_K,
    top_k: int = 5,
) -> ModeAblationSummary:
    """Aggregate per-case retrieval results into a `ModeAblationSummary`."""
    if not results:
        raise ValueError("Cannot aggregate metrics from empty results")
    if rrf_k < 1:
        raise ValueError(f"rrf_k must be >= 1, got {rrf_k}")
    if not (1 <= top_k <= _MAX_TOP_K):
        raise ValueError(f"top_k must be between 1 and {_MAX_TOP_K}, got {top_k}")

    count = len(results)
    recall_at_1 = round(sum(r.file_recall_at_1 for r in results) / count, 6)
    recall_at_5 = round(sum(r.file_recall_at_5 for r in results) / count, 6)
    symbol_recall_at_5 = round(sum(r.symbol_recall_at_5 for r in results) / count, 6)
    mrr_at_5 = round(sum(r.reciprocal_rank for r in results) / count, 6)
    file_hits_at_5 = sum(1 for r in results if r.file_recall_at_5 > 0.0)
    symbol_hits_at_5 = sum(1 for r in results if r.symbol_recall_at_5 > 0.0)
    degraded_cases = sum(1 for r in results if r.degraded_to_lexical)
    latencies = [r.latency_ms for r in results]
    median_ms = round(percentile(latencies, 50.0), 3)
    p95_ms = round(percentile(latencies, 95.0), 3)

    grouped: dict[str, list[CaseRetrievalResult]] = {}
    for item in results:
        key = item.package_name or "default"
        grouped.setdefault(key, []).append(item)

    by_package: dict[str, dict[str, float]] = {}
    for pkg in sorted(grouped):
        bucket = grouped[pkg]
        n = len(bucket)
        by_package[pkg] = {
            "cases": float(n),
            "recall_at_5": round(sum(r.file_recall_at_5 for r in bucket) / n, 6),
            "symbol_recall_at_5": round(sum(r.symbol_recall_at_5 for r in bucket) / n, 6),
            "mrr_at_5": round(sum(r.reciprocal_rank for r in bucket) / n, 6),
        }

    return ModeAblationSummary(
        retrieval_mode=retrieval_mode,
        cases_evaluated=count,
        recall_at_1=recall_at_1,
        recall_at_5=recall_at_5,
        symbol_recall_at_5=symbol_recall_at_5,
        mrr_at_5=mrr_at_5,
        file_hits_at_5=file_hits_at_5,
        symbol_hits_at_5=symbol_hits_at_5,
        degraded_cases=degraded_cases,
        median_latency_ms=median_ms,
        p95_latency_ms=p95_ms,
        by_package=by_package,
        embedding_model=embedding_model,
        rrf_k=rrf_k,
        top_k=top_k,
    )


def _format_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_ablation_markdown(report: AblationReport) -> str:
    """Render a clean, reproducible Markdown summary of a 3-way ablation report."""
    lines: list[str] = [
        "# RepoMedic — 3-Way Retrieval Ablation Report",
        "",
        f"> **Dataset:** `{report.dataset_name}`  ",
        f"> **Embedding Model Provenance:** `{report.embedding_model}`  ",
        f"> **Config:** `top_k={report.top_k}`, `rrf_k={report.rrf_k}`  ",
        f"> **Run Window (UTC):** `{report.started_at.isoformat()}` → "
        f"`{report.completed_at.isoformat()}`",
        "",
    ]

    if "hash" in report.embedding_model.lower():
        lines.extend(
            [
                "> **Provenance Note:** Generated with deterministic offline "
                f"`{report.embedding_model}` (no live LLM/embedding API key). "
                "Re-run with `GEMINI_API_KEY` and `--provider gemini` to measure dense "
                "semantic `gemini-embedding-001` performance.",
                "",
            ]
        )

    lines.extend(
        [
            "## 3-Way Comparison Summary",
            "",
            "| Mode | Cases | Recall@1 | Recall@5 (File) | Recall@5 (Symbol) | "
            "MRR@5 | Degraded | Median (ms) | p95 (ms) |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )

    ordered_modes = [
        mode for mode in DEFAULT_ABLATION_MODES if mode in report.summaries
    ] + [mode for mode in report.summaries if mode not in DEFAULT_ABLATION_MODES]

    for mode in ordered_modes:
        s = report.summaries[mode]
        lines.append(
            f"| `{mode.value}` | {s.cases_evaluated} | {_format_pct(s.recall_at_1)} | "
            f"{_format_pct(s.recall_at_5)} ({s.file_hits_at_5}/{s.cases_evaluated}) | "
            f"{_format_pct(s.symbol_recall_at_5)} ({s.symbol_hits_at_5}/{s.cases_evaluated}) | "
            f"{s.mrr_at_5:.3f} | {s.degraded_cases} | "
            f"{s.median_latency_ms:.1f} | {s.p95_latency_ms:.1f} |"
        )

    packages: list[str] = sorted(
        {pkg for s in report.summaries.values() for pkg in s.by_package}
    )
    if packages:
        lines.extend(
            [
                "",
                "## Per-Package Recall@5 Breakdown",
                "",
                "| Package | "
                + " | ".join(f"`{m.value}` File / Symbol" for m in ordered_modes)
                + " |",
                "| :--- | " + " | ".join(":---:" for _ in ordered_modes) + " |",
            ]
        )
        for pkg in packages:
            cells: list[str] = []
            for mode in ordered_modes:
                entry = report.summaries[mode].by_package.get(pkg)
                if entry is None:
                    cells.append("—")
                else:
                    file_r = _format_pct(entry["recall_at_5"])
                    sym_r = _format_pct(entry["symbol_recall_at_5"])
                    cells.append(f"{file_r} / {sym_r}")
            lines.append(f"| `{pkg}` | " + " | ".join(cells) + " |")

    lines.extend(
        [
            "",
            "## Reproducible Command",
            "",
            "```powershell",
            "Set-Location apps/api",
            r".\.venv\Scripts\python.exe ..\..\evals\run_ablation.py "
            f"--top-k {report.top_k} --rrf-k {report.rrf_k}",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def save_ablation_json(report: AblationReport, path: Path) -> None:
    """Write canonical sorted JSON ablation report with LF line endings."""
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


def save_ablation_markdown(report: AblationReport, path: Path) -> None:
    """Write Markdown ablation report with LF line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = render_ablation_markdown(report).replace("\r\n", "\n")
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def _default_repo_resolver(case: BenchmarkCase, work_root: Path) -> tuple[Path, str]:
    if case.source != "curated":
        raise ValueError(
            f"Case {case.case_id!r} has source={case.source!r}; "
            "a custom repo_resolver is required for non-curated benchmark cases"
        )
    return materialize_curated_case_repo(case.case_id, work_root)


async def run_retrieval_ablation(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    dataset: BenchmarkDataset,
    embedding_provider: EmbeddingProvider,
    repo_resolver: Callable[[BenchmarkCase, Path], tuple[Path, str]] | None = None,
    modes: Sequence[RetrievalMode] = DEFAULT_ABLATION_MODES,
    top_k: int = 5,
    rrf_k: int = _DEFAULT_RRF_K,
    keep_snapshots: bool = False,
) -> AblationReport:
    """Index each benchmark case once at its exact commit SHA and evaluate all retrieval modes."""
    if not dataset.cases:
        raise ValueError("dataset.cases must not be empty")
    if not modes:
        raise ValueError("modes must not be empty")
    if not (1 <= top_k <= _MAX_TOP_K):
        raise ValueError(f"top_k must be between 1 and {_MAX_TOP_K}, got {top_k}")
    if rrf_k < 1:
        raise ValueError(f"rrf_k must be >= 1, got {rrf_k}")

    from repomedic.modules.indexing.indexer import index_snapshot
    from repomedic.modules.indexing.retrieval import search_code

    resolver = repo_resolver if repo_resolver is not None else _default_repo_resolver
    unique_modes: list[RetrievalMode] = list(dict.fromkeys(modes))
    started_at = datetime.now(UTC)
    run_owner = f"eval-ablation-{uuid.uuid4().hex[:8]}"
    created_repo_ids: list[uuid.UUID] = []
    per_case: dict[RetrievalMode, list[CaseRetrievalResult]] = {m: [] for m in unique_modes}

    with tempfile.TemporaryDirectory(prefix="repomedic-ablation-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        repos_root = tmp_root / "repos"
        cache_root = tmp_root / "snapshots"
        repos_root.mkdir(parents=True, exist_ok=True)
        cache_root.mkdir(parents=True, exist_ok=True)

        try:
            for case in dataset.cases:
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

                index_result = await index_snapshot(
                    session_factory=session_factory,
                    repository_id=repo_id,
                    commit_sha=expected_sha,
                    source_url_or_path=str(repo_dir),
                    cache_root=cache_root,
                    embedding_provider=embedding_provider,
                )

                query = build_retrieval_query(case)
                for mode in unique_modes:
                    t0 = time.perf_counter()
                    async with session_factory() as session:
                        response = await search_code(
                            session,
                            snapshot_id=index_result.snapshot_id,
                            commit_sha=expected_sha,
                            query=query,
                            top_k=top_k,
                            mode=mode,
                            embedding_provider=embedding_provider,
                            rrf_k=rrf_k,
                        )
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    per_case[mode].append(
                        score_case_retrieval(case, response, latency_ms=latency_ms, top_k=top_k)
                    )
        finally:
            if not keep_snapshots and created_repo_ids:
                async with session_factory() as session:
                    await session.execute(
                        delete(Repository).where(Repository.id.in_(created_repo_ids))
                    )
                    await session.commit()

    completed_at = datetime.now(UTC)
    summaries: dict[RetrievalMode, ModeAblationSummary] = {
        mode: aggregate_mode_metrics(
            retrieval_mode=mode,
            results=per_case[mode],
            embedding_model=embedding_provider.model_name,
            rrf_k=rrf_k,
            top_k=top_k,
        )
        for mode in unique_modes
    }

    return AblationReport(
        schema_version=1,
        dataset_name=dataset.dataset_name,
        embedding_model=embedding_provider.model_name,
        rrf_k=rrf_k,
        top_k=top_k,
        started_at=started_at,
        completed_at=completed_at,
        summaries=summaries,
        per_case=per_case,
    )


async def persist_ablation_eval_runs(
    session_factory: async_sessionmaker[AsyncSession],
    report: AblationReport,
    *,
    run_name_prefix: str | None = None,
) -> dict[RetrievalMode, uuid.UUID]:
    """Persist one `EvalRun` row per mode in `report.summaries` in a single transaction."""
    prefix = run_name_prefix or f"{report.dataset_name} ({report.embedding_model})"
    execution_note = (
        f"3-way retrieval ablation using {report.embedding_model} "
        f"(top_k={report.top_k}, rrf_k={report.rrf_k})"
    )
    persisted: dict[RetrievalMode, uuid.UUID] = {}
    rows: list[tuple[RetrievalMode, EvalRun]] = []
    for mode, summary in report.summaries.items():
        row = EvalRun(
            name=f"{prefix} — {mode.value}"[:255],
            dataset_name=report.dataset_name,
            retrieval_mode=mode.value,
            commit_sha=None,
            metrics=summary.to_eval_run_metrics(
                report.dataset_name,
                execution_note=execution_note,
            ),
            started_at=report.started_at,
            completed_at=report.completed_at,
        )
        rows.append((mode, row))

    async with session_factory() as session:
        for _, row in rows:
            session.add(row)
        await session.commit()
        for mode, row in rows:
            persisted[mode] = row.id
    return persisted
