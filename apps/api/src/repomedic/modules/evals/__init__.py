"""Evals domain module (Phase 8): datasets, Recall@5 ablation, Pass@1, and cost benchmarks."""

from repomedic.modules.evals.curated_suite import (
    CURATED_BUG_SPECS,
    CURATED_DATASET_DESCRIPTION,
    CURATED_DATASET_NAME,
    build_curated_dataset,
    get_curated_case_files,
    materialize_curated_case_repo,
    materialize_curated_suite,
)
from repomedic.modules.evals.dataset import (
    BenchmarkCase,
    BenchmarkDataset,
    BenchmarkSource,
    DatasetValidationError,
    filter_benchmark_cases,
    load_benchmark_dataset,
    save_benchmark_dataset,
)
from repomedic.modules.evals.models import EvalRun, RetrievalMode
from repomedic.modules.evals.schemas import EvalRunResponse

__all__ = [
    "CURATED_BUG_SPECS",
    "CURATED_DATASET_DESCRIPTION",
    "CURATED_DATASET_NAME",
    "BenchmarkCase",
    "BenchmarkDataset",
    "BenchmarkSource",
    "DatasetValidationError",
    "EvalRun",
    "EvalRunResponse",
    "RetrievalMode",
    "build_curated_dataset",
    "filter_benchmark_cases",
    "get_curated_case_files",
    "load_benchmark_dataset",
    "materialize_curated_case_repo",
    "materialize_curated_suite",
    "save_benchmark_dataset",
]
