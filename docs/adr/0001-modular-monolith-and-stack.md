# ADR 0001: Modular Monolith, Storage Stack, and Python-Only v1 Scope

- **Status:** Accepted
- **Date:** 2026-12-25

## Context

RepoMedic must orchestrate webhook ingestion, commit-pinned AST/hybrid code indexing, a bounded AI engineering agent, hardened Docker sandbox execution, GitHub PR creation, and live run observability. Early over-fragmentation into microservices or adopting heavy orchestration frameworks would slow development, obscure deterministic failure semantics, and increase operational complexity.

## Decision

1. **Modular Monolith (`apps/api` + `apps/workers`):** Keep all shared Python domain logic inside `apps/api/src/repomedic/modules/` organized by domain (`repos`, `issues`, `runs`, `indexing`, `agent`, `sandbox`, `github`, `evals`). Workers (`indexer_worker.py`, `agent_worker.py`) import those modules directly.
2. **Thin Next.js 16 Dashboard (`apps/web`):** Keep all backend logic, persistence, webhooks, and LLM calls strictly inside FastAPI. Next.js communicates exclusively over FastAPI REST + native SSE with OpenAPI-generated TypeScript types and TanStack Query.
3. **PostgreSQL 16 (`pgvector` + `tsvector`) as Single Source of Truth:** Store relational state, state machine transitions, append-only `run_events`, Transactional Outbox rows, dense embeddings (`pgvector`), and full-text lexical search (`tsvector`) in one database, fusing retrieval via Reciprocal Rank Fusion (RRF).
4. **Redis 7 (Streams + Pub/Sub):** Use Redis Streams (`XADD` / `XREADGROUP` / `XACK`) for durable async worker dispatch from the outbox, and Redis Pub/Sub alongside Postgres `run_events` replay for low-latency SSE streaming.
5. **Custom PostgreSQL-Backed State Machine:** Implement an explicit Python state machine persisted in PostgreSQL instead of a black-box autonomous agent framework so transitions, budgets, retries, and auditability remain 100% deterministic.
6. **Python + Pytest Scope for v1:** Restrict v1 indexing (`tree-sitter-python`), sandbox execution, and benchmarking (30–40 issues + SWE-bench Lite subset) to Python repositories using Pytest.

## Alternatives Considered

- **Microservices per subsystem:** Rejected due to unnecessary RPC boilerplate, duplicated schemas, and harder transactional guarantees across runs/outbox/events.
- **Dedicated vector database (Qdrant/Pinecone/Milvus):** Rejected for v1 because `pgvector` + `tsvector` keeps index rows transactionally consistent with `repo_snapshots` and `commit_sha` in a single backupable database.
- **Full-stack Next.js with DB/Server Actions:** Rejected to enforce strict security boundaries, keep all Python ML/AST/Docker orchestration in one language, and maintain a clean OpenAPI contract.
- **Unbounded third-party agent framework:** Rejected in favor of explicit state transitions, strict Pydantic v2 tool contracts, and deterministic budget/loop/confidence guardrails.
- **Multi-language v1 support:** Rejected to keep AST chunking, sandbox hardening, and evaluation benchmarking high-signal and deeply reliable before expanding languages.

## Consequences

- Fewer moving parts locally (`postgres`, `redis`, `api`, `web`, optional `workers` profile).
- Strong transactional consistency between state transitions, event logs, outbox dispatch, and commit-pinned retrieval data.
- Adding a second language in v2+ will require new Tree-sitter grammar plugins and sandbox base images, not a redesign of core orchestration.
