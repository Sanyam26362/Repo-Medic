"""CLI runner for Phase 8.2 automated 3-way Recall@5 retrieval ablation."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from repomedic.core.config import get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.modules.evals import (
    BenchmarkDataset,
    filter_benchmark_cases,
    load_benchmark_dataset,
    persist_ablation_eval_runs,
    render_ablation_markdown,
    run_retrieval_ablation,
    save_ablation_json,
    save_ablation_markdown,
)
from repomedic.modules.indexing.embeddings import (
    EmbeddingProvider,
    GeminiEmbeddingProvider,
    HashEmbeddingProvider,
)

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET_PATH = EVALS_DIR / "datasets" / "curated_python_36.json"
DEFAULT_JSON_REPORT = EVALS_DIR / "reports" / "retrieval_ablation.json"
DEFAULT_MD_REPORT = EVALS_DIR / "reports" / "retrieval_ablation.md"


def _select_embedding_provider(choice: str) -> EmbeddingProvider:
    settings = get_settings().app
    if choice == "hash":
        return HashEmbeddingProvider()
    if choice == "gemini":
        if not (settings.gemini_api_key and settings.gemini_api_key.strip()):
            raise RuntimeError("GEMINI_API_KEY must be set when --provider=gemini")
        return GeminiEmbeddingProvider(
            api_key=settings.gemini_api_key,
            model_name=settings.embedding_model,
        )
    if settings.gemini_api_key and settings.gemini_api_key.strip():
        return GeminiEmbeddingProvider(
            api_key=settings.gemini_api_key,
            model_name=settings.embedding_model,
        )
    return HashEmbeddingProvider()


async def _run_async(args: argparse.Namespace) -> int:
    dataset = load_benchmark_dataset(args.dataset)
    if args.limit is not None:
        subset = filter_benchmark_cases(dataset, limit=args.limit)
        if not subset:
            raise ValueError(f"--limit {args.limit} produced an empty case list")
        dataset = BenchmarkDataset(
            schema_version=dataset.schema_version,
            dataset_name=dataset.dataset_name,
            description=dataset.description,
            cases=subset,
        )

    provider = _select_embedding_provider(args.provider)
    settings = get_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    try:
        report = await run_retrieval_ablation(
            session_factory=session_factory,
            dataset=dataset,
            embedding_provider=provider,
            top_k=args.top_k,
            rrf_k=args.rrf_k,
            keep_snapshots=args.keep_snapshots,
        )
        if args.persist:
            ids = await persist_ablation_eval_runs(session_factory, report)
            print("Persisted eval_runs:", {m.value: str(eid) for m, eid in ids.items()})
    finally:
        await engine.dispose()

    save_ablation_json(report, args.output_json)
    save_ablation_markdown(report, args.output_md)
    print(render_ablation_markdown(report))
    print(f"Wrote JSON report: {args.output_json}")
    print(f"Wrote Markdown report: {args.output_md}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RepoMedic 3-way retrieval ablation runner")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--provider",
        choices=("auto", "hash", "gemini"),
        default="auto",
        help="Embedding provider selection (default: auto).",
    )
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--rrf-k", type=int, default=60)
    parser.add_argument("--output-json", type=Path, default=DEFAULT_JSON_REPORT)
    parser.add_argument("--output-md", type=Path, default=DEFAULT_MD_REPORT)
    parser.add_argument(
        "--persist",
        action="store_true",
        default=False,
        help="Persist one EvalRun row per mode to PostgreSQL eval_runs.",
    )
    parser.add_argument(
        "--keep-snapshots",
        action="store_true",
        default=False,
        help="Retain temporary benchmark Repository/RepoSnapshot rows after completion.",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_run_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
