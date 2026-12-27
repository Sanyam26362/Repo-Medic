# RepoMedic — Evaluation & Benchmarking Harness

Reproducible Phase 8 evaluation suite covering commit-pinned **3-way `Recall@5` retrieval ablation** and **end-to-end resolution benchmarking** (`Pass@1`, patch success rate, regression rate, resolution time, token usage, and USD cost).

> See [`../docs/PHASES.md`](../docs/PHASES.md) (Phase 8), [`../docs/SPEC.md`](../docs/SPEC.md) (§7), and [`../docs/adr/0002-model-providers-and-embedding-strategy.md`](../docs/adr/0002-model-providers-and-embedding-strategy.md).

## Datasets

| Manifest | Cases | Description |
| :--- | :---: | :--- |
| [`datasets/curated_python_36.json`](datasets/curated_python_36.json) | 36 | Deterministic pure-Python/Pytest bug suite spanning 6 multi-file packages (`ledgerflow`, `cronpulse`, `textkit`, `pathguard`, `cartengine`, `statdesk`; 6 bugs & 13 `.py` files per package, >= 25 AST chunks per repo). Each case pins an exact reproducible 40-char `commit_sha`, `ground_truth_files`, `ground_truth_symbols`, `gold_patch`, and `repro_test_patch`. |
| [`datasets/swebench_lite_subset.json`](datasets/swebench_lite_subset.json) | 10 | Verified Python/Pytest instances from `princeton-nlp/SWE-bench_Lite` (test split) across `astropy/astropy`, `mwaskom/seaborn`, `pallets/flask`, `psf/requests`, and `pytest-dev/pytest`. Requires remote git fetch (`requires_remote_fetch: true`). |

## Checked-In Reports

- **3-Way Retrieval Ablation:** [`reports/retrieval_ablation.md`](reports/retrieval_ablation.md) · [`reports/retrieval_ablation.json`](reports/retrieval_ablation.json) (`hash-embedding-v1`, `top_k=5`, `rrf_k=60`)
- **End-to-End Resolution Benchmark:** [`reports/e2e_benchmark.md`](reports/e2e_benchmark.md) · [`reports/e2e_benchmark.json`](reports/e2e_benchmark.json) (`deterministic_pipeline_baseline`, `scripted-gold-baseline-v1` + `hash-embedding-v1`)

## CLI Commands

Run from `apps/api` with PostgreSQL 16 + `pgvector` (`DATABASE_URL`) and Docker available for `run_benchmark.py`:

```powershell
Set-Location apps/api

# 1. Verify (or regenerate / materialize) dataset manifests
.\.venv\Scripts\python.exe ..\..\evals\build_datasets.py --verify
.\.venv\Scripts\python.exe ..\..\evals\build_datasets.py --regenerate
.\.venv\Scripts\python.exe ..\..\evals\build_datasets.py --materialize-dir .\.eval_repos

# 2. Run 3-way Recall@5 retrieval ablation (vector vs lexical vs hybrid AST+RRF)
#    Default leaves PostgreSQL clean; pass --persist to write 3 rows to eval_runs.
.\.venv\Scripts\python.exe ..\..\evals\run_ablation.py --top-k 5 --rrf-k 60
.\.venv\Scripts\python.exe ..\..\evals\run_ablation.py --provider gemini --persist

# 3. Run end-to-end AgentOrchestrator + Docker sandbox benchmark
#    Default mode is deterministic_pipeline_baseline (scripted gold patches).
.\.venv\Scripts\python.exe ..\..\evals\run_benchmark.py --mode deterministic
.\.venv\Scripts\python.exe ..\..\evals\run_benchmark.py --mode live --provider gemini --persist

# 4. Seed (or clear) checked-in reports in eval_runs for the /evals dashboard
.\.venv\Scripts\python.exe ..\..\evals\seed_eval_runs.py
.\.venv\Scripts\python.exe ..\..\evals\seed_eval_runs.py --clear
```

## Offline vs. Live Provenance

- **Offline / deterministic (`hash-embedding-v1`, `deterministic_pipeline_baseline`):** Runs with zero external API keys to validate `pgvector` HNSW cosine search, PostgreSQL disjunctive `tsvector` search, RRF fusion, Confidence Gate checks, `AgentOrchestrator`, and hardened Docker Fail-to-Pass / Pass-to-Pass verification end to end. Estimated USD costs are computed using the `gemini-2.5-flash` pricing table. It is **not** a live autonomous LLM solve rate.
- **Live (`--provider gemini`, `--mode live`):** Requires `GEMINI_API_KEY` (and optionally `XAI_API_KEY` for Grok fallback). Produces live `gemini-embedding-001` dense retrieval metrics and autonomous LLM `Pass@1`.
