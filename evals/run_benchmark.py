"""CLI runner for Phase 8.3 end-to-end resolution benchmark (Pass@1, regression, cost)."""

from __future__ import annotations

import argparse
import asyncio
import uuid
from pathlib import Path

from repomedic.core.config import SandboxSettings, get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.modules.agent.llm import LLMProvider, build_llm_provider
from repomedic.modules.evals import (
    BenchmarkCase,
    BenchmarkDataset,
    BenchmarkExecutionMode,
    filter_benchmark_cases,
    load_benchmark_dataset,
    persist_benchmark_eval_run,
    render_e2e_benchmark_markdown,
    run_e2e_benchmark,
    save_e2e_benchmark_json,
    save_e2e_benchmark_markdown,
)
from repomedic.modules.indexing.embeddings import (
    EmbeddingProvider,
    GeminiEmbeddingProvider,
    HashEmbeddingProvider,
)
from repomedic.modules.sandbox import DockerSandboxAdapter

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET_PATH = EVALS_DIR / "datasets" / "curated_python_36.json"
DEFAULT_JSON_REPORT = EVALS_DIR / "reports" / "e2e_benchmark.json"
DEFAULT_MD_REPORT = EVALS_DIR / "reports" / "e2e_benchmark.md"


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

    settings = get_settings()
    embedding_provider = _select_embedding_provider(args.provider)
    execution_mode: BenchmarkExecutionMode = (
        "live_llm" if args.mode == "live" else "deterministic_pipeline_baseline"
    )
    llm_factory = None
    if execution_mode == "live_llm":
        shared_llm = build_llm_provider(settings.app)

        def _live_factory(
            _case: BenchmarkCase,
            _run_id: uuid.UUID,
            _snap_id: uuid.UUID,
            _provider: LLMProvider = shared_llm,
        ) -> LLMProvider:
            return _provider

        llm_factory = _live_factory

    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    sandbox_adapter = DockerSandboxAdapter(
        settings=SandboxSettings(timeout_seconds=args.timeout_seconds)
    )
    try:
        report = await run_e2e_benchmark(
            session_factory=session_factory,
            dataset=dataset,
            sandbox_adapter=sandbox_adapter,
            embedding_provider=embedding_provider,
            execution_mode=execution_mode,
            llm_provider_factory=llm_factory,
            keep_runs=args.keep_runs,
        )
        if args.persist:
            eval_id = await persist_benchmark_eval_run(session_factory, report)
            print(f"Persisted eval_run: {eval_id}")
    finally:
        sandbox_adapter.close()
        await engine.dispose()

    save_e2e_benchmark_json(report, args.output_json)
    save_e2e_benchmark_markdown(report, args.output_md)
    print(render_e2e_benchmark_markdown(report))
    print(f"Wrote JSON report: {args.output_json}")
    print(f"Wrote Markdown report: {args.output_md}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RepoMedic E2E resolution benchmark runner")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--mode",
        choices=("deterministic", "live"),
        default="deterministic",
        help="Execution mode (default: deterministic scripted pipeline baseline).",
    )
    parser.add_argument(
        "--provider",
        choices=("auto", "hash", "gemini"),
        default="auto",
        help="Embedding provider selection (default: auto).",
    )
    parser.add_argument("--timeout-seconds", type=int, default=30)
    parser.add_argument("--output-json", type=Path, default=DEFAULT_JSON_REPORT)
    parser.add_argument("--output-md", type=Path, default=DEFAULT_MD_REPORT)
    parser.add_argument(
        "--persist",
        action="store_true",
        default=False,
        help="Persist one EvalRun row to PostgreSQL eval_runs.",
    )
    parser.add_argument(
        "--keep-runs",
        action="store_true",
        default=False,
        help="Retain temporary benchmark Repository/Run/Patch rows after completion.",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_run_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
