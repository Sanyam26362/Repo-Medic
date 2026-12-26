# RepoMedic — 9-Phase Engineering Roadmap & Exit Gates

> Work strictly within the active phase recorded in [`PROGRESS.md`](PROGRESS.md). Do not start a phase until the previous phase's Exit Gates pass.

---

## Phase 0 — Monorepo & Local Infrastructure
**Goal:** Establish universal agent grounding docs, monorepo skeleton, async FastAPI health API, worker stubs, Next.js 16 thin dashboard shell, and Docker Compose infrastructure.

**Deliverables:**
- `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, `docs/*`, `docs/adr/0001-modular-monolith-and-stack.md`, `evals/README.md`, `README.md`.
- `.gitattributes` (LF enforcement on Windows), `.gitignore`, `.env.example`.
- `apps/api`: `pyproject.toml`, `Dockerfile`, async Alembic scaffold (no business tables), `core/` (`config`, `logging`, `telemetry`, `db`, `redis`), 8 empty domain modules, `/healthz` and `/readyz`, `pytest` health tests.
- `apps/workers`: `Dockerfile`, `indexer_worker.py`, `agent_worker.py` (connectivity-check stubs).
- `apps/web`: Next.js 16 (App Router, TS, Tailwind, shadcn/ui, TanStack Query, `openapi-typescript`), sidebar shell, live `/healthz` & `/readyz` overview card, placeholder routes (`/repos`, `/runs`, `/evals`).
- `infra/postgres/init.sql` (`pgvector` extension), `infra/sandbox/Dockerfile.python-base`, `docker-compose.yml` (`postgres`, `redis`, `api`, `web`, optional `workers` profile).

**Exit Gates:**
- `ruff check`, `mypy`, and `pytest` pass inside `apps/api`.
- `npm run typecheck`, `npm run lint`, and `npm run build` pass inside `apps/web`.
- `docker compose config --quiet` and `docker compose --profile workers config --quiet` exit 0.
- `docs/PROGRESS.md` updated with exact outputs and environment caveats.

---

## Phase 1 — Data Model, State Machine & Async Event Backbone
**Goal:** Implement PostgreSQL schema, Alembic initial migration, explicit run state machine, transactional outbox, and Redis Streams producer/consumer backbone.

**Deliverables:**
- SQLAlchemy 2.0 async models and Alembic migration for core tables (`repositories`, `repo_snapshots`, `webhook_deliveries`, `issues`, `runs`, `run_steps`, `run_events`, `outbox_events`, `patches`, `pull_requests`, `eval_runs`).
- Explicit state machine validator enforcing legal transitions (`QUEUED → INDEXING → RETRIEVING → DIAGNOSING → PATCHING → VERIFYING → PR_CREATED`, terminal `FAILED`, `BUDGET_EXCEEDED`, `TIMED_OUT`, `LOW_CONFIDENCE`).
- Transactional outbox writer + relay + Redis Streams consumer group helpers (`XADD`, `XREADGROUP`, `XACK`, dead-letter/retry handling).
- REST endpoints for basic repos/runs inspection and stub webhook ingestion endpoint with idempotency key support.

**Exit Gates:**
- Alembic upgrade/downgrade cycle succeeds cleanly against PostgreSQL 16 + `pgvector`.
- Unit & integration tests cover every valid and invalid state transition, outbox atomicity, and duplicate delivery deduplication.
- Workers consume test jobs from Redis Streams and record `run_events`.

---

## Phase 2 — Repository Intelligence & Hybrid Retrieval
**Goal:** Build immutable commit-pinned repository indexing and hybrid AST + vector + lexical retrieval.

**Deliverables:**
- Commit-pinned snapshot cloning/fetching (strictly read-only storage, never executing target code).
- Tree-sitter AST chunker (`tree-sitter-python`) extracting functions, classes, methods, docstrings, and module headers.
- Symbol & reference extractor populating `code_symbols`.
- Embedding generation pipeline (`pgvector` index) + PostgreSQL `tsvector` GIN index.
- Hybrid retrieval service implementing **Reciprocal Rank Fusion (RRF)** with selectable modes (`vector`, `lexical`, `hybrid`).

**Exit Gates:**
- Re-indexing the same `commit_sha` is idempotent.
- Retrieval tests verify deterministic commit-SHA isolation (queries never leak chunks from a different `commit_sha`).
- Small fixture repo validates AST chunk boundaries, symbol lookup, reference lookup, and RRF ranking.

---

## Phase 3 — Controlled Tooling & Agent Orchestration Engine
**Goal:** Implement the 8 typed Pydantic v2 tools and the bounded, guardrailed agent orchestrator.

**Deliverables:**
- Tool registry implementing `search_code`, `get_file`, `get_symbol`, `get_references`, `apply_patch`, `inspect_diff`, `run_tests`, `run_command` (allowlisted only; mocked sandbox adapter for unit testing prior to Phase 4).
- LLM provider abstraction with token & USD cost accounting per call.
- Guardrails: `max_steps = 15`, hard per-issue USD/token budget, wall-clock timeout, duplicate tool-call loop detector, structured Root-Cause Confidence Gate, `<untrusted_data>` framing.
- Full `run_steps` and `run_events` persistence.

**Exit Gates:**
- Automated tests prove: duplicate loop triggers early stop, budget overrun transitions to `BUDGET_EXCEEDED`, timeout transitions to `TIMED_OUT`, low confidence transitions to `LOW_CONFIDENCE` without patching, and prompt-injection payloads remain wrapped in `<untrusted_data>`.

---

## Phase 4 — Hardened Docker Sandbox & Verification Engine
**Goal:** Execute untrusted repository code and patches exclusively inside hardened ephemeral Docker containers with two-stage verification.

**Deliverables:**
- Static diff validator blocking protected files (`.github/workflows/`, `Dockerfile*`, `.env*`, escaping paths).
- Docker SDK sandbox runner enforcing `network_mode="none"`, non-root UID, `read_only=True`, capped `tmpfs`, `cap_drop=["ALL"]`, `no-new-privileges`, CPU/RAM/PID/timeout limits, zero socket mount, zero app secrets.
- Two-stage verification pipeline: **Fail-to-Pass** (repro fails unpatched, passes patched) and **Pass-to-Pass** (no existing test regressions).
- Structured log truncation & artifact capture for PR and UI inspection.

**Exit Gates:**
- Integration tests prove: network access fails inside sandbox, writes outside allowed workspace/tmpfs fail, secret env vars are absent, timeout kills runaway tests, protected-file diffs are rejected, and Fail-to-Pass + Pass-to-Pass verdicts accurately classify passing and regressing patches.

---

## Phase 5 — GitHub Integration & Evidence-Backed PR Pipeline
**Goal:** Connect end-to-end GitHub App webhooks and automated evidence-backed PR creation.

**Deliverables:**
- GitHub App JWT/installation token manager + HMAC-SHA256 webhook signature verification (`X-Hub-Signature-256`) + delivery ID idempotency.
- Branch creation from pinned `commit_sha`, commit validated patch + reproduction test, open evidence-backed PR (root cause, diff summary, Fail-to-Pass & Pass-to-Pass logs, confidence & cost audit trail).
- Webhook tracking for PR status changes (merged, closed, checks failed).

**Exit Gates:**
- Invalid HMAC signatures rejected with `401`.
- Duplicate delivery IDs processed once.
- End-to-end dry-run / sandbox test repo produces a clean PR referencing exact `commit_sha` and complete verification evidence.

---

## Phase 6 — Real-Time Observability & Next.js Dashboard
**Goal:** Deliver live SSE streaming and the 4 focused views in the Next.js 16 dashboard.

**Deliverables:**
- FastAPI `EventSourceResponse` endpoint (`GET /api/runs/{run_id}/events`) with `Last-Event-ID` Postgres replay + Redis Pub/Sub live tailing + deduplication.
- `npm run gen:api` generating strongly typed TypeScript contracts from FastAPI OpenAPI.
- 4 dashboard views:
  1. **Repositories & Runs** (`/repos`, `/runs`)
  2. **Live Run Trace** (`/runs/[id]` — state machine progression, tool call timeline, token/USD meter)
  3. **Diff & Verification Inspector** (unified diff viewer, static validation checks, Fail-to-Pass / Pass-to-Pass logs)
  4. **Benchmark Dashboard** (`/evals` — wired to eval runs API)

**Exit Gates:**
- Zero DB/ORM/Redis/LLM code inside `apps/web`.
- Reconnecting SSE with `Last-Event-ID` replays missed events without gaps or duplicates.
- Frontend `typecheck`, `lint`, and `build` pass cleanly.

---

## Phase 7 — Security Hardening, Failure Testing & Reliability Drills
**Goal:** Red-team the sandbox, agent guardrails, webhook handling, and crash recovery.

**Deliverables:**
- Adversarial prompt-injection test suite (malicious issue bodies, READMEs, code comments).
- Container breakout / fork-bomb / memory-exhaustion / symlink-escape / secret-leak test suite.
- Worker kill & restart recovery drills verifying Redis Streams `XAUTOCLAIM` and state machine idempotency.
- Rate limits, structured alert hooks, and OpenTelemetry trace export verification.

**Exit Gates:**
- 100% of security and adversarial test cases pass.
- Killed worker recovers in-flight job without duplicate PRs or corrupted state.

---

## Phase 8 — Benchmarking, Ablation Study & Portfolio Packaging
**Goal:** Quantify retrieval and end-to-end resolution quality and finalize documentation.

**Deliverables:**
- Curated 30–40 Python Pytest issue suite + SWE-bench Lite subset inside `evals/`.
- Automated 3-way `Recall@5` ablation study (vector-only vs lexical-only vs hybrid AST+RRF).
- End-to-end metrics report: `Pass@1`, patch success rate, regression rate, median/p95 resolution time, token & USD cost per issue.
- Results rendered in the Benchmark Dashboard (`/evals`) and summarized in root `README.md` with architecture diagrams and reproducible run instructions.

**Exit Gates:**
- Reproducible benchmark script produces checked-in summary report.
- All quality gates across backend, workers, frontend, and Docker Compose pass cleanly.
