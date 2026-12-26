# RepoMedic

**Autonomous GitHub Issue-to-PR Engineering Agent** — built as a deterministic engineering system first and an AI application second.

> **v1 Scope:** Python repositories using **Pytest**.  
> **Agent Grounding:** Always read [`AGENTS.md`](AGENTS.md) and [`docs/PROGRESS.md`](docs/PROGRESS.md) before modifying code.

---

## Architecture Summary

RepoMedic follows a **modular monolith** architecture with a strict frontend/backend boundary:

- **API (`apps/api`):** FastAPI + Python 3.12+ + Pydantic v2 + async SQLAlchemy 2.0 (`pgvector` + `tsvector`) + Redis Streams/Pub/Sub + native SSE. Shared domain logic lives under `apps/api/src/repomedic/modules/` (`repos`, `issues`, `runs`, `indexing`, `agent`, `sandbox`, `github`, `evals`).
- **Workers (`apps/workers`):** `indexer_worker.py` and `agent_worker.py` importing domain code directly from `repomedic`.
- **Dashboard (`apps/web`):** Thin Next.js 16 (App Router) + TypeScript + Tailwind CSS + shadcn/ui + TanStack Query client. Communicates exclusively with FastAPI REST + SSE.
- **Sandbox (`infra/sandbox`):** Hardened non-root `python:3.12-slim` + `pytest` base image (`network_mode="none"`, `read_only=True`, `cap_drop=["ALL"]`, `no-new-privileges`, capped `tmpfs`, zero secrets).

```text
GitHub Webhook (HMAC + idempotent)
  → PostgreSQL Transactional Outbox → Redis Streams
  → Commit-pinned AST + pgvector + tsvector + RRF indexing
  → Explicit Postgres State Machine (QUEUED → INDEXING → RETRIEVING → DIAGNOSING → PATCHING → VERIFYING → PR_CREATED)
  → Hardened Docker Sandbox (Fail-to-Pass & Pass-to-Pass)
  → Evidence-backed GitHub PR + Live SSE Dashboard
```

## Documentation

| Document | Purpose |
| :--- | :--- |
| [`AGENTS.md`](AGENTS.md) | Universal single source of truth & non-negotiable rules |
| [`docs/SPEC.md`](docs/SPEC.md) | Full product spec, 8 tool contracts, guardrails, threat model & eval metrics |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | System boundaries, DB schema overview, state machine, outbox/SSE/sandbox flows |
| [`docs/PHASES.md`](docs/PHASES.md) | 9-phase engineering roadmap (Phase 0–8) with Exit Gates |
| [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md) | Python, TypeScript/Next.js, Git, and ADR standards |
| [`docs/PROGRESS.md`](docs/PROGRESS.md) | Living handoff tracker with exact status and next task |
| [`docs/adr/0001-modular-monolith-and-stack.md`](docs/adr/0001-modular-monolith-and-stack.md) | Key architectural rationale |

## Quickstart

### 1. Environment Configuration
```powershell
Copy-Item .env.example .env
```

### 2. Full Stack via Docker Compose
```powershell
docker compose config --quiet
docker compose up --build

# Include background worker stubs
docker compose --profile workers up --build
```
- API: `http://localhost:8000` (`/healthz`, `/readyz`, `/docs`)
- Dashboard: `http://localhost:3000`

### 3. Local Backend (`apps/api`)
```powershell
cd apps/api
# Preferred (if uv is installed): uv sync --all-extras && uv run uvicorn repomedic.main:app --reload
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\uvicorn.exe repomedic.main:app --reload --port 8000
```

### 4. Local Frontend (`apps/web`)
```powershell
cd apps/web
npm install
npm run dev
```

## Phase Roadmap

- [x] **Phase 0:** Monorepo & Local Infrastructure *(verified — see `docs/PROGRESS.md`)*
- [ ] **Phase 1:** Data Model, State Machine & Async Event Backbone
- [ ] **Phase 2:** Repository Intelligence & Hybrid Retrieval
- [ ] **Phase 3:** Controlled Tooling & Agent Orchestration Engine
- [ ] **Phase 4:** Hardened Docker Sandbox & Verification Engine
- [ ] **Phase 5:** GitHub Integration & Evidence-Backed PR Pipeline
- [ ] **Phase 6:** Real-Time Observability & Next.js Dashboard
- [ ] **Phase 7:** Security Hardening, Failure Testing & Reliability Drills
- [ ] **Phase 8:** Benchmarking, Ablation Study & Portfolio Packaging
