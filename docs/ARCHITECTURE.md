# RepoMedic — Architecture

> **Status:** Target v1 Architecture (Phase 0 scaffolds only the runtime skeleton, health checks, worker stubs, dashboard shell, and Compose stack).  
> **See also:** [`../AGENTS.md`](../AGENTS.md), [`SPEC.md`](SPEC.md), [`adr/0001-modular-monolith-and-stack.md`](adr/0001-modular-monolith-and-stack.md).

## 1. High-Level System Context (Modular Monolith)

```mermaid
flowchart LR
    GH[GitHub Webhooks / API] -->|HMAC-verified HTTPS| API[FastAPI API<br/>apps/api]
    WEB[Next.js 16 Dashboard<br/>apps/web] -->|REST + SSE only| API

    API -->|SQLAlchemy 2.0 async| PG[(PostgreSQL 16<br/>pgvector + tsvector)]
    API -->|Pub/Sub subscribe| REDIS[(Redis 7<br/>Streams + Pub/Sub)]

    OUTBOX[Outbox Dispatcher] -->|poll/relay| PG
    OUTBOX -->|XADD| REDIS

    IDX[Indexer Worker<br/>apps/workers/indexer_worker.py] -->|XREADGROUP| REDIS
    AGT[Agent Worker<br/>apps/workers/agent_worker.py] -->|XREADGROUP| REDIS

    IDX --> PG
    AGT --> PG
    AGT -->|Publish events| REDIS
    AGT -->|Docker SDK<br/>network_mode=none| SBX[Ephemeral Sandbox<br/>infra/sandbox]
    AGT -->|GitHub App API| GH
```

### Component Boundaries

- **`apps/api` (`repomedic`):** FastAPI HTTP/SSE boundary + all shared Python domain logic organized under `src/repomedic/modules/`. Owns database migrations (`alembic/`), OpenAPI schema generation, webhook verification, and run lifecycle queries.
- **`apps/workers`:** Long-running worker processes (`indexer_worker.py`, `agent_worker.py`) that import `repomedic.*` directly from `apps/api/src/repomedic/`. No duplicated domain logic and no microservice network hops.
- **`apps/web`:** Thin Next.js 16 App Router dashboard. **Zero** database clients, Redis connections, webhook handlers, or LLM calls. Consumes FastAPI REST endpoints (with types generated via `openapi-typescript`) and native FastAPI SSE streams.
- **`infra/sandbox`:** Hardened `python:3.12-slim` + `pytest` base image used exclusively by the sandbox runner inside `apps/workers` / `repomedic.modules.sandbox`.

## 2. Domain Modules (`apps/api/src/repomedic/modules/`)

| Module | Responsibility (Target Phases) |
| :--- | :--- |
| `repos` | Repository registration, default branch config, protected-path policies, snapshot listing (Phase 1+) |
| `issues` | Normalized issue records, untrusted-data framing helpers, issue-to-run mapping (Phase 1+) |
| `runs` | Explicit PostgreSQL state machine, transitions, budget tracking, `run_steps`, `run_events`, SSE replay (Phase 1, 6) |
| `indexing` | Commit-pinned Tree-sitter AST chunking (`tree-sitter-python`), symbol/reference extraction, `pgvector` embeddings, `tsvector` + RRF retrieval (Phase 2) |
| `agent` | Controlled 8-tool registry, Pydantic v2 tool schemas, duplicate loop detector, Confidence Gate, orchestrator loop (Phase 3) |
| `sandbox` | Static diff validator, Docker SDK hardened container lifecycle, Fail-to-Pass & Pass-to-Pass test runner (Phase 4) |
| `github` | Webhook HMAC verification, delivery idempotency, GitHub App auth, branch/commit/PR creation & status tracking (Phase 1, 5) |
| `evals` | Benchmark dataset loader, 3-way `Recall@5` ablation runner, `Pass@1`/regression/cost reporter (Phase 8) |

## 3. PostgreSQL Schema Overview (To Be Implemented in Phase 1)

> Phase 0 contains **no** business tables or Alembic revisions — only the async Alembic scaffold and `pgvector` extension bootstrap (`infra/postgres/init.sql`).

| Table | Purpose |
| :--- | :--- |
| `repositories` | Registered GitHub repos, install metadata, v1 test config, protected-path rules |
| `repo_snapshots` | Immutable snapshot bound to `(repo_id, commit_sha)`, indexing status, index version |
| `code_chunks` | AST chunks linked to `snapshot_id` with `embedding vector(...)`, `search_tsv tsvector`, file path, line span, symbol metadata |
| `code_symbols` | Extracted symbol definitions and references linked to `snapshot_id` and `commit_sha` |
| `webhook_deliveries` | Raw delivery audit log keyed by unique `delivery_id` for HMAC & idempotency enforcement |
| `issues` | Normalized GitHub issues tied to repository and issue number |
| `runs` | Agent run record pinned to `commit_sha`, current `state`, budget limits/usage, confidence payload, timestamps |
| `run_steps` | Ordered tool call & state transition audit trail (args hash, inputs/outputs, tokens, USD cost, latency) |
| `run_events` | Append-only monotonic event log powering SSE replay (`Last-Event-ID`) |
| `outbox_events` | Transactional Outbox queue written atomically with state/webhook changes and relayed to Redis Streams |
| `patches` | Proposed unified diffs, static validation outcome, Fail-to-Pass & Pass-to-Pass verification logs |
| `pull_requests` | Opened PR metadata, branch name, URL, tracked GitHub status |
| `eval_runs` | Benchmark run snapshots storing `Recall@5` ablation results, `Pass@1`, regression rate, latency, and cost |

## 4. Explicit Run State Machine (PostgreSQL-Backed)

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> INDEXING
    INDEXING --> RETRIEVING
    RETRIEVING --> DIAGNOSING
    DIAGNOSING --> PATCHING : Confidence Gate Passed
    DIAGNOSING --> LOW_CONFIDENCE : Below Threshold
    PATCHING --> VERIFYING : Static Diff Valid
    VERIFYING --> PR_CREATED : Fail-to-Pass & Pass-to-Pass OK
    VERIFYING --> DIAGNOSING : Recoverable Failure (within budget)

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

- Every transition is performed inside a PostgreSQL transaction using optimistic locking / `SELECT ... FOR UPDATE`, checked against an explicit transition table, and recorded in `run_events`.
- Invalid transitions raise a domain error and cannot silently skip stages (e.g., `DIAGNOSING` cannot jump to `PR_CREATED`).

## 5. Webhook → Transactional Outbox → Redis Streams Flow

1. `POST /webhooks/github` verifies `X-Hub-Signature-256` against `GITHUB_WEBHOOK_SECRET`.
2. Within **one** PostgreSQL transaction:
   - Insert `webhook_deliveries` (`ON CONFLICT (delivery_id) DO NOTHING` → return `200` on duplicate).
   - Upsert `issues` / create `runs` row (`state=QUEUED`, pinned `commit_sha`).
   - Insert `outbox_events` row (`topic="repomedic.indexing"` or `"repomedic.runs"`).
3. Outbox dispatcher relays unpublished rows to **Redis Streams** (`XADD`) and marks them dispatched.
4. Workers consume via Redis consumer groups (`XREADGROUP`), acknowledge (`XACK`) only after durable completion, and handle crashed-worker recovery via pending-entry claiming (`XAUTOCLAIM`).

## 6. Live SSE Streaming Flow (Phase 6)

1. As workers advance run states or execute tools, they append a row to PostgreSQL `run_events` (with monotonic per-run `seq` ID) and publish the serialized event to Redis Pub/Sub channel `runs:{run_id}:events`.
2. Client connects to FastAPI `GET /api/runs/{run_id}/events` (`EventSourceResponse`), optionally passing `Last-Event-ID`.
3. FastAPI subscribes to Redis Pub/Sub **first** (buffering live messages), replays any missed rows from `run_events` where `seq > Last-Event-ID`, deduplicates by `seq`, and streams live events with periodic keepalive comments.
4. Next.js 16 dashboard renders 4 focused views:
   - **Repositories & Runs** (`/repos`, `/runs`)
   - **Live Run Trace** (`/runs/[id]`)
   - **Diff & Verification Inspector** (`/runs/[id]` tab)
   - **Benchmark Dashboard** (`/evals`)

## 7. Hardened Docker Sandbox Security Profile (Phase 4)

Every test or verification execution spawns an ephemeral container from `infra/sandbox/Dockerfile.python-base` via the Docker SDK for Python:

- `network_mode = "none"` — complete network isolation.
- `user = "10001:10001"` (`sandbox`) — non-root execution.
- `read_only = True` — immutable root filesystem.
- `tmpfs = {"/tmp": "size=128m,noexec,nosuid,nodev"}` — capped writable temp space (plus isolated workspace volume/copy as required by pytest).
- `cap_drop = ["ALL"]` — zero Linux capabilities.
- `security_opt = ["no-new-privileges:true"]` — block privilege escalation.
- Strict CPU quota, memory limit (`512m`), PIDs limit (`128`), and hard wall-clock timeout (`120s`).
- **Zero** host Docker socket mount (`/var/run/docker.sock`).
- **Zero** application secrets (`DATABASE_URL`, `REDIS_URL`, `LLM_API_KEY`, `GITHUB_WEBHOOK_SECRET`, etc.) injected.
- Static diff validator runs **before** container creation to block protected files (`.github/workflows/`, `Dockerfile*`, `.env*`).
