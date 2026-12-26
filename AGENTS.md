# AGENTS.md — RepoMedic Universal Single Source of Truth

> Every coding agent (Cursor, Claude Code, Codex, Antigravity, Gemini CLI, GitHub Copilot) **must** read this file and [`docs/PROGRESS.md`](docs/PROGRESS.md) before making any change in this repository.

## 1. Project Overview

**RepoMedic** is an autonomous GitHub Issue-to-PR engineering system scoped to **Python repositories using Pytest** for v1. It is designed as a **deterministic engineering system first and an AI application second**.

- **Core workflow:** GitHub Webhook (HMAC-verified + idempotent) → PostgreSQL Transactional Outbox → Redis Streams → commit-pinned AST+hybrid indexing (`tree-sitter-python` + `pgvector` + `tsvector` + RRF) → explicit Postgres-backed state machine (`QUEUED → INDEXING → RETRIEVING → DIAGNOSING → PATCHING → VERIFYING → PR_CREATED`, terminal failure states `FAILED`, `BUDGET_EXCEEDED`, `TIMED_OUT`, `LOW_CONFIDENCE`) → hardened Docker sandbox (fail-to-pass & pass-to-pass verification) → evidence-backed GitHub PR → live FastAPI SSE + Next.js observability dashboard.
- **Canonical docs:**
  - [`docs/SPEC.md`](docs/SPEC.md) — product spec, 8 tool contracts, guardrails, threat model, verification & eval metrics.
  - [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — modular monolith boundaries, DB schema overview, state machine, outbox/SSE/sandbox flows.
  - [`docs/PHASES.md`](docs/PHASES.md) — 9-phase roadmap (Phase 0–8) with deliverables and exit gates.
  - [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md) — Python, TypeScript/Next.js, Git, and ADR conventions.
  - [`docs/PROGRESS.md`](docs/PROGRESS.md) — living handoff tracker (current phase, verification results, next task).
  - [`docs/adr/`](docs/adr/) — Architecture Decision Records.

## 2. Tech Stack

- **Backend (`apps/api`):** Python 3.12+, FastAPI, Pydantic v2, `pydantic-settings`, SQLAlchemy 2.0 (async) + `asyncpg`, Alembic, `pgvector`, `redis`, `httpx`, `structlog`, OpenTelemetry, managed via `uv` (compatible with standard `pip`/`.venv`).
- **Workers (`apps/workers`):** Python 3.12+ processes (`indexer_worker.py`, `agent_worker.py`) importing domain code from `apps/api/src/repomedic/`.
- **Data & Messaging:** PostgreSQL 16 (`pgvector` + `tsvector` full-text search), Redis 7 (Streams + Pub/Sub, AOF enabled).
- **Frontend (`apps/web`):** Next.js 16 (App Router), TypeScript (strict), Tailwind CSS, shadcn/ui, TanStack Query, `lucide-react`, `openapi-typescript`.
- **Sandbox (`infra/sandbox`):** Hardened ephemeral Docker containers (`python:3.12-slim` + `pytest`, non-root user, `network_mode="none"`, `read_only=True`).
- **Quality Gates:** `ruff`, `mypy --strict`, `pytest` (`pytest-asyncio`) on backend; `tsc --noEmit`, `eslint`, `next build` on frontend; `docker compose config` for infra.

## 3. Monorepo Folder Map

```text
Repo-Issue-AI/
├── AGENTS.md                        # Universal source of truth (this file)
├── CLAUDE.md                        # Pointer to AGENTS.md & docs/PROGRESS.md
├── README.md                        # Project overview, quickstart, phase checklist
├── .gitignore
├── .gitattributes                   # LF line endings for Docker/Linux/source on Windows
├── .env.example
├── docker-compose.yml               # postgres, redis, api, web (+ workers profile)
├── .github/
│   └── copilot-instructions.md      # Pointer to AGENTS.md & docs/PROGRESS.md
├── docs/
│   ├── SPEC.md
│   ├── ARCHITECTURE.md
│   ├── PHASES.md
│   ├── CONVENTIONS.md
│   ├── PROGRESS.md
│   └── adr/
│       └── 0001-modular-monolith-and-stack.md
├── apps/
│   ├── api/
│   │   ├── pyproject.toml
│   │   ├── Dockerfile
│   │   ├── alembic.ini
│   │   ├── alembic/                 # Async Alembic migrations scaffold
│   │   ├── src/repomedic/
│   │   │   ├── __init__.py
│   │   │   ├── main.py              # FastAPI app, CORS, lifespan, /healthz, /readyz
│   │   │   ├── core/                # config, logging, telemetry, db, redis
│   │   │   └── modules/             # Modular monolith domains:
│   │   │       ├── repos/
│   │   │       ├── issues/
│   │   │       ├── runs/
│   │   │       ├── indexing/
│   │   │       ├── agent/
│   │   │       ├── sandbox/
│   │   │       ├── github/
│   │   │       └── evals/
│   │   └── tests/
│   ├── workers/
│   │   ├── Dockerfile
│   │   ├── indexer_worker.py
│   │   └── agent_worker.py
│   └── web/                         # Next.js 16 thin dashboard
│       ├── Dockerfile
│       ├── package.json
│       └── src/
│           ├── app/                 # layout.tsx, page.tsx, repos/, runs/, evals/
│           ├── components/          # providers.tsx, sidebar.tsx, ui/
│           └── lib/                 # api.ts, utils.ts
├── evals/
│   └── README.md                    # Phase 8 benchmark & ablation harness placeholder
└── infra/
    ├── postgres/
    │   └── init.sql                 # CREATE EXTENSION IF NOT EXISTS vector;
    └── sandbox/
        └── Dockerfile.python-base   # Non-root hardened Python 3.12 + pytest image
```

## 4. Non-Negotiable Architectural Rules

1. **Strict Frontend/Backend Boundary:** `apps/web` (Next.js) is a thin UI dashboard **only**. **NEVER** put database clients, ORMs, Redis connections, GitHub webhook handlers, or LLM calls inside Next.js Route Handlers or Server Actions. All data flows through FastAPI REST + SSE.
2. **Modular Monolith:** Shared Python domain code lives in `apps/api/src/repomedic/modules/` organized by domain (`repos`, `issues`, `runs`, `indexing`, `agent`, `sandbox`, `github`, `evals`) and is imported by `apps/workers`. Do **not** split into microservices.
3. **Immutable Commit-SHA Pinning:** Every index snapshot, retrieval query, patch, and test run must bind to an exact `commit_sha`.
4. **No Untrusted Host Execution:** Never execute target repository code or AI-generated patches directly on the host OS.
5. **Typed Contracts:** Use Pydantic v2 on the backend and OpenAPI-generated TypeScript types (`npm run gen:api`) + TanStack Query on the frontend.
6. **Phase Discipline:** Every coding agent must read `AGENTS.md` and `docs/PROGRESS.md` before making changes, stay strictly inside the requested phase, and update `docs/PROGRESS.md` before finishing.
7. **Windows Compatibility:** Maintain `.gitattributes` enforcing LF line endings for Dockerfiles, `.sh`, `.py`, `.ts`, `.tsx`, and `.yml` files so Docker containers built on Windows never fail due to CRLF.

## 5. Forbidden Patterns

- Putting DB clients, SQLAlchemy/Prisma/Drizzle, Redis clients, webhook verification, or LLM SDK calls in `apps/web`.
- Building an unbounded autonomous `while True` agent loop (always enforce `max_steps`, token/USD budget, timeout, and duplicate tool-call detection).
- Using `subprocess(..., shell=True)` or executing unvalidated shell commands or target-repo code on the host OS.
- Mounting `/var/run/docker.sock` or injecting application secrets (`DATABASE_URL`, `REDIS_URL`, `LLM_API_KEY`, `GITHUB_WEBHOOK_SECRET`, etc.) into sandbox containers.
- Allowing patches to modify protected paths (`.github/workflows/`, `Dockerfile`, `.env*`, etc.).
- Using naive fixed-token chunking instead of Tree-sitter AST chunking (`tree-sitter-python`) during Phase 2 indexing.
- Committing real secrets, API keys, private keys, or `.env` files.
- Skipping `ruff`, `mypy`, `pytest`, `tsc --noEmit`, `eslint`, or `next build` checks before finishing a phase.
- Silently altering completed phase contracts, public API schemas, or state machine definitions without an ADR and explicit update in `docs/PROGRESS.md`.
- Implementing future-phase business logic outside the currently requested phase.

## 6. Standard Dev, Lint, Typecheck & Test Commands

### Backend (`apps/api`)
```powershell
# With uv (preferred when installed)
cd apps/api
uv sync --all-extras
uv run ruff check src tests alembic ..\workers
uv run mypy src tests
uv run pytest -v

# With Python 3.12 virtualenv on Windows (fallback when uv is not on PATH)
cd apps/api
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\ruff.exe check src tests alembic ..\workers
.\.venv\Scripts\mypy.exe src tests
.\.venv\Scripts\pytest.exe -v
.\.venv\Scripts\uvicorn.exe repomedic.main:app --reload --port 8000
```

### Workers (`apps/workers`)
```powershell
# One-shot connectivity check against Postgres and Redis
python apps/workers/indexer_worker.py --check
python apps/workers/agent_worker.py --check
```

### Frontend (`apps/web`)
```powershell
cd apps/web
npm install
npm run dev
npm run typecheck
npm run lint
npm run build
npm run gen:api    # Regenerate TypeScript types from http://localhost:8000/openapi.json
```

### Docker Compose (Repo Root)
```powershell
docker compose config --quiet
docker compose --profile workers config --quiet
docker compose up --build                    # postgres, redis, api, web
docker compose --profile workers up --build  # includes indexer-worker & agent-worker
```

## 7. Mandatory Agent Session Protocol

1. **Orient first:** Read `AGENTS.md`, `docs/PROGRESS.md`, and the relevant `docs/` file (`SPEC.md`, `ARCHITECTURE.md`, `PHASES.md`, or `CONVENTIONS.md`) before editing any file.
2. **Confirm active phase:** Verify the current phase and its exit gates in `docs/PROGRESS.md` and `docs/PHASES.md`. Stay strictly inside that scope.
3. **Protect completed contracts:** Never silently modify completed phase contracts, DB schemas, or API shapes; if a change is genuinely required, document it in `docs/adr/` and call it out.
4. **Verify and hand off:** Run all applicable lint, typecheck, test, build, and config checks, then update `docs/PROGRESS.md` with exact files changed, command results, caveats, and the exact next task before ending the session.
