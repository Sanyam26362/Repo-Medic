# RepoMedic — Living Progress & Handoff Tracker

> Every coding agent must read [`../AGENTS.md`](../AGENTS.md) and this file before starting work, and update this file before ending a session.

---

## Current Phase

**Phase 0 Complete — Ready for Phase 1 (Data Model, State Machine & Async Event Backbone)**

- Last updated: `2026-12-25`
- Repository initialized with `git init -b main` (no commits created yet).

---

## Completed Checklist

### Part 1 — Agent Grounding & Architecture Documentation Pack
- [x] `AGENTS.md` (universal single source of truth, 7 non-negotiable rules, forbidden patterns, commands, session protocol)
- [x] `CLAUDE.md` (pointer to `AGENTS.md` and `docs/PROGRESS.md`)
- [x] `.github/copilot-instructions.md` (pointer to `AGENTS.md` and `docs/PROGRESS.md`)
- [x] `docs/SPEC.md` (product spec, 8 Pydantic v2 tool contracts, guardrails, threat-mitigation matrix, Fail-to-Pass / Pass-to-Pass definitions, eval metrics)
- [x] `docs/ARCHITECTURE.md` (modular monolith boundaries, Phase 1 DB schema overview, explicit state machine, outbox/Redis Streams flow, SSE flow, hardened sandbox security profile)
- [x] `docs/PHASES.md` (9-phase roadmap, Phase 0–8 deliverables and strict exit gates)
- [x] `docs/CONVENTIONS.md` (Python, TypeScript/Next.js, Git/Windows LF, and ADR guidelines)
- [x] `docs/adr/0001-modular-monolith-and-stack.md`
- [x] `evals/README.md` (Phase 8 benchmark & ablation placeholder)
- [x] `README.md` (overview, quickstart, architecture summary, Phase 0 checked off)

### Part 2 — Phase 0 Monorepo & Local Infrastructure
- [x] `.gitattributes` (LF enforcement on Windows for Docker/Linux/source files)
- [x] `.gitignore` (Python venv/caches, Node/Next.js, `.env*` secrets, IDE/OS artifacts)
- [x] `.env.example` (Phase 0 env vars, separated `SANDBOX_*` orchestration config, commented Phase 3+/5+ placeholders)
- [x] `apps/api`: `pyproject.toml` (`uv`-compatible + `pip` editable dev extras), `Dockerfile`, async Alembic scaffold (no business tables/revisions), `core/` (`config.py`, `logging.py`, `telemetry.py`, `db.py`, `redis.py`), 8 empty domain packages (`repos`, `issues`, `runs`, `indexing`, `agent`, `sandbox`, `github`, `evals`), `/healthz`, `/readyz`, and `tests/test_health.py`
- [x] `apps/workers`: `Dockerfile`, `indexer_worker.py`, `agent_worker.py` (Phase 0 connectivity-check stubs with `--check` flag)
- [x] `apps/web`: Next.js `16.5.3` (App Router, strict TypeScript, Tailwind CSS v4, ESLint, `src/`), `shadcn/ui` initialized with `button`, `badge`, `card`, `separator`, `@tanstack/react-query`, `lucide-react`, `openapi-typescript` (`"gen:api"` script), `output: "standalone"`, `Dockerfile`, thin API client (`src/lib/api.ts`), sidebar shell, live `/healthz` & `/readyz` overview card, and Phase 6 placeholders (`/repos`, `/runs`, `/evals`)
- [x] `infra/postgres/init.sql` (`CREATE EXTENSION IF NOT EXISTS vector;`)
- [x] `infra/sandbox/Dockerfile.python-base` (hardened non-root UID `10001`, Python 3.12 + `pytest` + `pytest-timeout`)
- [x] `docker-compose.yml` (`postgres`, `redis`, `api`, `web`, optional `workers` profile for `indexer-worker` & `agent-worker`)

---

## Files Created / Modified

- **Root & `.github/`:** `.gitattributes`, `.gitignore`, `.env.example`, `AGENTS.md`, `CLAUDE.md`, `README.md`, `docker-compose.yml`, `.github/copilot-instructions.md`
- **Docs & Evals:** `docs/SPEC.md`, `docs/ARCHITECTURE.md`, `docs/PHASES.md`, `docs/CONVENTIONS.md`, `docs/PROGRESS.md`, `docs/adr/0001-modular-monolith-and-stack.md`, `evals/README.md`
- **Backend (`apps/api/`):** `pyproject.toml`, `Dockerfile`, `alembic.ini`, `alembic/env.py`, `alembic/script.py.mako`, `alembic/versions/.gitkeep`, `src/repomedic/__init__.py`, `src/repomedic/main.py`, `src/repomedic/core/__init__.py`, `src/repomedic/core/config.py`, `src/repomedic/core/logging.py`, `src/repomedic/core/telemetry.py`, `src/repomedic/core/db.py`, `src/repomedic/core/redis.py`, `src/repomedic/modules/__init__.py`, `src/repomedic/modules/{repos,issues,runs,indexing,agent,sandbox,github,evals}/__init__.py`, `tests/__init__.py`, `tests/test_health.py`
- **Workers (`apps/workers/`):** `Dockerfile`, `indexer_worker.py`, `agent_worker.py`
- **Frontend (`apps/web/`):** Next.js 16 scaffold (`package.json`, `package-lock.json`, `tsconfig.json`, `next.config.ts`, `eslint.config.mjs`, `components.json`, `Dockerfile`, `src/app/globals.css`, `src/app/layout.tsx`, `src/app/page.tsx`, `src/app/repos/page.tsx`, `src/app/runs/page.tsx`, `src/app/evals/page.tsx`, `src/components/providers.tsx`, `src/components/sidebar.tsx`, `src/components/system-health-card.tsx`, `src/components/ui/{button,badge,card,separator}.tsx`, `src/lib/api.ts`, `src/lib/utils.ts`)
- **Infra (`infra/`):** `postgres/init.sql`, `sandbox/Dockerfile.python-base`

---

## Verification Commands Run & Results

### Backend (`apps/api`, Python 3.12.10 virtualenv `.venv`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 19 source files` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `4 passed in 0.89s` (zero warnings) |

### Frontend (`apps/web`, Node v24.8.0 / npm 11.6.0)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `npm run typecheck` (`tsc --noEmit`) | `0` | Passed with no errors |
| `npm run lint` (`eslint`) | `0` | Passed with no errors |
| `npm run build` (`next build`) | `0` | Next.js `16.5.3` (Turbopack) compiled & statically generated 7/7 pages (`/`, `/_not-found`, `/evals`, `/repos`, `/runs`) |

### Docker Compose (Repo Root, Docker 29.8.0 / Compose v5.5.1)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |

---

## Known Issues / Decisions Made

1. **`uv` not installed on host PATH:** Kept `apps/api/pyproject.toml` and Dockerfiles fully `uv`-compatible (`[dependency-groups] dev` + `[project.optional-dependencies] dev`), and verified backend locally using `py -3.12 -m venv apps/api/.venv` with `pip install -e ".[dev]"`. Installing `uv` later will work out of the box without changing repo files.
2. **Docker Desktop daemon stopped:** `docker info` returned pipe-not-found (`//./pipe/dockerDesktopLinuxEngine`), so live container build/startup (`docker compose up --build`) and live `/readyz` checks against Postgres/Redis were **not** executed in this session. `docker compose config --quiet` passed statically for both default and `workers` profiles. Start Docker Desktop before running Phase 1 Alembic migrations against PostgreSQL 16 + `pgvector`.
3. **Next.js 16 + ESLint 10 peer dependency warnings:** `create-next-app@latest` installed `next@16.5.3` with `eslint@10.17.0` and `eslint-config-next@16.5.3`, emitting benign `ERESOLVE overriding peer dependency` warnings for eslint plugins expecting `eslint@^9`. `npm run lint`, `npm run typecheck`, and `npm run build` all pass cleanly with `0` vulnerabilities.
4. **Refinements during verification:**
   - Replaced `try/except NotImplementedError: pass` with `contextlib.suppress(NotImplementedError)` in both worker stubs to satisfy `ruff` rule `SIM105`.
   - Removed unused `# type: ignore[misc]` in `core/redis.py` and unused `mypy.overrides` entries in `pyproject.toml` to satisfy `mypy --strict`.
   - Set `asyncio_default_fixture_loop_scope = "function"` in `apps/api/pyproject.toml` to eliminate the `pytest-asyncio` deprecation warning.
5. **Strict Phase 0 scope upheld:** No business DB tables, no Alembic revisions, no Tree-sitter parsing, no LLM calls, no Redis Streams consumer loops, and no Docker SDK sandbox execution were implemented.

---

## Exact Next Task for Next Agent

Begin **Phase 1 — Data Model, State Machine & Async Event Backbone** (see [`PHASES.md`](PHASES.md) and [`ARCHITECTURE.md`](ARCHITECTURE.md)):

1. Start Docker Desktop and bring up `postgres` + `redis` (`docker compose up -d postgres redis`), then verify `GET /readyz` returns `200 OK` with `pgvector_enabled: true`.
2. Implement SQLAlchemy 2.0 async models (using `Base` in `repomedic.core.db`) for the core Phase 1 tables:
   - `repositories`, `repo_snapshots`, `webhook_deliveries`, `issues`, `runs`, `run_steps`, `run_events`, `outbox_events`, `patches`, `pull_requests`, `eval_runs`.
   - Register models in `apps/api/alembic/env.py` and generate + test the initial Alembic migration (`upgrade head` and `downgrade base`).
3. Implement the explicit PostgreSQL-backed run state machine in `repomedic.modules.runs` enforcing valid transitions (`QUEUED -> INDEXING -> RETRIEVING -> DIAGNOSING -> PATCHING -> VERIFYING -> PR_CREATED`, terminal `FAILED`, `BUDGET_EXCEEDED`, `TIMED_OUT`, `LOW_CONFIDENCE`).
4. Implement Transactional Outbox writer/dispatcher and Redis Streams consumer group helpers (`XADD`, `XREADGROUP`, `XACK`) and wire minimal worker consumption tests in `apps/workers/`.
5. Add unit & integration tests covering valid/invalid state transitions, outbox atomicity, and duplicate `delivery_id` idempotency.
6. Run `ruff`, `mypy`, and `pytest`, verify Alembic upgrade/downgrade against live Postgres 16 + `pgvector`, and update `docs/PROGRESS.md`.
