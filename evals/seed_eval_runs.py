"""CLI to seed or clear checked-in Phase 8 benchmark report rows in PostgreSQL `eval_runs`."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import delete

from repomedic.core.config import get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.modules.evals import (
    AblationReport,
    E2EBenchmarkReport,
    EvalRun,
    persist_ablation_eval_runs,
    persist_benchmark_eval_run,
)

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_ABLATION_JSON = EVALS_DIR / "reports" / "retrieval_ablation.json"
DEFAULT_BENCHMARK_JSON = EVALS_DIR / "reports" / "e2e_benchmark.json"
SEEDED_PREFIX = "[seeded]"


async def _seed(ablation: AblationReport, benchmark: E2EBenchmarkReport) -> int:
    settings = get_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    try:
        ablation_ids = await persist_ablation_eval_runs(
            session_factory,
            ablation,
            run_name_prefix=f"{SEEDED_PREFIX} {ablation.dataset_name} ({ablation.embedding_model})",
        )
        benchmark_id = await persist_benchmark_eval_run(
            session_factory,
            benchmark,
            run_name=(
                f"{SEEDED_PREFIX} {benchmark.dataset_name} "
                f"({benchmark.execution_mode}, {benchmark.llm_model})"
            ),
        )
    finally:
        await engine.dispose()

    print(
        "Seeded ablation eval_runs:",
        {mode.value: str(eid) for mode, eid in ablation_ids.items()},
    )
    print(f"Seeded benchmark eval_run: {benchmark_id}")
    return 0


async def _clear() -> int:
    settings = get_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            result = await session.execute(
                delete(EvalRun).where(EvalRun.name.like(f"{SEEDED_PREFIX}%"))
            )
            await session.commit()
            deleted = int(result.rowcount or 0)
    finally:
        await engine.dispose()

    print(f"Cleared {deleted} '{SEEDED_PREFIX}' eval_runs rows.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Seed or clear checked-in Phase 8 reports in PostgreSQL eval_runs."
    )
    parser.add_argument("--ablation-json", type=Path, default=DEFAULT_ABLATION_JSON)
    parser.add_argument("--benchmark-json", type=Path, default=DEFAULT_BENCHMARK_JSON)
    parser.add_argument(
        "--clear",
        action="store_true",
        default=False,
        help="Delete previously [seeded] rows from eval_runs without touching other rows.",
    )
    args = parser.parse_args(argv)
    if args.clear:
        return asyncio.run(_clear())
    ablation = AblationReport.model_validate(
        json.loads(args.ablation_json.read_text(encoding="utf-8"))
    )
    benchmark = E2EBenchmarkReport.model_validate(
        json.loads(args.benchmark_json.read_text(encoding="utf-8"))
    )
    return asyncio.run(_seed(ablation, benchmark))


if __name__ == "__main__":
    raise SystemExit(main())
