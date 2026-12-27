"""Live PostgreSQL 16 + pgvector integration tests for Phase 8.2 retrieval ablation."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from repomedic.core.config import AppSettings, Settings, get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.main import create_app
from repomedic.modules.evals import (
    BenchmarkDataset,
    EvalRun,
    RetrievalMode,
    filter_benchmark_cases,
    load_benchmark_dataset,
    persist_ablation_eval_runs,
    run_retrieval_ablation,
)
from repomedic.modules.indexing.embeddings import HashEmbeddingProvider
from repomedic.modules.indexing.models import CodeChunk
from repomedic.modules.repos.models import Repository, RepoSnapshot

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
CURATED_MANIFEST = REPO_ROOT / "evals" / "datasets" / "curated_python_36.json"
SUBSET_CASE_IDS: tuple[str, ...] = (
    "ledgerflow-discount-divisor",
    "cronpulse-step-range-exclusive",
    "textkit-csv-inner-quote-escape",
    "pathguard-reject-parent-escape",
    "cartengine-tier-selects-lowest",
    "statdesk-histogram-max-index-error",
)


async def test_run_retrieval_ablation_persist_and_cleanup() -> None:
    full_dataset = load_benchmark_dataset(CURATED_MANIFEST)
    subset = filter_benchmark_cases(full_dataset, case_ids=SUBSET_CASE_IDS)
    assert len(subset) == 6
    dataset_name = f"ablation-int-{uuid.uuid4().hex[:8]}"
    dataset = BenchmarkDataset(
        dataset_name=dataset_name,
        description="6-case integration test subset (1 per curated package).",
        cases=subset,
    )

    settings = get_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    persisted_ids: list[uuid.UUID] = []

    try:
        async with session_factory() as session:
            repos_before = int(await session.scalar(select(func.count(Repository.id))) or 0)
            snaps_before = int(await session.scalar(select(func.count(RepoSnapshot.id))) or 0)
            chunks_before = int(await session.scalar(select(func.count(CodeChunk.id))) or 0)

        report = await run_retrieval_ablation(
            session_factory=session_factory,
            dataset=dataset,
            embedding_provider=HashEmbeddingProvider(),
            modes=(RetrievalMode.VECTOR, RetrievalMode.LEXICAL, RetrievalMode.HYBRID),
            top_k=5,
            rrf_k=60,
            keep_snapshots=False,
        )

        assert set(report.summaries.keys()) == {
            RetrievalMode.VECTOR,
            RetrievalMode.LEXICAL,
            RetrievalMode.HYBRID,
        }
        assert report.embedding_model == "hash-embedding-v1"
        assert report.summaries[RetrievalMode.LEXICAL].recall_at_5 > 0.0
        assert report.summaries[RetrievalMode.LEXICAL].file_hits_at_5 >= 1
        for mode, summary in report.summaries.items():
            assert summary.cases_evaluated == 6
            assert 0.0 <= summary.recall_at_5 <= 1.0
            assert 0.0 <= summary.symbol_recall_at_5 <= 1.0
            assert len(report.per_case[mode]) == 6

        # Temporary Repository/RepoSnapshot/CodeChunk rows must be removed automatically.
        async with session_factory() as session:
            repos_after = int(await session.scalar(select(func.count(Repository.id))) or 0)
            snaps_after = int(await session.scalar(select(func.count(RepoSnapshot.id))) or 0)
            chunks_after = int(await session.scalar(select(func.count(CodeChunk.id))) or 0)
        assert repos_after == repos_before
        assert snaps_after == snaps_before
        assert chunks_after == chunks_before

        # Persist all 3 EvalRun rows and read them back through FastAPI GET /api/evals.
        id_map = await persist_ablation_eval_runs(session_factory, report)
        persisted_ids = list(id_map.values())
        assert len(persisted_ids) == 3

        app = create_app(Settings(app=AppSettings(app_env="test")))
        app.state.session_factory = session_factory
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/evals", params={"dataset_name": dataset_name})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 3
        modes_returned = {item["retrieval_mode"] for item in body}
        assert modes_returned == {"vector", "lexical", "hybrid"}
        for item in body:
            assert item["dataset_name"] == dataset_name
            assert item["commit_sha"] is None
            metrics = item["metrics"]
            assert metrics["embedding_model"] == "hash-embedding-v1"
            assert metrics["cases_evaluated"] == 6
            assert 0.0 <= metrics["recall_at_5"] <= 1.0
    finally:
        if persisted_ids:
            async with session_factory() as session:
                await session.execute(delete(EvalRun).where(EvalRun.id.in_(persisted_ids)))
                await session.commit()
        await engine.dispose()
