# RepoMedic

**Autonomous GitHub Issue-to-PR Engineering System** — built as a deterministic engineering system first and an AI application second.

> **v1 Scope:** Python repositories using **Pytest**.  
> **Status:** **v1.0 Complete — All Phases (0–8) Exit Gates Verified.**  
> **Agent Grounding:** Always read [`AGENTS.md`](AGENTS.md) and [`docs/PROGRESS.md`](docs/PROGRESS.md) before modifying code.

---

## Core Engineering Guarantees

- **Immutable Commit-SHA Pinning:** Every index snapshot, retrieval query, patch, and test run binds to an exact 40-char `commit_sha`.
- **Zero Untrusted Host Execution:** Target repository code and generated patches execute exclusively inside ephemeral, hardened, network-isolated Docker containers.
- **Strict Modular Monolith Boundary:** Shared domain logic lives in `apps/api/src/repomedic/modules/` and is imported directly by `apps/workers/`. `apps/web` (Next.js 16) is a thin UI client only — zero DB clients, ORMs, Redis, webhook handlers, or LLM calls.
- **Evidence-Backed PRs Only:** A patch advances to `PR_CREATED` only after passing static diff validation, **Fail-to-Pass** reproduction proof, and **Pass-to-Pass** regression verification.

---

## System Architecture

```mermaid
flowchart LR
    GH["GitHub Webhooks & App API"] -->|"HMAC-SHA256 + Delivery ID"| API["FastAPI API (apps/api)"]
    WEB["Next.js 16 Dashboard (apps/web)"] -->|"REST + SSE (OpenAPI-typed)"| API

    API -->|"SQLAlchemy 2.0 async"| PG[("PostgreSQL 16 (pgvector + tsvector)")]
    API -->|"Pub/Sub + Rate Limits"| REDIS[("Redis 7 (Streams + Pub/Sub)")]

    OUTBOX["Transactional Outbox Relay"] -->|"FOR UPDATE SKIP LOCKED"| PG
    OUTBOX -->|"XADD"| REDIS

    IDX["Indexer Worker (indexer_worker.py)"] -->|"XREADGROUP / XAUTOCLAIM"| REDIS
    AGT["Agent Worker (agent_worker.py)"] -->|"XREADGROUP / XAUTOCLAIM"| REDIS

    IDX --> PG
    AGT --> PG
    AGT -->|"Publish run_events"| REDIS
    AGT -->|"Docker SDK (network_mode=none)"| SBX["Hardened Sandbox (infra/sandbox)"]
    AGT -->|"Git Data API + PR"| GH
```

### Explicit PostgreSQL-Backed Run State Machine

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> INDEXING
    INDEXING --> RETRIEVING
    RETRIEVING --> DIAGNOSING
    DIAGNOSING --> PATCHING : "Confidence Gate Passed"
    DIAGNOSING --> LOW_CONFIDENCE : "Below Threshold"
    PATCHING --> VERIFYING : "Static Diff Valid"
    VERIFYING --> PR_CREATED : "Fail-to-Pass & Pass-to-Pass OK"
    VERIFYING --> DIAGNOSING : "Recoverable Failure (within budget)"

    QUEUED --> FAILED
    INDEXING --> FAILED
    RETRIEVING --> FAILED
    DIAGNOSING --> FAILED
    PATCHING --> FAILED
    VERIFYING --> FAILED

    QUEUED --> TIMED_OUT
    INDEXING --> TIMED_OUT
    RETRIEVING --> TIMED_OUT
    DIAGNOSING --> TIMED_OUT
    PATCHING --> TIMED_OUT
    VERIFYING --> TIMED_OUT

    DIAGNOSING --> BUDGET_EXCEEDED
    PATCHING --> BUDGET_EXCEEDED
    VERIFYING --> BUDGET_EXCEEDED

    PR_CREATED --> [*]
    FAILED --> [*]
    BUDGET_EXCEEDED --> [*]
    TIMED_OUT --> [*]
    LOW_CONFIDENCE --> [*]
```

---

## Security & Reliability Hardening

- **Prompt-Injection Isolation:** All untrusted external text (issue title/body, READMEs, source code, diffs, test logs) is wrapped inside `<untrusted_data source="...">...</untrusted_data>` delimiters with case-insensitive tag neutralization.
- **8 Controlled Pydantic v2 Tools:** `search_code`, `get_file`, `get_symbol`, `get_references`, `apply_patch`, `inspect_diff`, `run_tests`, and `run_command` — all strictly typed (`extra="forbid"`), allowlisted, and guarded by `max_steps=15`, token/USD ceilings, wall-clock timeout, duplicate tool-call loop detection, and the Root-Cause Confidence Gate.
- **Hardened Docker Sandbox (`infra/sandbox/Dockerfile.python-base`):** `network_mode="none"`, non-root UID/GID `10001:10001`, `read_only=True` rootfs, capped `noexec,nosuid,nodev` `/tmp` `tmpfs`, `cap_drop=["ALL"]`, `no-new-privileges:true`, `memswap_limit == mem_limit`, `pids_limit`, zero Docker socket mount, zero app secrets, and static pre-flight blocking `.git/**`, `.github/workflows/**`, `Dockerfile*`, and `.env*`.
- **Crash Recovery & Idempotency:** Two-phase transactional outbox relay + Redis Streams `XREADGROUP`, post-commit `XACK`, `XAUTOCLAIM` recovery (verified with real OS `proc.kill()` drills), and idempotent GitHub webhook `delivery_id` + PR adoption.
- **Production Operations:** Atomic Redis Lua fixed-window rate limits + bounded SSE connection caps (`429` + `Retry-After`), recursive secret-redacting structured alert hooks (`StructuredLogAlertSink` + optional `WebhookAlertSink`), and OpenTelemetry OTLP/HTTP trace export across API and both workers.

---

## Benchmark & Ablation Results (`repomedic-curated-python-36`)

Reproducible reports are checked in under [`evals/reports/`](evals/reports/) and documented in [`evals/README.md`](evals/README.md).

### 1. 3-Way `Recall@5` Retrieval Ablation ([`retrieval_ablation.md`](evals/reports/retrieval_ablation.md))

> **Provenance:** Generated with offline deterministic `hash-embedding-v1` (`top_k=5`, `rrf_k=60`, no live API key). Re-run with `GEMINI_API_KEY` and `--provider gemini` to measure dense semantic `gemini-embedding-001`.

| Mode | Cases | Recall@1 | Recall@5 (File) | Recall@5 (Symbol) | MRR@5 | Degraded | Median (ms) | p95 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `vector` | 36 | 58.3% | 100.0% (36/36) | 97.2% (35/36) | 0.759 | 0 | 5.8 | 8.0 |
| `lexical` | 36 | 94.4% | 100.0% (36/36) | 100.0% (36/36) | 0.968 | 0 | 5.0 | 7.6 |
| `hybrid` | 36 | 86.1% | 100.0% (36/36) | 100.0% (36/36) | 0.921 | 0 | 7.0 | 8.4 |

### 2. End-to-End Resolution Benchmark ([`e2e_benchmark.md`](evals/reports/e2e_benchmark.md))

> **Provenance Notice (`deterministic_pipeline_baseline`):** Runs the full live PostgreSQL + Tree-sitter + hybrid RRF + Confidence Gate + `AgentOrchestrator` + hardened Docker sandbox two-stage verification pipeline using scripted gold patches (`scripted-gold-baseline-v1` + `hash-embedding-v1`; estimated USD from `gemini-2.5-flash` pricing). This is **NOT** a live autonomous LLM solve rate. Run `evals/run_benchmark.py --mode live` with `GEMINI_API_KEY` or `XAI_API_KEY` to measure live LLM `Pass@1`.

| Metric | Value |
| :--- | :---: |
| Cases Evaluated | 36 |
| `Pass@1` | 100.0% (36/36) |
| Patch Success Rate | 100.0% (36/36) |
| Regression Rate (of patched) | 0.0% (0/36) |
| Median / p95 Resolution Time | 7.17s / 9.60s |
| Avg Tokens / Issue | 3310.0 (total: 119160) |
| Avg Cost / Issue (USD) | `$0.0020` (total: `$0.0720`) |

---

## Quickstart

### 1. Environment Configuration
```powershell
Copy-Item .env.example .env
```

### 2. Full Stack via Docker Compose
```powershell
docker compose config --quiet
docker compose --profile workers config --quiet
docker compose up --build

# Include indexer-worker and agent-worker with shared snapshot_cache volume
docker compose --profile workers up --build
```
- API & OpenAPI: `http://localhost:8000` (`/healthz`, `/readyz`, `/docs`)
- Dashboard: `http://localhost:3000` (`/`, `/repos`, `/runs`, `/evals`)

### 3. Build Hardened Sandbox Image
```powershell
docker build -f infra/sandbox/Dockerfile.python-base -t repomedic-sandbox-python:latest .
```

### 4. Local Backend & Workers (`apps/api`, `apps/workers`)
```powershell
cd apps/api
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\alembic.exe upgrade head
.\.venv\Scripts\uvicorn.exe repomedic.main:app --reload --port 8000

# Worker readiness checks
.\.venv\Scripts\python.exe ..\workers\indexer_worker.py --check
.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check
```

### 5. Local Frontend & Seeding `/evals` (`apps/web`, `evals`)
```powershell
cd apps/web
npm install
npm run dev

# Optionally seed the checked-in Phase 8 reports into PostgreSQL eval_runs
cd ..\api
.\.venv\Scripts\python.exe ..\..\evals\seed_eval_runs.py
# Remove seeded rows when done
.\.venv\Scripts\python.exe ..\..\evals\seed_eval_runs.py --clear
```

### 6. Quality Gates
```powershell
# Backend & workers
cd apps/api
.\.venv\Scripts\ruff.exe check src tests alembic ..\workers ..\..\evals
.\.venv\Scripts\mypy.exe src tests
.\.venv\Scripts\mypy.exe ..\workers
.\.venv\Scripts\pytest.exe -q -m "not integration"
.\.venv\Scripts\pytest.exe -q   # full live Postgres + Redis + Docker suite

# Frontend
cd ..\web
npm run typecheck
npm run lint
npm run build
```

---

## Documentation Index

| Document | Purpose |
| :--- | :--- |
| [`AGENTS.md`](AGENTS.md) | Universal single source of truth & non-negotiable architectural rules |
| [`docs/SPEC.md`](docs/SPEC.md) | Product spec, 8 tool contracts, guardrails, threat model & eval metrics |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Modular monolith boundaries, DB schema, state machine, outbox/SSE/sandbox flows |
| [`docs/PHASES.md`](docs/PHASES.md) | 9-phase roadmap (Phase 0–8) with deliverables and exit gates |
| [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md) | Python, TypeScript/Next.js, Git/Windows LF, and ADR standards |
| [`docs/PROGRESS.md`](docs/PROGRESS.md) | Complete engineering log and verification record |
| [`docs/adr/`](docs/adr/) | Architecture Decision Records (0001–0003) |
| [`evals/README.md`](evals/README.md) | Datasets, benchmark CLIs, and report provenance |

---

## Phase Roadmap

- [x] **Phase 0:** Monorepo & Local Infrastructure
- [x] **Phase 1:** Data Model, State Machine & Async Event Backbone
- [x] **Phase 2:** Repository Intelligence & Hybrid Retrieval
- [x] **Phase 3:** Controlled Tooling & Agent Orchestration Engine
- [x] **Phase 4:** Hardened Docker Sandbox & Verification Engine
- [x] **Phase 5:** GitHub Integration & Evidence-Backed PR Pipeline
- [x] **Phase 6:** Real-Time Observability & Next.js Dashboard
- [x] **Phase 7:** Security Hardening, Failure Testing & Reliability Drills
- [x] **Phase 8:** Benchmarking, Ablation Study & Portfolio Packaging
