# RepoMedic — Engineering Conventions

> Applies across all phases. See [`../AGENTS.md`](../AGENTS.md) for non-negotiable architectural rules.

## 1. Python Conventions (`apps/api`, `apps/workers`)

- **Runtime & Packaging:** Python **3.12+**, `src/` layout under `apps/api/src/repomedic/`. Prefer `uv` when available; keep `pyproject.toml` fully compatible with standard `pip install -e ".[dev]"`.
- **Typing:**
  - Full type annotations everywhere.
  - `mypy --strict` must pass with zero errors (with `pydantic.mypy` plugin enabled).
  - Avoid `Any` unless wrapping untyped third-party boundaries (and isolate/document those edges).
- **Async & Data Layer:**
  - Use async SQLAlchemy 2.0 (`AsyncSession`, `Mapped[]`, `mapped_column()`), `asyncpg`, and async `redis.asyncio`.
  - Keep database transactions explicit and short; never hold a DB transaction open while calling an LLM or waiting for Docker sandbox execution.
- **Schemas & Config:**
  - Use **Pydantic v2** for all API request/response models, tool I/O contracts, and internal state payloads.
  - Use `pydantic-settings` in `repomedic.core.config`, keeping `AppSettings` and `SandboxSettings` strictly separated so sandbox containers never receive app secrets.
- **Logging & Observability:**
  - Use `structlog` configured for JSON output with ISO timestamps.
  - Include `request_id` (via `CorrelationIdMiddleware`) on HTTP logs and `run_id` / `commit_sha` / `state` on worker/agent logs.
  - Never log secrets, authorization headers, webhook secrets, or full raw tokens.
- **Formatting & Linting:**
  - `ruff check` with rule sets `E`, `F`, `I`, `N`, `W`, `UP`, `B`, `SIM`, `ASYNC`.
  - Line length: `100` characters.
- **Testing:**
  - `pytest` + `pytest-asyncio` (`asyncio_mode = "auto"`).
  - Unit tests must run fast and offline without requiring live Postgres, Redis, Docker, or LLM APIs; integration tests requiring live services should be explicitly marked (e.g., `@pytest.mark.integration`).

## 2. TypeScript / Next.js Conventions (`apps/web`)

- **Framework:** Next.js 16 (App Router) with `src/` directory, strict TypeScript (`strict: true`), Tailwind CSS, and shadcn/ui components.
- **Boundary Rule:** `apps/web` is a **thin UI client only**. Never import DB drivers, Redis, GitHub webhook verification, or LLM SDKs into Next.js.
- **Data Fetching & Types:**
  - All API requests live in `src/lib/api.ts` (or domain-split modules under `src/lib/`) targeting `NEXT_PUBLIC_API_URL`.
  - Use **TanStack Query** (`@tanstack/react-query`) for server state, polling, caching, and invalidation.
  - Regenerate OpenAPI types via `npm run gen:api` (`openapi-typescript http://localhost:8000/openapi.json -o src/lib/api-types.generated.ts`) whenever FastAPI schemas change.
- **UI & Accessibility:**
  - Dark/neutral developer-tool aesthetic with clear status indicators (healthy/degraded/running/failed).
  - Keep client components (`"use client"`) focused and small; prefer Server Components for static shells and placeholders.
- **Checks:** `npm run typecheck`, `npm run lint`, and `npm run build` must all pass.

## 3. Git, Branching & Windows Line-Ending Hygiene

- **Line Endings:** `.gitattributes` enforces `LF` for Dockerfiles, `.sh`, `.py`, `.ts`, `.tsx`, `.yml`, `.json`, `.toml`, `.sql`, and `.md`. Never disable this rule on Windows.
- **Branching:** Use descriptive short-lived branches (`phase-1/state-machine`, `feat/hybrid-rrf`, `fix/sandbox-timeout`). Keep commits scoped to a single logical change.
- **Secrets:** Never commit `.env`, API keys, GitHub private keys, or test credentials. Only `.env.example` belongs in Git.

## 4. Architecture Decision Records (`docs/adr/`)

- Create a new numbered ADR (`docs/adr/NNNN-short-title.md`) whenever changing:
  - Core architecture or module boundaries
  - Primary storage, queueing, or streaming technology
  - Security/sandbox isolation policy
  - State machine states or public API contracts of a completed phase
- Each ADR records **Status**, **Date**, **Context**, **Decision**, **Alternatives Considered**, and **Consequences**.
