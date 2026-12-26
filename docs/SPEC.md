# RepoMedic — Product & Engineering Specification

> **Status:** Canonical v1 Specification (Phase 0 Baseline — no Phases 1–8 business logic implemented yet).  
> **See also:** [`../AGENTS.md`](../AGENTS.md), [`ARCHITECTURE.md`](ARCHITECTURE.md), [`PHASES.md`](PHASES.md).

## 1. Problem Statement & v1 Scope

Engineering teams spend substantial time triaging reproducible bugs, locating the relevant code paths, writing regression tests, applying minimal fixes, and verifying no existing tests break. RepoMedic automates this loop as a **deterministic engineering system first and an AI application second**.

- **v1 Target Scope:** Python repositories using **Pytest** as the test runner.
- **Core Guarantee:** Every index, retrieval query, patch, and verification run is pinned to an immutable `commit_sha`, executed inside a hardened network-isolated Docker sandbox, and backed by concrete test evidence before a pull request is opened.

## 2. End-to-End Core Lifecycle

1. **Webhook Ingestion & Outbox Dispatch**
   - Receive GitHub webhooks (`issues`, `pull_request`, etc.).
   - Verify HMAC-SHA256 signature (`X-Hub-Signature-256`) and enforce idempotency via delivery ID (`X-GitHub-Delivery`).
   - Persist event + outbox row atomically in PostgreSQL (**Transactional Outbox**), then publish to **Redis Streams**.
2. **Commit-Pinned Repository Indexing**
   - Pin snapshot to the exact `commit_sha`.
   - Parse Python source files with **Tree-sitter (`tree-sitter-python`)** AST chunking (functions, classes, methods, module headers — never naive fixed-token chunking).
   - Extract symbol definitions and references.
   - Index dense embeddings (`pgvector`) and lexical vectors (`tsvector`), retrieving candidates via **Reciprocal Rank Fusion (RRF)**.
3. **Deterministic Agent Orchestration**
   - Driven by an explicit PostgreSQL-backed state machine (not an unbounded loop):
     - Happy path: `QUEUED → INDEXING → RETRIEVING → DIAGNOSING → PATCHING → VERIFYING → PR_CREATED`
     - Terminal failure states: `FAILED`, `BUDGET_EXCEEDED`, `TIMED_OUT`, `LOW_CONFIDENCE`
   - Calls only the 8 typed, Pydantic v2-validated tools below.
   - Passes a structured **Root-Cause Confidence Gate** before entering `PATCHING`.
4. **Hardened Sandbox Execution & Two-Stage Verification**
   - Apply static diff validation (reject protected files such as `.github/workflows/`, `Dockerfile`, `.env*`).
   - Run **Fail-to-Pass** and **Pass-to-Pass** verification inside ephemeral Docker containers with zero network, non-root user, read-only rootfs, and zero secrets.
5. **Evidence-Backed GitHub PR Creation**
   - Create branch from the pinned `commit_sha`.
   - Commit the validated minimal patch plus reproduction test.
   - Open a PR summarizing root cause, diff, fail-to-pass & pass-to-pass logs, confidence score, and token/USD cost audit trail.
   - Track subsequent PR lifecycle events via webhooks.
6. **Live Observability Dashboard**
   - FastAPI native SSE (`EventSourceResponse`) backed by PostgreSQL event replay + Redis Pub/Sub.
   - Thin Next.js 16 dashboard with 4 focused views: **Repositories & Runs**, **Live Run Trace**, **Diff & Verification Inspector**, and **Benchmark Dashboard**.
7. **Evaluation & Benchmarking**
   - Reproducible harness covering 30–40 Python issues plus a SWE-bench Lite subset.

## 3. Controlled Tool Contracts (Phase 3 Implementation)

All tools use strict **Pydantic v2** input and output schemas, record structured audit entries (`run_steps`), and operate strictly on the pinned `commit_sha`.

| Tool | Purpose | Key Input Fields | Key Output Fields | Guardrails |
| :--- | :--- | :--- | :--- | :--- |
| `search_code` | Hybrid AST + dense + lexical RRF search over pinned snapshot | `snapshot_id`, `commit_sha`, `query`, `top_k` (capped), `mode` (`hybrid` / `vector` / `lexical`), optional `path_prefix` | Ranked list of `{chunk_id, file_path, start_line, end_line, symbol_name, snippet, rrf_score, vector_rank, lexical_rank}` | Read-only; snippets wrapped in `<untrusted_data>`; pinned to `commit_sha` |
| `get_file` | Read line-bounded contents of a file from pinned snapshot | `snapshot_id`, `commit_sha`, `file_path`, `start_line`, `end_line` | `{file_path, commit_sha, start_line, end_line, total_lines, content, truncated}` | Path traversal blocked; max line window enforced; output wrapped in `<untrusted_data>` |
| `get_symbol` | Fetch AST definition and metadata for a symbol | `snapshot_id`, `commit_sha`, `symbol_name`, optional `file_path` | Matching definitions `{symbol_name, kind, file_path, start_line, end_line, signature, docstring, body}` | Read-only; exact snapshot pin; `<untrusted_data>` framing |
| `get_references` | Find symbol usages/call sites in pinned snapshot | `snapshot_id`, `commit_sha`, `symbol_name`, `max_results` | List of `{file_path, line, enclosing_symbol, context}` | Read-only; capped result count; `<untrusted_data>` framing |
| `apply_patch` | Stage a unified diff against the isolated run workspace | `run_id`, `commit_sha`, `unified_diff`, `target_files`, `rationale` | `{applied, files_changed, hunks_applied, rejected_paths, validation_errors, diff_sha256}` | Only allowed after Confidence Gate passes; static protected-file denylist; size limits; never writes to host repo |
| `inspect_diff` | Inspect current staged diff and stat summary for a run | `run_id`, `commit_sha`, optional `file_path` | `{diff, files_changed, additions, deletions, protected_violations}` | Read-only against run's isolated patch state |
| `run_tests` | Run Pytest targets inside the hardened Docker sandbox | `run_id`, `commit_sha`, `stage` (`repro_base` / `repro_patched` / `regression`), `test_paths` or `pytest_args` (allowlisted flags only), `timeout_seconds` | `{exit_code, passed, failed, errors, duration_ms, stdout_tail, stderr_tail, timed_out}` | Ephemeral container (`network_mode="none"`, non-root, `read_only=True`, no secrets); bounded output and timeout |
| `run_command` | Execute a strictly allowlisted diagnostic command in sandbox | `run_id`, `commit_sha`, `command` (enum/allowlist, e.g., `pytest`, `python -m py_compile`, `git diff`, `git status`), `args` (validated) | `{exit_code, stdout_tail, stderr_tail, duration_ms, timed_out}` | **No `shell=True`**; strict command & arg allowlist; executed only inside hardened sandbox container |

## 4. Agent Guardrails

| Guardrail | Default / Rule | Purpose |
| :--- | :--- | :--- |
| Step Budget | `max_steps = 15` (configurable per run) | Prevents runaway loops; transitions run to `BUDGET_EXCEEDED` when exhausted |
| Cost & Token Budget | Hard per-issue max input/output tokens and USD ceiling | Prevents runaway LLM spend; transitions to `BUDGET_EXCEEDED` |
| Wall-Clock Timeout | Hard per-run & per-sandbox-command timeout | Prevents hung runs; transitions to `TIMED_OUT` |
| Duplicate Tool-Call Detector | Hash `(tool_name, canonical_args)`; flag/abort repeated identical calls | Breaks degenerate LLM retry loops deterministically |
| Root-Cause Confidence Gate | Structured Pydantic assessment (`root_cause`, `evidence_refs`, `affected_files`, `confidence_score`, `reproduction_plan`) required before `PATCHING` | Below threshold transitions cleanly to `LOW_CONFIDENCE` instead of guessing patches |
| Prompt-Injection Isolation | Wrap all external/repo text (issues, comments, READMEs, code, test logs) inside `<untrusted_data>` delimiters | Prevents untrusted instructions from overriding system rules or tool permissions |

## 5. Security Threat–Mitigation Matrix

| Threat | Mitigation |
| :--- | :--- |
| **Prompt injection** via GitHub issues, comments, READMEs, or source files | `<untrusted_data>` framing; strict system/data separation; Pydantic-validated tool schemas; static policy checks independent of LLM output |
| **Untrusted code execution / container escape** | No host execution; ephemeral Docker container per run/test; non-root user (`sandbox`, UID `10001`); `cap_drop=["ALL"]`; `no-new-privileges`; `read_only=True` rootfs; capped `tmpfs`; CPU/RAM/PID limits; zero host Docker socket mount |
| **Secret exfiltration** | Strict split between `AppSettings` and `SandboxSettings`; zero app/DB/Redis/LLM/GitHub secrets injected into sandbox containers |
| **Network exfiltration / SSRF** | Sandbox runs with `network_mode="none"`; no outbound access during repo test execution |
| **Protected-file / CI tampering** | Static diff validator rejects modifications to `.github/workflows/`, `Dockerfile*`, `.env*`, and configured protected globs before verification or PR creation |
| **Webhook spoofing & replay** | HMAC-SHA256 verification using constant-time comparison + unique `X-GitHub-Delivery` deduplication in PostgreSQL |
| **Runaway loops & cost attacks** | Explicit state machine, `max_steps = 15`, hard token/USD budget, duplicate tool-call detector, strict per-command and per-run timeouts |
| **Path traversal & symlink escape** | Canonical path resolution bounded to workspace root; reject `..` segments and escaping symlinks |

## 6. Two-Stage Verification Definitions

A patch is eligible for `PR_CREATED` **only** when both stages pass against the exact pinned `commit_sha`:

1. **Fail-to-Pass (Reproduction Proof):**
   - Run the generated or issue-provided reproduction test against the **unpatched** pinned `commit_sha` → **must fail** (proves the test reproduces the bug).
   - Run the same reproduction test against the **patched** pinned `commit_sha` → **must pass** (proves the patch fixes the bug).
2. **Pass-to-Pass (Regression Proof):**
   - Run the repository's existing relevant/full Pytest suite against the **patched** pinned `commit_sha` → **must have zero new failures / zero regressions** compared to the unpatched baseline.

## 7. Evaluation & Benchmarking Metrics (Phase 8)

- **Dataset:** 30–40 curated Python Pytest issues + a reproducible **SWE-bench Lite** subset.
- **Retrieval Ablation (`Recall@5`):** 3-way comparison on identical pinned commits and ground-truth file/symbol targets:
  1. Vector-only (`pgvector` cosine similarity)
  2. Lexical-only (`tsvector` BM25/ts_rank)
  3. Hybrid AST + RRF (`tree-sitter-python` AST chunks + `pgvector` + `tsvector` fused via Reciprocal Rank Fusion)
- **End-to-End Resolution Metrics:**
  - `Pass@1` (resolved on first attempt with both Fail-to-Pass and Pass-to-Pass passing)
  - Patch success rate (% of runs producing a statically valid, applicable patch)
  - Regression rate (% of patched runs introducing Pass-to-Pass failures)
  - Resolution time (median & p95 wall-clock seconds)
  - Token usage & USD cost per issue (total, diagnosing, patching, verifying)
