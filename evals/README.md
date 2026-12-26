# RepoMedic — Evaluation & Benchmarking Harness (Phase 8 Placeholder)

> **Status:** Not yet implemented. See [`../docs/PHASES.md`](../docs/PHASES.md) (Phase 8) and [`../docs/SPEC.md`](../docs/SPEC.md) (Section 7).

This directory will house the reproducible Phase 8 benchmark suite:

- **Dataset:** 30–40 curated Python Pytest issues plus a **SWE-bench Lite** subset, each pinned to an exact `commit_sha`.
- **3-Way Retrieval Ablation (`Recall@5`):**
  1. Vector-only (`pgvector`)
  2. Lexical-only (`tsvector`)
  3. Hybrid AST + RRF (`tree-sitter-python` + `pgvector` + `tsvector` + Reciprocal Rank Fusion)
- **End-to-End Resolution Metrics:**
  - `Pass@1` (Fail-to-Pass + Pass-to-Pass verified)
  - Patch success rate
  - Regression rate
  - Resolution time (median & p95)
  - Token usage & USD cost per issue

Do not add benchmark scripts or LLM calls here until Phase 8 begins.
