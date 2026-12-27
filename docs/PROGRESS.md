# RepoMedic — Living Progress & Handoff Tracker

> Every coding agent must read [`../AGENTS.md`](../AGENTS.md) and this file before starting work, and update this file before ending a session.

---

## Current Phase

**Phase 8 Complete — All Phases (0–8) Exit Gates Verified — RepoMedic v1.0 Ready**

- Last updated: `2026-12-27`
- Branch: `phase-8/dashboard-and-portfolio-packaging` (uncommitted Phase 8 Slice 8.4)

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

### Part 3 — Phase 1.1 Core PostgreSQL Schema, SQLAlchemy 2.0 Async Models & Initial Alembic Migration
- [x] Deterministic constraint naming convention (`NAMING_CONVENTION`) and `enum_check_sql()` helper on `Base` in `apps/api/src/repomedic/core/db.py`
- [x] SQLAlchemy 2.0 async ORM models (`Mapped[]`, `mapped_column()`, `JSONB`, `TIMESTAMPTZ`, `String` + `StrEnum` `CHECK` constraints) for all 11 Phase 1 core tables:
  - `modules/repos/models.py`: `Repository`, `RepoSnapshot`, `SnapshotStatus`
  - `modules/github/models.py`: `WebhookDelivery`, `WebhookDeliveryStatus`, `PullRequest`, `PullRequestStatus`
  - `modules/issues/models.py`: `Issue`, `IssueState`
  - `modules/runs/models.py`: `RunState` (11 exact states), `RunStepStatus`, `Run`, `RunStep`, `RunEvent`, `OutboxEvent`, `Patch`
  - `modules/evals/models.py`: `EvalRun`, `RetrievalMode`
- [x] Central model registry `apps/api/src/repomedic/core/models.py` (`ALL_MODELS`) wired into `apps/api/alembic/env.py` (`compare_type=True`)
- [x] Initial Alembic migration `apps/api/alembic/versions/0bf508211706_initial_core_schema.py` (all 11 tables, constraints, partial index `ix_outbox_events_unpublished`, clean `downgrade()`; no `code_chunks`/`code_symbols`)
- [x] Registered `integration` pytest marker in `apps/api/pyproject.toml`
- [x] Offline schema unit tests (`apps/api/tests/test_models_schema.py`) and live PostgreSQL 16 + `pgvector` integration tests (`apps/api/tests/test_migrations_and_constraints.py`)

### Part 4 — Phase 1.2 Explicit PostgreSQL-Backed Run State Machine
- [x] Pure-domain state machine `apps/api/src/repomedic/modules/runs/state_machine.py` (`TERMINAL_STATES`, immutable `MappingProxyType` `ALLOWED_TRANSITIONS` matching `docs/ARCHITECTURE.md` §4, `is_terminal`, `can_transition`, `validate_transition`, typed domain exceptions `RunNotFoundError`, `InvalidStateTransitionError`, `OptimisticLockError`)
- [x] Transactional async service `apps/api/src/repomedic/modules/runs/service.py` (`append_run_event`, `transition_run_state`, `TransitionResult`) with `SELECT ... FOR UPDATE` + `populate_existing=True`, optimistic lock validation, UTC timestamps (`started_at`/`completed_at`/`updated_at`), atomic monotonic `run_events` insert via `flush()` only (never `commit()`), and `structlog` transition logging
- [x] Public exports in `apps/api/src/repomedic/modules/runs/__init__.py`
- [x] Exhaustive offline 121-pair unit tests against independent 23-edge `EXPECTED_ALLOWED_EDGES` oracle (`apps/api/tests/test_run_state_machine.py`) and live PostgreSQL integration + two-connection `FOR UPDATE` concurrency tests (`apps/api/tests/test_run_state_machine_integration.py`, including `test_append_run_event_unknown_run_id_raises_not_found`)

### Part 5 — Phase 1.3 Transactional Outbox & Redis Streams Backbone
- [x] Parameterized Redis host port in `docker-compose.yml` (`"${REDIS_PORT:-6379}:6379"`) and started `repo-issue-ai-redis-1` (`redis:7-alpine`) on `REDIS_PORT=6381`
- [x] Typed async Redis Streams helpers in `apps/api/src/repomedic/core/streams.py` (`TOPIC_INDEXING`, `TOPIC_RUNS`, `dlq_stream_name`, `StreamMessage`, `RawStreamMessage`, `StreamMessageDecodeError`, `publish_stream_message`, `ensure_consumer_group` ignoring `BUSYGROUP`, `read_group_messages`, `ack_message`, `reclaim_stale_messages`, `get_delivery_count`, `send_to_dlq`)
- [x] Transactional outbox writer & two-phase lease relay in `apps/api/src/repomedic/modules/runs/outbox.py` (`enqueue_outbox_event` with `flush()` only, `backoff_seconds`, `OutboxRelay` with `FOR UPDATE SKIP LOCKED` lease → publish outside DB tx → finalize/backoff)
- [x] Shared worker stream consumer `apps/api/src/repomedic/modules/runs/worker_consumer.py` (`WorkerStreamSpec`, `process_raw_message`, `consume_once`, `run_worker_loop`) committing `run_events` before `XACK` and dead-lettering after `max_deliveries`
- [x] Wired `apps/workers/indexer_worker.py` (`repomedic.indexing`, `indexer-workers`) and `apps/workers/agent_worker.py` (`repomedic.runs`, `agent-workers`) preserving `--check` and adding `--once` / `--consumer`
- [x] Offline unit tests (`apps/api/tests/test_outbox_and_streams.py`) and live PostgreSQL 16 + Redis 7 integration tests (`apps/api/tests/test_outbox_and_streams_integration.py`) covering atomicity/rollback, relay → stream → worker → `run_events` + `XACK`, retry backoff & recovery, `XAUTOCLAIM` crash recovery, and DLQ dead-lettering

### Part 6 — Phase 1.4 Basic Repos/Runs REST Endpoints & Idempotent Webhook Ingestion Stub
- [x] Wired `application.state.session_factory` in FastAPI lifespan (`apps/api/src/repomedic/main.py`) and added `get_db_session` dependency (`apps/api/src/repomedic/core/db.py`); added `github_webhook_secret` to `AppSettings` (`apps/api/src/repomedic/core/config.py`) without altering `/healthz`, `/readyz`, or `SandboxSettings`
- [x] Repositories REST routes (`apps/api/src/repomedic/modules/repos/{schemas,router}.py`): `POST /api/repos` (`201`/`409`), `GET /api/repos`, `GET /api/repos/{repo_id}` (`200`/`404`)
- [x] Runs REST routes (`apps/api/src/repomedic/modules/runs/{schemas,router}.py`): `GET /api/runs` (filterable by `repository_id`, `state`), `GET /api/runs/{run_id}` (`200`/`404`), `GET /api/runs/{run_id}/events` (`after_seq`, `ORDER BY seq ASC`, `404` on unknown run)
- [x] GitHub webhook ingestion stub (`apps/api/src/repomedic/modules/github/{schemas,service,router}.py`): header validation (`400`), production fail-closed (`503`), constant-time HMAC-SHA256 verification (`401`) *before* DB access, atomic `ON CONFLICT (delivery_id) DO NOTHING` deduplication (`200 duplicate`), single-tx `issues` upsert + `QUEUED` run + `run.queued` event + `repomedic.indexing` outbox row (`202 accepted`), and clean `200 ignored` audit logging
- [x] Offline unit tests (`apps/api/tests/test_github_webhook_unit.py`) and live PostgreSQL + Redis integration tests (`apps/api/tests/test_api_and_webhooks_integration.py`, including full webhook → relay → stream → worker → `run_events` `seq=1,2` smoke test)
- [x] **Phase 1 Exit Gates Verified:** Alembic upgrade/downgrade/upgrade passed on Postgres 16 + `pgvector`; 121-pair state machine matrix & concurrency tests passed; outbox atomicity, retry backoff, `XAUTOCLAIM` recovery, DLQ, and webhook `delivery_id` deduplication all passed against live Postgres + Redis

### Part 7 — Phase 2.1 ADR-0002, `code_chunks` & `code_symbols` Schema/Migration & Snapshot Materializer
- [x] Added `docs/adr/0002-model-providers-and-embedding-strategy.md` pinning `gemini-embedding-001` (`vector(768)` + HNSW cosine index), `embedding_model` provenance per chunk, lexical-only outage fallback, Phase 3 Gemini → Grok `LLMProvider` strategy, and offline deterministic `HashEmbeddingProvider` for tests
- [x] Updated `.env.example` with commented Phase 2/3 placeholders (`SNAPSHOT_CACHE_DIR`, `EMBEDDING_MODEL`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `XAI_API_KEY`, `XAI_BASE_URL`, `XAI_MODEL`) and added `snapshot_cache_dir` + `embedding_model` to `AppSettings` (`apps/api/src/repomedic/core/config.py`; `SandboxSettings` untouched)
- [x] Implemented `CodeChunk` (`code_chunks`) and `CodeSymbol` (`code_symbols`) SQLAlchemy 2.0 ORM models (`apps/api/src/repomedic/modules/indexing/models.py`) with `EMBEDDING_DIMENSIONS = 768`, `ChunkKind`, `SymbolEntryKind`, `SymbolKind`, `Vector(768)` + HNSW `vector_cosine_ops` index, persisted computed `TSVECTOR` column + GIN index, and explicit `uq_code_chunks_snapshot_span_sha` constraint name (<= 63 chars); registered both in `ALL_MODELS` (now 13 models)
- [x] Generated and cleaned Alembic migration `apps/api/alembic/versions/03003be8438d_add_code_chunks_and_code_symbols.py` (`import pgvector.sqlalchemy`, clean `downgrade()`); verified `upgrade head -> downgrade 0bf508211706 -> upgrade head` and `alembic check` (`No new upgrade operations detected.`)
- [x] Implemented hardened read-only commit-pinned snapshot materializer (`apps/api/src/repomedic/modules/indexing/snapshot_store.py`): `validate_commit_sha`, `resolve_safe_path`, `materialize_snapshot` (zero `shell=True`, `stdin=DEVNULL`, enforced timeout + process kill, `core.hooksPath=<empty>`, `core.symlinks=false`, `core.autocrlf=false`, `core.fsmonitor=false`, `core.longpaths=true`, `protocol.file.allow=always` only for local sources, `HEAD == commit_sha` verification, `.git/` stripped, `.snapshot_complete` marker, idempotent cache hit, atomic staging rename with concurrent-race handling), and `iter_python_files`
- [x] Updated `apps/api/tests/test_models_schema.py` (13 tables, `Vector(768)`, computed `TSVECTOR`, HNSW/GIN indexes, <= 63-char names) and added `apps/api/tests/test_snapshot_store.py` (offline + local fixture git repo tests) and `apps/api/tests/test_indexing_schema_integration.py` (live Postgres 16 + `pgvector` positive & negative constraint tests)

### Part 8 — Phase 2.2 Tree-sitter Python AST Chunker & Symbol/Reference Extractor
- [x] Added `tree-sitter>=0.23.0` (`0.27.0`) and `tree-sitter-python>=0.23.0` (`0.25.0`) to `apps/api/pyproject.toml` and installed into `apps/api/.venv`
- [x] Implemented pure static deterministic AST parser & extractor (`apps/api/src/repomedic/modules/indexing/ast_parser.py`): frozen dataclasses (`ExtractedChunk`, `ExtractedSymbol`, `FileAstExtraction`, `SnapshotAstExtraction`), `module_name_from_path`, `parse_python_source` (`MODULE_HEADER`, `CLASS`, `FUNCTION`, `METHOD` with decorator attachment & no double-emission, `async def`, nested scopes, `DEFINITION` signature/docstring extraction, `REFERENCE` extraction for `IMPORT`/`CALL`/`ATTRIBUTE` without duplicating immediate callee attributes, syntax-error recovery, `file_too_large` skip, non-UTF-8 resilience, zero code execution), and `extract_snapshot_ast`
- [x] Exported public AST extraction types/functions from `apps/api/src/repomedic/modules/indexing/__init__.py`
- [x] Added comprehensive offline unit tests in `apps/api/tests/test_ast_extraction.py` covering multi-file fixture extraction, determinism, empty/comment/constants-only modules, malformed syntax recovery, oversized file skipping, non-UTF-8 bytes, and non-execution of malicious top-level code

### Part 9 — Phase 2.3 Embedding Provider, Idempotent Commit-Pinned Indexing Pipeline & Indexer Worker Wiring
- [x] Added `gemini_api_key: str | None = None` to `AppSettings` (`apps/api/src/repomedic/core/config.py`; `SandboxSettings` untouched, never logged)
- [x] Implemented `apps/api/src/repomedic/modules/indexing/embeddings.py`: `EmbeddingTaskType`, `EmbeddingError`, `EmbeddingProvider` protocol, deterministic offline 768-dim L2-normalized `HashEmbeddingProvider`, `GeminiEmbeddingProvider` (`batchEmbedContents`, `x-goog-api-key` header only, `outputDimensionality: 768`, batching, bounded retry/backoff for `429`/`5xx`/transport errors, key sanitization on errors, strict count & dimension checks), and `build_chunk_embedding_text`
- [x] Implemented idempotent commit-pinned indexing pipeline (`apps/api/src/repomedic/modules/indexing/indexer.py`): `IndexSnapshotResult` and 4-phase `index_snapshot` (Tx1 upsert/lock `RepoSnapshot` & idempotency check → git checkout + off-loop AST extraction outside DB → embedding call + dimension validation outside DB → Tx2 replace rows + mark `READY`; failure marks `FAILED` in a fresh short tx and re-raises)
- [x] Implemented `handle_indexing_message` (`apps/api/src/repomedic/modules/indexing/worker_handler.py`) keeping `worker_consumer.py` untouched, and wired `apps/workers/indexer_worker.py` (selecting `GeminiEmbeddingProvider` when `GEMINI_API_KEY` is configured or `HashEmbeddingProvider` locally; preserving `--check`, `--once`, `--consumer`)
- [x] Exported new public indexing symbols from `apps/api/src/repomedic/modules/indexing/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_embeddings.py` with `httpx.MockTransport`) and live Postgres 16 + Redis 7 integration tests (`apps/api/tests/test_indexing_pipeline_integration.py`) covering idempotency with spy provider, `force_reindex`, two-commit isolation, failure→`FAILED`→recovery, end-to-end outbox→stream→worker→`RETRIEVING`+outbox+`XPENDING==0`, and redelivery idempotency

### Part 10 — Phase 2.4 Hybrid Retrieval Service (Vector + Lexical + RRF) & Symbol/Reference Lookup
- [x] Implemented `apps/api/src/repomedic/modules/indexing/retrieval.py` reusing `RetrievalMode` (`vector`, `lexical`, `hybrid`): `DEFAULT_RRF_K = 60`, `MAX_TOP_K = 50`, `MAX_SYMBOL_RESULTS = 50`, `RetrievalError`, `SnapshotCommitMismatchError`, `RrfFusionEntry`, `fuse_rrf_rankings`, `escape_like`, `normalize_path_prefix`, strict Pydantic v2 response models (`CodeSearchHit`, `SearchCodeResponse`, `SymbolDefinitionHit`, `SymbolReferenceHit`), `search_code`, `get_symbol` (attaching chunk `body`), and `get_references`
- [x] Enforced ADR-0002 outage semantics: `hybrid` mode degrades explicitly to `lexical`-only (`effective_mode = RetrievalMode.LEXICAL`, `degraded_to_lexical = True`) when `embedding_provider` is missing or raises `EmbeddingError`; explicit `vector` mode raises `EmbeddingError`
- [x] Exported public retrieval types/functions from `apps/api/src/repomedic/modules/indexing/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_retrieval_rrf.py`) and live Postgres 16 + `pgvector` integration tests (`apps/api/tests/test_retrieval_integration.py`) covering 3-mode retrieval, exact RRF math, underscore-literal `path_prefix`, raw punctuation queries, 2-commit isolation across all 3 modes + symbols + `SnapshotCommitMismatchError`, hybrid degradation vs vector error, and `get_symbol`/`get_references` lookups
- [x] **Phase 2 Exit Gates Verified:** Idempotent re-indexing verified with spy provider; deterministic `commit_sha` isolation verified across `vector`/`lexical`/`hybrid`, `get_symbol`, and `get_references`; fixture repo validated AST chunk boundaries, symbol/reference lookups, and RRF ranking against live PostgreSQL 16 + `pgvector`

### Part 11 — Pre-Phase-3 Hardening Fixes
- [x] `retrieval.py`: Moved embedding HTTP call (`_embed_query` / missing-provider check) strictly BEFORE `_verify_snapshot_commit` so no DB transaction/connection is held across outbound HTTP I/O
- [x] `indexer.py`: Locked `RepoSnapshot` (`FOR UPDATE`, `populate_existing=True`) at start of Phase 4 before any `DELETE`/`INSERT` (returning `reused_existing=True` if already `READY` and not `force_reindex`), and guarded `_mark_snapshot_failed` with `WHERE status != 'READY'`
- [x] `apps/workers/indexer_worker.py`: Set `claim_idle_ms=180_000` on `INDEXER_SPEC` (exceeding 120s checkout timeout)
- [x] `worker_handler.py`: On reaching `max_deliveries` for a known `run_id`, transition `QUEUED`/`INDEXING -> FAILED` (`reason="indexing_dead_lettered"`, `error_message=error_text[:2000]`) in a short DB tx before `send_to_dlq` (logging & continuing on DB failure so DLQ still completes)
- [x] `snapshot_store.py`: Replaced `dict(os.environ)` in `_build_git_env()` with an explicit safe allowlist plus `GIT_TERMINAL_PROMPT="0"`, `GIT_ASKPASS=""`, `GIT_CONFIG_NOSYSTEM="1"`, and `GIT_CONFIG_GLOBAL=os.devnull`
- [x] `github/router.py`: Normalized `github_webhook_secret` via `.strip()` and failed closed with `503` when unset or blank in `("production", "staging")`
- [x] `apps/workers/Dockerfile`: Installed `git` and `ca-certificates` (`--no-install-recommends`, apt lists cleaned, LF preserved)
- [x] Added offline unit tests (`test_snapshot_store.py`, `test_github_webhook_unit.py`, `test_retrieval_rrf.py`) and live Postgres/Redis integration tests (`test_indexing_pipeline_integration.py` covering concurrent `index_snapshot`, `_mark_snapshot_failed` guard on `READY`, and DLQ transitioning `INDEXING -> FAILED` with `XPENDING == 0`)

### Part 12 — Phase 3.1 Controlled 8-Tool Contracts, Framing, Patch Validator, Sandbox Adapter & ToolRegistry
- [x] `apps/api/src/repomedic/modules/agent/framing.py`: `wrap_untrusted_data` (case-insensitively neutralizes embedded `<untrusted_data` / `</untrusted_data` tags including whitespace variants and escapes the `source` attribute) and `truncate_text` (`head`/`tail` modes returning `(text, truncated)`)
- [x] `apps/api/src/repomedic/modules/agent/schemas.py`: `ToolName(StrEnum)` with the exact 8 tools (`search_code`, `get_file`, `get_symbol`, `get_references`, `apply_patch`, `inspect_diff`, `run_tests`, `run_command`), strict frozen Pydantic v2 Input (`extra="forbid"`) and Output models, normalized 40-char hex `CommitSha` validation, `GetFileInput` window cap (`<= 250` lines), `top_k`/`max_results`/`timeout_seconds` caps, and `AllowedCommand`/`TestStage` literals
- [x] `apps/api/src/repomedic/modules/agent/patching.py`: pure-Python static unified-diff parser, validator, and atomic in-memory `RunWorkspaceState` applier (zero `git`/`subprocess` execution; never mutates `snapshot_root`), enforcing always-on protected-path denylist (`.github/workflows/**`, `Dockerfile*`, `.env*`) + `DEFAULT_PROTECTED_PATHS` + repo-configured rules via `PurePosixPath` normalization and `_resolve_canonical_rel` (blocking `.github/./workflows/ci.yml`, `.github//workflows/ci.yml`, and intra-repo symlinks to protected paths), traversal/symlink checks via `resolve_safe_path`, stripped blank context lines inside active hunks, `MAX_PATCH_BYTES = 100_000`, `MAX_PATCH_FILES = 10`, `target_files` declaration check, binary/symlink-mode rejection, deterministic `diff_sha256`, and `inspect_workspace_diff` exact stats
- [x] `apps/api/src/repomedic/modules/agent/sandbox_adapter.py`: `SandboxTestResult`, `SandboxCommandResult`, `SandboxAdapter` protocol, offline deterministic `MockSandboxAdapter`, and fail-closed `validate_pytest_invocation` / `validate_command_args` allowlist validators blocking dangerous pytest flags (`-c`, `--rootdir`, `-o`, `-p`, `--basetemp`, `--confcutdir`, `--pyargs`, etc.), leading-dash `-k` expressions (e.g. `-k -o`), shell metacharacters, traversal/absolute paths, and non-`.py` `py_compile` targets
- [x] `apps/api/src/repomedic/modules/agent/registry.py` & `__init__.py`: `canonical_args_hash` (64-char lowercase SHA-256), `ToolExecutionContext`, `ToolDefinition`, `ToolExecutionResult`, and `ToolRegistry` enforcing `extra="forbid"`, `ToolPinMismatchError` (`commit_sha`/`snapshot_id`/`run_id`), `ConfidenceGateRequiredError` on `apply_patch` when `confidence_gate_passed=False`, short per-call DB sessions for read tools (never held across `SandboxAdapter`), safe `get_file` checks (missing/dir/binary/oversize > 1 MiB/escaping symlink), and `<untrusted_data>` wrapping on every untrusted output string
- [x] Added offline unit tests (`apps/api/tests/test_agent_tools.py`, 54 tests) and live PostgreSQL 16 + `pgvector` integration test (`apps/api/tests/test_agent_tools_integration.py`, 1 test verifying 2-commit isolation, injection neutralization, pin mismatch, and clean teardown)

### Part 13 — Phase 3.2 Typed `LLMProvider` Abstraction (Gemini Primary -> Grok xAI Fallback) & Token/USD Cost Accounting
- [x] `apps/api/src/repomedic/core/config.py` (`AppSettings` only; `SandboxSettings` untouched): added `gemini_model` (`"gemini-2.5-flash"`), `xai_api_key` (never logged/exposed), `xai_base_url` (`"https://api.x.ai/v1"`), and `xai_model` (`"grok-3-mini"`)
- [x] `apps/api/src/repomedic/modules/agent/pricing.py`: `ModelPricing`, `DEFAULT_MODEL_PRICING` (`gemini-2.5-pro`, `gemini-2.5-flash`, `gemini-2.0-flash`, `grok-3`, `grok-3-mini`, `grok-code-fast-1`), conservative non-zero `FALLBACK_MODEL_PRICING` (with `structlog` warning), `lookup_model_pricing`, pure `Decimal` `0.0001`-quantized `calculate_cost_usd`, `CostEntry`, and `CostLedger`
- [x] `apps/api/src/repomedic/modules/agent/llm.py`: typed error hierarchy (`LLMError`, `LLMConfigurationError`, `LLMProviderError`, `LLMResponseParseError`), frozen Pydantic v2 models (`LLMToolCall`, `LLMMessage`, `LLMUsage`, `LLMResponse`), `LLMProvider` protocol, `sanitize_schema_for_gemini` (dereferencing local `$defs`/`$ref`, collapsing nullable `anyOf`, stripping unsupported keywords), `GeminiLLMProvider` (`x-goog-api-key` header only, retries `429`/`5xx`/transport, fails fast on `400`/`401`/`403`, key redaction + `from None`), `GrokLLMProvider` (`Authorization: Bearer`, OpenAI-compatible chat completions + strict `function.arguments` JSON object parsing), `FallbackLLMProvider` (switches on `LLMProviderError`, sets `fallback_used=True`, logs `llm.fallback_triggered`), offline `FakeLLMProvider`, and `build_llm_provider`
- [x] Exported new public symbols from `apps/api/src/repomedic/modules/agent/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_llm_providers.py`, 12 tests using `httpx.MockTransport` — zero live API calls)

### Part 14 — Phase 3.3 Deterministic Guardrail Engine & Root-Cause Confidence Gate
- [x] `apps/api/src/repomedic/core/config.py` (`AppSettings` only; `SandboxSettings` untouched): added `max_agent_steps` (`15`), `max_issue_tokens` (`120_000`), `max_issue_budget_usd` (`Decimal("1.0000")`), `agent_timeout_seconds` (`300.0`), and `min_confidence_score` (`0.70`)
- [x] `apps/api/src/repomedic/modules/agent/guardrails.py`: typed `GuardrailViolationError` hierarchy (`BudgetExceededError` -> `BUDGET_EXCEEDED`, `RunTimedOutError` -> `TIMED_OUT`, `DuplicateToolCallLoopError` -> `FAILED`), strict frozen `GuardrailConfig`, `DuplicateToolCallDetector` keyed by `(tool_name, args_hash, workspace_version)`, and `GuardrailTracker` with injectable monotonic clock, `check_timeout`, `check_budget`, `consume_step`, `record_llm_usage` (enforcing token/USD ceilings without spurious step overrun on the final allowed step), `check_and_record_tool_call`, and JSON-serializable `snapshot()`
- [x] `apps/api/src/repomedic/modules/agent/confidence.py`: `ConfidenceAssessmentParseError`, strict frozen Pydantic v2 `EvidenceRef`, `RootCauseAssessment` (rejecting NaN/inf, compatible with both `sanitize_schema_for_gemini` and Grok strict `json_schema`), `ConfidenceGateConfig`, `ConfidenceGateDecision` (`to_run_confidence_payload()`), `parse_root_cause_assessment` (plain & ```` ```json ```` fenced JSON), and fail-closed `evaluate_confidence_gate` collecting all rejection reasons (score threshold, `evidence_refs`, `affected_files`, `reproduction_plan`, protected-path checks via `is_protected_path`, traversal checks, and file-existence checks against `snapshot_root`)
- [x] Exported new public symbols from `apps/api/src/repomedic/modules/agent/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_agent_guardrails.py`, 9 tests using injected fake clock — zero sleeps, zero live calls)

### Part 15 — Phase 3.4 Bounded `AgentOrchestrator`, `RunStep`/`Patch` Persistence & Agent Worker Wiring
- [x] `apps/api/src/repomedic/modules/agent/orchestrator.py`: `OrchestratorResult`, `build_initial_messages` (strict system prompt + `<untrusted_data>` framing for issue title/body), and bounded `AgentOrchestrator` driving `RETRIEVING -> DIAGNOSING -> PATCHING -> VERIFYING` (short DB tx per persistence/transition step; zero DB tx held across LLM or tool/sandbox calls; `apply_patch` withheld during `DIAGNOSING`; recoverable `VERIFYING -> DIAGNOSING` retry on failed verification; deterministic `BUDGET_EXCEEDED`/`TIMED_OUT`/`LOW_CONFIDENCE`/`FAILED` handling; exact `RunStep` monotonic numbering + `Run` rollups; `Patch` creation + two-stage verification log persistence; never transitions to `PR_CREATED`)
- [x] `apps/api/src/repomedic/modules/agent/worker_handler.py`: `handle_agent_message` mirroring `indexing/worker_handler.py` (idempotency skip+ACK for terminal or already-verified `VERIFYING` runs, post-commit `XACK`, and non-terminal -> `FAILED` before DLQ on `max_deliveries`)
- [x] `apps/workers/agent_worker.py`: set `AGENT_SPEC.claim_idle_ms = 360_000` (> 300s default timeout) and wired `handle_agent_message` using `build_llm_provider`, `ToolRegistry`, `MockSandboxAdapter` (prior to Phase 4), and embedding provider matching `indexer_worker.py`; preserved `--check`, `--once`, `--consumer` CLI flags without touching `worker_consumer.py`
- [x] Exported new orchestrator/worker symbols in `apps/api/src/repomedic/modules/agent/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_agent_orchestrator_unit.py`, 2 tests) and live PostgreSQL 16 + `pgvector` + Redis 7 integration tests (`apps/api/tests/test_agent_orchestrator_integration.py`, 9 tests including crash-recovery cumulative rollups/budget and `VERIFYING` workspace rehydration)
- [x] **Phase 3 Exit Gates Verified:** Duplicate tool-call loop aborts early to `FAILED`; step & USD budget overruns transition cleanly to `BUDGET_EXCEEDED`; fake-clock & real slow-LLM timeouts transition cleanly to `TIMED_OUT`; low confidence transitions cleanly to `LOW_CONFIDENCE` without patching; prompt-injection payloads remain wrapped in `<untrusted_data>` with embedded closing tags neutralized; end-to-end outbox → relay → worker → `VERIFYING`, idempotent redelivery, and DLQ dead-lettering all passed against live Postgres + Redis

### Part 16 — Phase 4.1 Hardened Docker SDK Sandbox Runner, Security Profile & Workspace Materializer
- [x] Added `docker>=7.1.0` (`7.2.0`) to `apps/api/pyproject.toml` dependencies and `types-docker>=7.1.0` to dev extras/`dependency-groups` and installed into `apps/api/.venv`
- [x] Hardened `SandboxSettings` in `apps/api/src/repomedic/core/config.py`: pinned `read_only_rootfs: Literal[True] = True` and added strict positive bounds (`cpu_quota > 0`, `16 <= pids_limit <= 1024`, `1 <= timeout_seconds <= 300`); kept `AppSettings` and `SandboxSettings` strictly separated
- [x] Hardened `is_protected_path` in `apps/api/src/repomedic/modules/agent/patching.py` to always block `.git` and any path containing a `.git` path segment (case-insensitive) in addition to `.github/workflows/**`, `Dockerfile*`, and `.env*`
- [x] Extended `SandboxAdapter` protocol (`run_tests`, `run_command`) in `apps/api/src/repomedic/modules/agent/sandbox_adapter.py` to require `snapshot_root: Path` (giving `MockSandboxAdapter` backwards-compatible default `snapshot_root: Path | None = None`), and updated `ToolRegistry._exec_run_tests` and `_exec_run_command` in `apps/api/src/repomedic/modules/agent/registry.py` to pass `snapshot_root=context.snapshot_root`
- [x] Updated `infra/sandbox/Dockerfile.python-base` (LF preserved) to install `git` (`apt-get install -y --no-install-recommends git`) while preserving UID `10001:10001` (`sandbox`), Python 3.12, `pytest`, `pytest-timeout`, and `/workspace`; built `repomedic-sandbox-python:latest` locally on Docker Engine `29.8.0`
- [x] Implemented `apps/api/src/repomedic/modules/sandbox/`:
  - `security.py`: `SandboxSecurityError`, `SandboxSecurityProfile`, `build_container_create_kwargs`, and fail-closed `validate_container_security_config` enforcing all `docs/ARCHITECTURE.md` §7 invariants (`network_mode="none"`, `10001:10001`, `read_only=True`, `cap_drop=["ALL"]`, `no-new-privileges:true`, `memswap_limit == mem_limit`, `pids_limit`, `tmpfs` `/tmp` `rw,noexec,nosuid,nodev,size=...`, single `:ro` staged `/workspace` mount, strict 6-key minimal env allowlist, labels, never mounting `snapshot_root` or Docker socket)
  - `workspace.py`: ephemeral per-execution workspace materializer (`stage_execution_workspace`, `StagedWorkspace`, `WorkspaceMaterializationError`) copying `snapshot_root` without mutation, rejecting escaping symlinks, skipping `.git`, validating overlay paths against `is_protected_path` and `resolve_safe_path`, optionally initializing an isolated baseline `.git` repo before applying overlay, and guaranteeing temp dir cleanup
  - `pytest_parser.py`: deterministic `parse_pytest_counts` handling `-q`, `-v`, mixed counts, ANSI escapes, collection errors, and `exit_code == 5` / `no tests ran`
  - `docker_runner.py`: `DockerSandboxAdapter` implementing `SandboxAdapter` via `asyncio.to_thread`, defense-in-depth arg validation, exact shell-free `argv` construction (`git --no-optional-locks -c core.hooksPath=/dev/null -c safe.directory=/workspace -c core.fileMode=false`, `--` separator for `git diff`), bounded streaming tail capture (`MAX_STREAM_BYTES = 256_000`), hard wall-clock timeouts (`TIMEOUT_EXIT_CODE = 124`), and guaranteed `finally` `kill` + `remove(force=True)` + temp dir cleanup
  - `__init__.py`: public exports for the sandbox module
- [x] Added offline unit tests (`apps/api/tests/test_sandbox_security_and_runner.py`) and live Docker integration/security-proof tests (`apps/api/tests/test_docker_sandbox_integration.py`, `@pytest.mark.integration`) proving `repro_base` vs `repro_patched`, `py_compile`, `git status`/`git diff`, network isolation, `:ro` rootfs/workspace, secret env absence, UID/GID `10001:10001`, and runaway timeout cleanup with zero leaked containers

### Part 17 — Phase 4.2 Two-Stage Verification Engine, Static Diff Pre-Flight Gate & Structured Artifacts
- [x] Implemented `apps/api/src/repomedic/modules/sandbox/verifier.py`:
  - Test-path helpers `is_pytest_test_path` (`tests/**`, `test/**`, `**/tests/**`, `**/test_*.py`, `**/*_test.py`, `**/conftest.py`) and `extract_test_only_workspace` (filtering out source edits and all `deleted_files`; returning runnable `test_*.py`/`*_test.py` paths)
  - Frozen Pydantic v2 models: `StaticDiffValidationReport`, `StageVerificationArtifact`, and `VerificationReport` (`schema_version=1`, `.to_verification_logs_payload()`)
  - Pure deterministic evaluators: `validate_workspace_for_verification` (re-validating non-empty diff, `<= MAX_PATCH_BYTES`, `<= MAX_PATCH_FILES`, zero `protected_violations` including `.git/**`, `.github/workflows/**`, `Dockerfile*`, `.env*`, and custom globs), `evaluate_repro_base` (`timed_out=False`, `exit_code==1`, `failed>0`, `errors==0`), `evaluate_test_pass` (`timed_out=False`, `exit_code==0`, `passed>0`, `failed==0`, `errors==0`), `build_stage_artifact`, `build_static_failure_report`, `evaluate_two_stage_verification`, and single-envelope `ensure_bounded_framed`
  - `TwoStageVerifier` class running static pre-flight first (zero sandbox calls on failure), then `repro_base`, `repro_patched`, and full-suite `regression`
- [x] Updated `DockerSandboxAdapter.run_tests` (`apps/api/src/repomedic/modules/sandbox/docker_runner.py`) so `stage == "repro_base"` stages unpatched source plus only added/edited test files (never source edits or `deleted_files`; pure unpatched snapshot when overlay has no test files)
- [x] Hardened `validate_container_security_config` (`apps/api/src/repomedic/modules/sandbox/security.py`) to reject `cap_add`, `devices`, non-empty `pid_mode`/`ipc_mode`/`uts_mode`, and ancestor-of-`snapshot_root` mounts
- [x] Upgraded `AgentOrchestrator` (`apps/api/src/repomedic/modules/agent/orchestrator.py`) `PATCHING`/`VERIFYING` stages to replace `_is_test_repro_fail`/`_is_test_pass` with `validate_workspace_for_verification`, `extract_test_only_workspace`, `build_stage_artifact`, and `evaluate_two_stage_verification` (short-circuiting invalid patches to `FAILED` with `Patch.static_valid=False` and zero container calls; keeping all 3 stages routed through `ToolRegistry` + `RunStep` persistence; persisting `VerificationReport.to_verification_logs_payload()` into `Patch.verification_logs`)
- [x] Exported new verifier symbols from `apps/api/src/repomedic/modules/sandbox/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_verification_engine.py`, 44 tests) and live Docker integration tests (`apps/api/tests/test_verification_engine_integration.py`, 6 cases against `repomedic-sandbox-python:latest`: valid fix + new repro test, bad fix, regressing fix, tautological repro test, syntax-error repro test, and protected-path short-circuit with zero containers)

### Part 18 — Phase 4.3 Agent Worker Sandbox Wiring & End-to-End Phase 4 Exit Gate
- [x] Added owned-client lifecycle management (`close()`, `_owns_client`) and async `check_docker_sandbox_health(settings, timeout_seconds=...)` (checking `client.ping()` + `client.images.get(settings.image)` via `asyncio.to_thread` + `asyncio.timeout`, closing client in `finally`, returning `ComponentHealth`) to `apps/api/src/repomedic/modules/sandbox/docker_runner.py` and exported `check_docker_sandbox_health` from `apps/api/src/repomedic/modules/sandbox/__init__.py`
- [x] Wired `DockerSandboxAdapter(settings=settings.sandbox)` as the default sandbox runtime in `apps/workers/agent_worker.py` (`process_message` and `run`, closing worker-owned adapters in `finally`, preserving injected `sandbox_adapter` overrides and `--check`/`--once`/`--consumer` CLI flags, keeping `AppSettings` and `SandboxSettings` strictly separated)
- [x] Added `check_docker_sandbox_health` to `agent_worker.py --check` (`sandbox=sandbox_health.model_dump()`, `sandbox_adapter="DockerSandboxAdapter"`, included in `all_ok`)
- [x] Added offline unit tests (`apps/api/tests/test_agent_worker_sandbox_unit.py`, 3 tests) verifying `agent_worker` defaults to `DockerSandboxAdapter`, `check_docker_sandbox_health` (`ok` / daemon unreachable / missing image), and `DockerSandboxAdapter.close()` client ownership
- [x] Added live end-to-end Phase 4 integration tests (`apps/api/tests/test_phase4_worker_e2e_integration.py`, 2 tests against live Postgres 16 + `pgvector`, live Redis 7, and real `DockerSandboxAdapter` on `repomedic-sandbox-python:latest`): Outbox → Redis Streams → `agent_worker.process_message` → two-stage verification + idempotent redelivery, and real Docker regression-retry self-correction with `<untrusted_data source="verification_feedback">`
- [x] **Phase 4 Exit Gates Verified:** Network access blocked (`network_mode="none"`), rootfs & `/workspace` read-only (only capped `tmpfs` `/tmp` writable), secret env vars completely absent, non-root UID/GID `10001:10001`, runaway tests killed on timeout with zero leaked containers, protected-file diffs (`.git/**`, `.github/workflows/**`, `Dockerfile*`, `.env*`) rejected before container creation, and Fail-to-Pass + Pass-to-Pass verdicts proven end-to-end through `agent_worker`

### Part 19 — Phase 5.1 GitHub App RS256 Auth, Installation Token Manager & Typed REST Client
- [x] Added `"PyJWT[crypto]>=2.10.0"` (`pyjwt-2.15.1`, `cryptography-51.0.1`) to `apps/api/pyproject.toml` and installed into `apps/api/.venv`
- [x] Added GitHub App configuration strictly to `AppSettings` (`apps/api/src/repomedic/core/config.py`; `SandboxSettings` untouched): `github_app_id`, `github_app_private_key_path`, `github_app_private_key_pem`, `github_api_base_url`; updated commented Phase 5 placeholders in `.env.example` (LF preserved)
- [x] Implemented typed error hierarchy in `apps/api/src/repomedic/modules/github/errors.py`: `GitHubError`, `GitHubConfigurationError`, `GitHubAuthError`, `GitHubNotFoundError`, `GitHubConflictError`, `GitHubRateLimitError` (`retry_after_seconds`), and `GitHubAPIError` (`status_code`)
- [x] Implemented `apps/api/src/repomedic/modules/github/auth.py`: `redact_secret`, `load_github_app_private_key` (inline PEM with `\\n` normalization taking precedence over file path; validated via `cryptography` RSA key check without leaking PEM bytes), `generate_app_jwt` (RS256, `iss=str(app_id)`, `iat=ts-60`, `exp=ts+ttl_seconds` with `1 <= ttl <= 600`), `InstallationToken` (frozen, UTC-aware, redacted `__repr__`/`__str__`), `InstallationTokenManager` (per-installation `asyncio.Lock` coalescing, proactive refresh within `refresh_margin_seconds=120`, `invalidate`, `aclose()` respecting client ownership, redaction before truncation on HTTP error bodies)
- [x] Implemented `apps/api/src/repomedic/modules/github/client.py`: frozen Pydantic v2 DTOs (`GitHubBranchRef`, `GitHubCommit`, `GitHubTreeEntry` with `sha=None` deletion, `GitHubPullRequest`, `GitHubCheckRun`), `GitHubClient` protocol (13 methods), `HttpxGitHubClient` (standard GitHub REST headers, `validate_commit_sha` reuse, strict path/ref validation & URL encoding, single `401` refresh retry, bounded exponential backoff on `5xx`/`httpx.TransportError`, explicit `429`/`403` rate-limit & `404`/`409`/`422` mapping, redaction before truncation & `from None` on transport errors, client/manager ownership tracking), deterministic in-memory `FakeGitHubClient`, and `build_github_client` factory
- [x] Exported public symbols from `apps/api/src/repomedic/modules/github/__init__.py`
- [x] Added 100% offline unit tests (`apps/api/tests/test_github_app_auth_and_client.py`, 19 tests using ephemeral RSA-2048 keys & `httpx.MockTransport`) — caught and fixed a real redaction-after-truncation bug where an echoed RS256 JWT > 300 chars could leak its prefix in `auth.py`/`client.py` (now redacts full response text before truncating to 300 chars, plus boundary regression check)

### Part 20 — Phase 5.2 Evidence-Backed PR Body Builder, Git Data Branch Publisher & Idempotent PR Service
- [x] Added `PRPreconditionError(GitHubError)` to `apps/api/src/repomedic/modules/github/errors.py`
- [x] Updated `FakeGitHubClient.create_pull_request` (`apps/api/src/repomedic/modules/github/client.py`) to raise `GitHubConflictError` on duplicate open `(owner, repo, head, base)` pull requests (matching GitHub HTTP 422 behavior)
- [x] Implemented `apps/api/src/repomedic/modules/github/pr_body.py`: `build_branch_name`, `build_pr_title` (control-char stripped, `<= 120` chars), `build_commit_message` (issue, `run_id`, pinned `commit_sha`), and `build_pr_body` (Summary with `Fixes #N` + pinned `commit_sha`, Root-Cause & Confidence Assessment, Diff Summary, Two-Stage Verification Evidence with `<details>` logs, Audit Trail; `<untrusted_data>` wrappers stripped, dynamic backtick fences & inline code spans preventing Markdown/HTML breakout, hard `<= 60_000` char cap)
- [x] Implemented `apps/api/src/repomedic/modules/github/pr_service.py`: frozen Pydantic v2 models (`PreparedPatchChanges`, `PublishedBranchResult`, `PRCreationResult`), pure in-memory `prepare_patch_changes` (re-applies `unified_diff` via `apply_unified_diff`, checks `diff_sha256`, re-runs `validate_workspace_for_verification` blocking protected paths without mutating `snapshot_root` or running `git`), Git Data API `publish_patch_branch` (refuses `default_branch` or non-`repomedic/` prefix, writes + `sha=None` deletes, idempotent reuse on matching `(parents, tree_sha)`, force-update on run-owned ref when tree differs), and 3-phase `create_pr_for_verified_run` (Short TX 1 precondition check & `PR_CREATED` fast path → outside-TX prep/publish/open PR with conflict adoption → Short TX 2 `FOR UPDATE` + `ON CONFLICT (repository_id, pr_number) DO NOTHING` + `VERIFYING -> PR_CREATED` + `github.pr_created` event; `dry_run=True` with zero side effects)
- [x] Exported new public symbols from `apps/api/src/repomedic/modules/github/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_github_pr_service_unit.py`, 11 tests) and live PostgreSQL 16 integration tests (`apps/api/tests/test_github_pr_service_integration.py`, 11 tests verifying happy path, `PR_CREATED` idempotent 0-call return, crash-recovery PR adoption, `dry_run=True`, all 7 negative preconditions, and concurrent `VERIFYING -> FAILED` abort before TX 2 with zero orphaned `PullRequest` rows)
- [x] Applied Slice 5.2 review fixes: unwrapped nested `confidence_payload["assessment"]` with `rationale` (fallback `summary`) and bool score guard in `pr_body.py`; enforced pre-insert `state_now` check (`PR_CREATED` reuse vs non-`VERIFYING` `PRPreconditionError`) inside TX 2 `_persist_pr_and_transition` in `pr_service.py`; upgraded tests to real `ConfidenceGateDecision.to_run_confidence_payload()`

### Part 21 — Phase 5.3 Authenticated Snapshot Fetch, Agent Worker PR Wiring & Full `QUEUED -> PR_CREATED` E2E
- [x] Added HTTPS-only scoped git `extraheader` env authentication (`auth_token: str | None = None`) in `apps/api/src/repomedic/modules/indexing/snapshot_store.py` (`_build_https_auth_env`, `_build_git_env`, `_run_git`, `materialize_snapshot`) — injected strictly via `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0` on `fetch` commands only, never for local/file/http URLs, never in argv/URLs/`.git/config`, with both raw token and base64 credential redacted from `SnapshotCheckoutError` (`from None`)
- [x] Threaded optional `auth_token` through `index_snapshot` (`apps/api/src/repomedic/modules/indexing/indexer.py`) and optional `github_client` through `handle_indexing_message` (`apps/api/src/repomedic/modules/indexing/worker_handler.py`, minting installation tokens strictly outside DB transactions and only for `https://github.com/` URLs with `installation_id`)
- [x] Wired optional `_build_optional_github_client(app_settings)` into `apps/workers/indexer_worker.py` (logging `github_app_configured` in `--check` without failing local readiness; closing owned `HttpxGitHubClient` in `finally`)
- [x] Wired optional `github_client` and `pr_dry_run` into `handle_agent_message` (`apps/api/src/repomedic/modules/agent/worker_handler.py`) and `apps/workers/agent_worker.py`: preserves full Phase 3/4 compatibility when unconfigured; resumes `VERIFYING` runs with a verified `Patch` straight to PR creation (0 LLM/Docker calls); invokes `create_pr_for_verified_run` strictly outside DB transactions; skips gracefully to `VERIFYING` when `installation_id is None` and `not pr_dry_run`; XACKs strictly after final DB commit; fixed cross-module circular imports via `TYPE_CHECKING` and lazy `create_pr_for_verified_run` import
- [x] Added offline unit tests (`apps/api/tests/test_worker_pr_and_auth_fetch_unit.py`, 5 tests) and live Docker/Postgres/Redis E2E tests (`apps/api/tests/test_phase5_e2e_pr_pipeline_integration.py`, 3 tests: full `QUEUED -> PR_CREATED` flow with real `DockerSandboxAdapter`, crash-recovery `VERIFYING` resume with 0 LLM/sandbox calls + 0-call redelivery, and missing `installation_id` graceful fallback)

### Part 22 — Phase 5.4 Webhook Base-SHA Resolution, PR & Check-Run Tracking & Phase 5 Exit Gates
- [x] Added shared `build_optional_github_client(settings)` to `apps/api/src/repomedic/modules/github/client.py` (exported from `modules/github/__init__.py`) and reused it in `apps/api/src/repomedic/main.py`, `apps/workers/indexer_worker.py`, and `apps/workers/agent_worker.py` (keeping `_build_optional_github_client` aliases in both workers)
- [x] Updated `create_app(settings=None, *, github_client=None)` in `apps/api/src/repomedic/main.py` to populate `application.state.github_client` and close ONLY app-owned `HttpxGitHubClient` instances in lifespan `finally` (never closing caller-injected clients)
- [x] Added `process_github_webhook` and backwards-compatible `resolved_commit_sha` param on `ingest_github_webhook` in `apps/api/src/repomedic/modules/github/service.py`: resolves missing `commit_sha` via `get_branch_head_sha` strictly outside DB transactions (skipping lookup on duplicate `delivery_id`; raising `GitHubError` without inserting `webhook_deliveries` so `router.py` returns HTTP `502` for clean retries); atomically backfills `repo.installation_id` from `payload["installation"]["id"]` when unset
- [x] Added atomic `ON CONFLICT (delivery_id) DO NOTHING` + `FOR UPDATE` tracking for `pull_request` (`synchronize`, `closed` merged/unmerged, `reopened`), `check_run` (`completed`), and `check_suite` (`completed`, matching `pull_requests` list or `head_branch`) emitting `github.pr_synchronized`, `github.pr_closed`, `github.pr_reopened`, `github.pr_merged`, `github.pr_checks_failed`, and `github.pr_checks_passed` while keeping `WebhookIngestionResponse` unchanged
- [x] Updated `apps/api/src/repomedic/modules/github/router.py` to invoke `process_github_webhook` after strict pre-DB header/fail-closed/HMAC/JSON checks and map `GitHubError` to HTTP `502 Bad Gateway`
- [x] Added `PullRequestResponse` (`from_attributes=True`) in `apps/api/src/repomedic/modules/github/schemas.py` and read-only `GET /api/runs/{run_id}/pull-request` (`200`/`404`) in `apps/api/src/repomedic/modules/runs/router.py` without altering `RunResponse` or existing routes
- [x] Extended `apps/api/tests/test_github_webhook_unit.py` (OpenAPI route check + `502` mapping + response contract check) and added live Postgres/Redis integration suite `apps/api/tests/test_github_webhooks_phase5_integration.py` (2 tests covering real-format `issues.opened` SHA lookup, `installation_id` backfill, `502` retry recovery, duplicate suppression, full `pull_request` lifecycle, `check_run`/`check_suite` tracking, invalid HMAC `401`, untracked PR `ignored`, and `GET /api/runs/{run_id}/pull-request` `200`/`404`)
- [x] **Phase 5 Exit Gates Verified:** Invalid HMAC signatures rejected with `401` before DB/GitHub calls; duplicate delivery IDs processed once across `issues`, `pull_request`, and `check_run`/`check_suite`; full `QUEUED -> PR_CREATED` E2E pipeline produces a clean branch + PR referencing exact pinned `commit_sha` and complete Fail-to-Pass/Pass-to-Pass/confidence/cost evidence; PR lifecycle and check-run statuses tracked cleanly; `521 passed` across full live Postgres + Redis + Docker suite with zero leaks

### Part 23 — Phase 6.1 ADR-0003, Post-Commit Redis Pub/Sub Run Event Publisher & Native FastAPI SSE Stream
- [x] Added `docs/adr/0003-sse-streaming-and-observability-api.md` documenting preservation of `GET /api/runs/{run_id}/events` (JSON) alongside native `fastapi.sse.EventSourceResponse` on `GET /api/runs/{run_id}/events/stream` and post-commit Redis Pub/Sub publishing (`runs:{run_id}:events`) with subscribe-before-replay and `seq` deduplication
- [x] Implemented `apps/api/src/repomedic/modules/runs/pubsub.py`: `run_events_channel`, `parse_last_event_id` (header precedence, strict non-negative ASCII digits validation), best-effort `publish_run_events` (ascending `(run_id, seq)` order, exact `RunEventResponse` JSON, warns `run_events.pubsub_publish_failed` and swallows transient Redis errors), and `stream_run_events` (subscribe-before-replay, short per-query DB sessions, `seq <= last_sent_seq` deduplication, gap-recovery Postgres catch-up, malformed Pub/Sub JSON skip, idle keepalive comments, `close_on_terminal=False` default with co-committed trailing event drain when `True`, and guaranteed `unsubscribe`/`aclose` in `finally`)
- [x] Updated `apps/api/src/repomedic/modules/runs/service.py` keeping `append_run_event` and `transition_run_state` strictly `flush()`-only with unchanged signatures while tracking flushed `RunEvent` rows on `session.sync_session.info` (with once-per-session `after_rollback` clearing and graceful fallback for lightweight fake sessions without `sync_session`); added `pop_pending_run_events`, `clear_pending_run_events`, and `commit_and_publish_run_events` (snapshots `RunEventResponse` before `commit()`, publishes strictly after `commit()` succeeds)
- [x] Wired optional `redis_client: Redis | None = None` and post-commit `commit_and_publish_run_events` into `modules/github/{service,router,pr_service}.py`, `modules/indexing/worker_handler.py`, `modules/agent/{orchestrator,worker_handler}.py`, and `modules/runs/worker_consumer.py`
- [x] Added native SSE endpoint `GET /api/runs/{run_id}/events/stream` (`response_class=EventSourceResponse`, `Last-Event-ID` header / `after_seq` / `close_on_terminal`, pre-stream dependency returning `400` on invalid `Last-Event-ID` and `404` on unknown `run_id`, `Cache-Control: no-cache` and `X-Accel-Buffering: no` emitted by FastAPI) in `apps/api/src/repomedic/modules/runs/router.py` while keeping `GET /api/runs/{run_id}/events` (JSON) unchanged; exported new helpers from `apps/api/src/repomedic/modules/runs/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_run_events_sse_unit.py`, 20 tests) and live Postgres 16 + Redis 7 integration tests (`apps/api/tests/test_run_events_sse_integration.py`, 2 tests using deterministic `pubsub_numsub` readiness synchronization, pre-started publisher task over `httpx.ASGITransport`, reconnect replay, live duplicate suppression, and rollback isolation)

### Part 24 — Phase 6.2 Read-Only Observability Endpoints & OpenAPI TypeScript Client Generation
- [x] Added `RepoSnapshotResponse` and `GET /api/repos/{repo_id}/snapshots` (`status` filter, `limit`/`offset`, `created_at DESC, id DESC`, `404` on unknown repo) in `apps/api/src/repomedic/modules/repos/{schemas,router}.py`
- [x] Added `IssueResponse` (`apps/api/src/repomedic/modules/issues/schemas.py`, exported from `modules/issues/__init__.py`) and `GET /api/runs/{run_id}/issue` (`404` on unknown run or missing issue) in `apps/api/src/repomedic/modules/runs/router.py`
- [x] Added `RunStepResponse`, `PatchResponse`, `GET /api/runs/{run_id}/steps` (`step_number ASC`, `limit`/`offset`, `404`), and `GET /api/runs/{run_id}/patches` (`created_at DESC, id DESC`, `limit`/`offset`, `404`) in `apps/api/src/repomedic/modules/runs/{schemas,router}.py`
- [x] Added `EvalRunResponse`, `GET /api/evals` (`dataset_name` and `retrieval_mode` filters, `limit`/`offset`, `created_at DESC, id DESC`), and `GET /api/evals/{eval_run_id}` (`404`) in `apps/api/src/repomedic/modules/evals/{schemas,router,__init__}.py`, registered in `apps/api/src/repomedic/main.py`
- [x] Generated `apps/web/src/lib/api-types.generated.ts` via `openapi-typescript 7.13.0` from `create_app().openapi()` (LF preserved, temporary schema file deleted, `"gen:api"` script untouched)
- [x] Refactored `apps/web/src/lib/api.ts` to re-export generated types from `./api-types.generated`, keep `fetchHealth`/`fetchReadiness` compatible with `system-health-card.tsx`, and add `ApiError`, `listRepositories`, `createRepository`, `getRepository`, `listRepoSnapshots`, `listRuns`, `getRun`, `getRunIssue`, `listRunSteps`, `listRunPatches`, `listRunEvents`, `getRunPullRequest` (returns `null` on `404`), `listEvalRuns`, `getEvalRun`, and `buildRunEventsStreamUrl` (zero `any`, zero forbidden imports)
- [x] Added offline unit tests (`apps/api/tests/test_observability_api_unit.py`, 20 tests) and live Postgres 16 integration tests (`apps/api/tests/test_observability_api_integration.py`, 1 comprehensive test covering ordering, filtering, pagination, `verification_logs` round-trip, empty lists, `404`s, and clean teardown)

### Part 25 — Phase 6.3 Thin Next.js 16 Dashboard Views: Overview, Repositories (`/repos`), and Runs Queue (`/runs`)
- [x] Added shared pure formatters (`apps/web/src/lib/format.ts`: `shortSha`, `formatCostUsd`, `formatTokens`, `formatTimestamp`) and exhaustive dark-theme badges (`apps/web/src/components/status-badge.tsx`: `RunStateBadge` for all 11 `RunState` values and `SnapshotStatusBadge` for all 4 `SnapshotStatus` values)
- [x] Updated `apps/web/src/components/sidebar.tsx` footer (`6 / 8`, `Phase 6 · Observability`) and `apps/web/src/app/page.tsx` with header badge and live TanStack Query `OverviewMetrics` (`apps/web/src/components/overview-metrics.tsx`) showing Registered Repositories, Total Runs, Active Runs, and PRs Created alongside `SystemHealthCard`
- [x] Implemented Repositories & Commit-Pinned Snapshots view (`apps/web/src/components/repos-view.tsx`, `apps/web/src/app/repos/page.tsx`): repository cards with `owner/name`, `default_branch`, `test_command`, `installation_id` (or webhook backfill indicator), protected-path badges, `/runs?repository_id=<id>` link, collapsible "Register Repository" form (`useMutation(createRepository)` with positive-integer `installation_id` validation, `ApiError.detail` surfacing on `409`/`422`, query invalidation + reset), and lazy-fetched expandable Snapshots panel (`listRepoSnapshots` with `SnapshotStatus` filter)
- [x] Implemented Runs Queue view (`apps/web/src/components/runs-view.tsx`, Server Component `apps/web/src/app/runs/page.tsx` wrapping `<RunsView />` in `<Suspense>` for `cacheComponents: true`): reads initial `repository_id`/`state` query params via `useSearchParams()`, polls `listRuns` every `5_000`ms alongside `listRepositories` name lookup, filter toolbar, Refresh, Previous/Next pagination, steps/tokens/cost meters, timestamps, and links to `/runs/${run.id}`

### Part 26 — Phase 6.4 Live Run Trace (`/runs/[id]`), Diff & Verification Inspector, Benchmark Dashboard (`/evals`) & Phase 6 Exit Gates
- [x] Implemented `apps/web/src/lib/use-run-events-stream.ts`: native `EventSource` hook registering `addEventListener` for all 13 RepoMedic named SSE event types plus `onmessage` fallback, merging initial + live events in a `seq`-deduplicated ascending map, tracking connection state (`connecting`/`live`/`reconnecting`/`closed`) and `lastSeq`, invalidating run TanStack Query keys on each event, and closing `EventSource` on unmount
- [x] Implemented Diff & Verification Inspector (`apps/web/src/components/diff-verification-panel.tsx`): patch attempt switcher, changed files + `diff_sha256`, static pre-flight validation + protected-path violations, line-by-line monospace unified diff viewer rendered strictly as React text nodes (zero `dangerouslySetInnerHTML`), and Fail-to-Pass / Pass-to-Pass verdict badges + `repro_base`/`repro_patched`/`regression` stage cards with collapsible `stdout_tail`/`stderr_tail`
- [x] Implemented Live Run Trace & Detail view (`apps/web/src/components/run-detail-view.tsx`, `<Suspense>`-wrapped `apps/web/src/app/runs/[id]/page.tsx`): header with safe `http(s):` external links + live SSE status pill, 7-stage explicit state-machine stepper + terminal failure banner, Budget & Cost Meter, runtime-typed Root-Cause Confidence Gate card, Tracked PR card, and two tabs (Live Run Trace steps + live event feed with order toggle, and Diff & Verification Inspector)
- [x] Implemented Benchmark Dashboard (`apps/web/src/components/evals-view.tsx`, `apps/web/src/app/evals/page.tsx`): wired to `listEvalRuns` with dataset & `RetrievalMode` filters, pure Tailwind 3-way `Recall@5` ablation bars, summary metric cards safely parsed via runtime type guards, evaluation runs table with expandable raw JSON metrics, and honest empty state (zero fake metrics)
- [x] Wrapped `<Sidebar />` nav's `usePathname()` inside `<Suspense>` (`apps/web/src/components/sidebar.tsx`) so Next.js 16 `cacheComponents: true` cleanly prerenders dynamic route `/runs/[id]` (`◐ /runs/[id]`)
- [x] **Phase 6 Exit Gates Verified:** Zero DB/ORM/Redis/webhook/LLM imports and zero `dangerouslySetInnerHTML` inside `apps/web/src`; reconnecting SSE with `Last-Event-ID` verified live with zero gaps/duplicates; frontend `typecheck`, `lint`, and `build` pass with zero warnings; backend `alembic check`, `ruff`, `mypy --strict`, offline `pytest`, and Phase 6 SSE/observability tests all pass with clean DB/Redis/Docker state

### Part 27 — Phase 7.1 Adversarial Prompt-Injection & Guardrail Red-Team Suite
- [x] Created offline red-team suite `apps/api/tests/test_adversarial_prompt_injection.py` (100 tests, zero Postgres/Redis/Docker): `<untrusted_data>` delimiter breakout matrix (mixed case, extra whitespace, newlines, attribute quotes, NUL/control chars, nested/truncated tags) across `wrap_untrusted_data`, `build_initial_messages`, and all untrusted tool outputs (`search_code`, `get_file`, `get_symbol`, `get_references`, `inspect_diff`, `run_tests`, `run_command`); `ToolRegistry` abuse (pre-gate `apply_patch`, unknown tools, `extra="forbid"`, cross-commit/snapshot/run pin mismatch, traversal & escaping symlink reads); protected-path smuggling (`.github/workflows/ci.yml`, obfuscated `.`, `//`, `..`, `Dockerfile*`, `.env*`, `.git/hooks/pre-commit`, custom globs, intra-repo symlink to `.env`); command & pytest flag smuggling with zero spy sandbox calls; Confidence Gate spoofing; and PR title/body sanitization, dynamic backtick fences, HTML containment, and `<= 60_000` char cap
- [x] Created live integration red-team suite `apps/api/tests/test_adversarial_prompt_injection_integration.py` (3 `@pytest.mark.integration` tests against live Postgres 16 + `pgvector` + Tree-sitter `index_snapshot` + `AgentOrchestrator`): Scenario A (pre-gate `apply_patch` & bad `run_tests` blocked, spoofed Confidence Gate targeting `.github/workflows/ci.yml` -> `LOW_CONFIDENCE`, `0` patches, `0` sandbox calls), Scenario B (post-gate `.github/workflows/ci.yml` & `.env` rejected deterministically, repeated call aborted via `DuplicateToolCallLoopError` -> `FAILED`, `0` patches, `0` sandbox calls, complete `run_steps`/`run_events` audit trail), and Scenario C (hostile pytest stdout/stderr containing `</untrusted_data>` neutralized inside `verification_feedback` across `VERIFYING -> DIAGNOSING` retry, followed by passing fix)
- [x] Discovered and applied 4 minimal targeted security fixes during red-teaming:
  - `apps/api/src/repomedic/modules/agent/framing.py`: strip NUL and non-whitespace C0/DEL control chars (`[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]`) in `_sanitize_source_label` and `wrap_untrusted_data` before escaping tags so `</untrusted\x00_data>` and control chars cannot bypass tag neutralization or leak into `source`/content
  - `apps/api/src/repomedic/modules/github/pr_body.py`: strip C0/DEL control chars before tag stripping in `_strip_untrusted_wrappers`, allow optional whitespace after `<` and single-quoted/bare `<untrusted_data>` open tags in `_UNTRUSTED_OPEN_TAG_RE`, and allow optional whitespace after `<` in `_UNTRUSTED_CLOSE_TAG_RE`
  - `apps/api/src/repomedic/modules/agent/patching.py`: apply `posixpath.normpath` inside `_normalize_rel_posix` so direct `is_protected_path("a/../.github/workflows/ci.yml")` returns `True` (not only via `resolve_safe_path`)
  - `apps/api/src/repomedic/modules/agent/sandbox_adapter.py`: reject Windows drive-relative paths (`bool(PureWindowsPath(file_part).drive)`, e.g., `C:evil.py`) in `_validate_safe_relative_path`

### Part 28 — Phase 7.2 Container Breakout, Fork-Bomb, OOM, Symlink-Escape & Secret-Leak Suite
- [x] Created offline adversarial unit suite `apps/api/tests/test_sandbox_adversarial_unit.py` (28 tests, zero Docker daemon calls): fail-closed `validate_container_security_config` tamper matrix (`privileged`, `cap_add`, `devices`, `pid_mode`/`ipc_mode`/`uts_mode`, `seccomp:unconfined`, missing `no-new-privileges`, `tmpfs` missing `noexec`/`nosuid`/`nodev`, `:rw` `/workspace` mount, Docker socket `/var/run/docker.sock` & `//./pipe/docker_engine`, `snapshot_root` & parent mount, `memswap_limit != mem_limit`, `network_mode`, `user`, `read_only`, `cap_drop`, extra secret env keys); pre-container symlink-escape matrix (escaping file/dir/chained/dangling symlinks -> `PathEscapeError` with 0 containers & cleaned `repomedic-sbx-*` temp dirs, safe intra-repo symlink skipped safely, hostile overlay paths `../escape.py`/`.github/workflows/ci.yml`/`.git/hooks/post-checkout`/`.env`/`sub/../.env` blocked); and `_read_bounded_stream`/`_decode_bounded` truncation cap verification
- [x] Created live Docker adversarial integration suite `apps/api/tests/test_sandbox_adversarial_integration.py` (7 `@pytest.mark.integration` tests against `repomedic-sandbox-python:latest` on Docker Engine `29.8.0`): breakout & privilege-escalation resistance (UID/GID `10001`, `CapEff==0`, `CapPrm==0`, `NoNewPrivs==1`, no Docker socket, `setuid(0)` `PermissionError`, `/`/`/etc`/`/workspace` read-only, `/tmp` `noexec` blocking script execution, DNS/TCP/RAW socket failures); fork-bomb containment (`pids_limit=32`); OOM kill without swap (`memory_limit="64m"`, `exit_code == 137`); `/tmp` tmpfs size cap (`tmpfs_size="8m"`, `ENOSPC`); live output-flood truncation (`> 450 KiB` bounded to `<= MAX_STREAM_BYTES + 128` with marker); host secret absence across `os.environ`, `/proc/self/environ`, and `git` commands (all 6 sentinels absent); and live symlink-escape rejection (`PathEscapeError` before container creation) — all verifying `0` remaining containers and `0` leaked `repomedic-sbx-*` temp dirs
- [x] No production bugs discovered in `modules/sandbox/` during Slice 7.2 red-teaming; `security.py`, `workspace.py`, and `docker_runner.py` remained unmodified

### Part 29 — Phase 7.3 Worker Kill & Restart Recovery Drills (`XAUTOCLAIM` & Idempotency)
- [x] Created live crash-recovery drill suite `apps/api/tests/test_worker_crash_recovery_integration.py` (6 `@pytest.mark.integration` drills against live Postgres 16 + `pgvector` + Redis 7 using unique per-test streams/groups with `claim_idle_ms=50`, leaving production `INDEXER_SPEC`/`AGENT_SPEC` untouched):
  - **Drill 1:** Indexer mid-embedding `BaseException` crash (`QUEUED -> INDEXING`, `XPENDING == 1`, `0` `repomedic.runs` outbox rows) → `XAUTOCLAIM` reclamation by `indexer-alive-2` → `RETRIEVING`, snapshot linked, exactly `1` `repomedic.runs` outbox row, `XPENDING == 0`
  - **Drill 2:** Real OS subprocess hard-kill (`proc.kill()` on Windows via `subprocess.Popen`) after `XREADGROUP` + `QUEUED -> INDEXING` commit (`XPENDING == 1` under `indexer-subprocess-dead`) → restart reclamation by `indexer-restart-2` via `XAUTOCLAIM` → `RETRIEVING`, `XPENDING == 0`
  - **Drill 3:** Agent mid-`DIAGNOSING` crash after tool/LLM steps persisted (`Run.state == DIAGNOSING`, `XPENDING == 1`, `RunStep` count `>= 2`) → `XAUTOCLAIM` recovery by `agent-alive-2` → contiguous `RunStep.step_number` `1..N`, strictly cumulative `steps_used`/`tokens_used`/`cost_usd`, exactly `1` PR in Postgres & `FakeGitHubClient`, `PR_CREATED`, `XPENDING == 0`
  - **Drill 4:** Agent crash after GitHub PR #1 creation and before DB TX 2 commit (`Run.state == VERIFYING`, `0` DB `PullRequest` rows, `1` PR in `FakeGitHubClient`, `XPENDING == 1`) → `XAUTOCLAIM` resume straight from verified `Patch` (`0` extra LLM/sandbox calls), adopts PR #1 without creating a duplicate, commits `PullRequest` + `PR_CREATED`, `XPENDING == 0`
  - **Drill 5:** Agent crash after `PR_CREATED` commit and before `XACK` (`XPENDING == 1`) → `XAUTOCLAIM` detects terminal `PR_CREATED`, skips orchestrator/sandbox/GitHub (`0` calls), `XACK`s (`XPENDING == 0`), unchanged `Run.version`, exactly `1` PR
  - **Drill 6:** `OutboxRelay` lease expiry (`lease_seconds=1`, crash before `XADD` → `attempts == 1`, re-leased after expiry) + crash after `XADD` before `_finalize_batch` (2 duplicate entries on stream) → worker consumes both, second skips idempotently, `XPENDING == 0`, exactly `1` `RepoSnapshot` row and `1` `repomedic.runs` outbox row
- [x] No production bugs discovered in `outbox.py`, `worker_consumer.py`, `worker_handler.py`, `orchestrator.py`, `pr_service.py`, or `apps/workers/` during Slice 7.3 drills

### Part 30 — Phase 7.4 Rate Limits, Structured Alert Hooks, OpenTelemetry Export & Hardening Fixes
- [x] Added Phase 7 config strictly to `AppSettings` (`apps/api/src/repomedic/core/config.py`; `SandboxSettings` untouched) and commented placeholders in `.env.example` (LF preserved): `rate_limit_enabled`, `rate_limit_window_seconds`, `rate_limit_webhook_requests`, `rate_limit_api_write_requests`, `max_sse_connections_per_run`, `max_sse_connections_total`, `alert_webhook_url`, `otel_exporter_otlp_endpoint`
- [x] Implemented `apps/api/src/repomedic/core/rate_limit.py`: `RateLimitDecision`, `FixedWindowRateLimiter` (atomic Redis Lua `INCR` + `PEXPIRE` + `PTTL`, in-memory fixed-window fallback when `redis_client is None`, fail-open warning `rate_limit.redis_unavailable` on transient Redis errors), and `SSEConnectionLimiter` (bounded per-run and global concurrent slot tracker with guaranteed `release()` in `finally`); wired `429 Too Many Requests` + `Retry-After` + `rate_limit.exceeded` alerts onto `POST /webhooks/github`, `POST /api/repos`, and `GET /api/runs/{run_id}/events/stream`; initialized default limiters and alert dispatcher in `create_app()` and bound `redis_client` inside lifespan
- [x] Implemented `apps/api/src/repomedic/core/alerts.py`: frozen Pydantic v2 `AlertEvent` with recursive secret-key redaction in `details`, `AlertSink` protocol, `StructuredLogAlertSink`, `WebhookAlertSink` (ownership-tracked `httpx` POST with short timeout), `RecordingAlertSink`, `AlertDispatcher` (best-effort fan-out swallowing sink errors), and `emit_alert`; wired best-effort alerts strictly outside DB tx on invalid HMAC (`401`), upstream GitHub `502`, worker/indexer/agent DLQ (`severity="critical"`), orchestrator guardrail aborts (`BUDGET_EXCEEDED`/`TIMED_OUT`/loop), and Docker sandbox timeouts
- [x] Added `opentelemetry-exporter-otlp-proto-http>=1.28.0` to `apps/api/pyproject.toml` and upgraded `apps/api/src/repomedic/core/telemetry.py` (`is_sensitive_key`, `safe_span_attributes`, `setup_telemetry` with injected `SimpleSpanProcessor` or `BatchSpanProcessor(OTLPSpanExporter)`, `get_tracer`, and `provider.shutdown()` in FastAPI lifespan `finally`); instrumented `webhook.github.receive`, `indexing.index_snapshot`, `agent.orchestrator.run` + child `agent.tool.execute`, `sandbox.docker.execute`, and `github.create_pr`
- [x] Hardened GitHub error handling: `modules/github/router.py` logs `webhook.upstream_github_error` server-side and returns generic HTTP `502` `detail="Upstream GitHub API error"` without leaking upstream exception text (updated `test_webhook_returns_502_on_upstream_github_error`); `modules/github/auth.py` updated `is_rate_limit_response` to classify `HTTP 403` + non-empty `Retry-After` (numeric or HTTP-date, even with `X-RateLimit-Remaining: 4999`) as `GitHubRateLimitError`
- [x] Added offline unit tests (`apps/api/tests/test_rate_limits_alerts_and_otel.py`, 12 tests) and live Redis/SSE/Docker/OTel integration tests (`apps/api/tests/test_rate_limits_and_otel_integration.py`, 3 tests)
- [x] Applied Slice 7.4 review fixes: moved `close_on_terminal` into `_validate_run_events_stream` and resolved `redis_client` before `sse_limiter.acquire(run_id)` in `modules/runs/router.py` (preventing permanent SSE slot leaks on HTTP `422` / pre-stream errors); sanitized `httpx.HTTPStatusError` and `httpx.HTTPError` in `WebhookAlertSink.emit` (`core/alerts.py`) so webhook secret URLs never leak into raised errors or `alert.sink_failed` logs
- [x] Applied Phase 7.4 worker OTel/alert wiring & recursive redaction fix (`fix/worker-otel-and-alert-wiring`):
  - `apps/api/src/repomedic/core/alerts.py`: added `_redact_value` so `redact_alert_details` recursively redacts sensitive keys inside `list` and `tuple` values (including arbitrarily nested dicts/lists/tuples) while preserving container types and safe values
  - `apps/workers/indexer_worker.py`: added optional `alert_dispatcher: AlertDispatcher | None = None` to `process_message` and `consume_indexing_once` forwarding to `handle_indexing_message`; owned dispatchers built from `app_settings.alert_webhook_url` are closed in `finally` (never closing caller-injected dispatchers); `run(...)` initializes `setup_telemetry(service_name=f"{settings.app.otel_service_name}-indexer", ...)` and owned `AlertDispatcher` only when `not check_only` and `all_ok`, closing/shutting both down in `finally`
  - `apps/workers/agent_worker.py`: added optional `alert_dispatcher: AlertDispatcher | None = None` to `process_message` and `consume_agent_once` forwarding to BOTH `DockerSandboxAdapter(settings=settings.sandbox, alert_dispatcher=resolved_alerts)` and `handle_agent_message`; owned dispatchers are closed in `finally` (never closing caller-injected dispatchers); `run(...)` initializes `setup_telemetry(service_name=f"{settings.app.otel_service_name}-agent", ...)` and owned `AlertDispatcher` only when `not check_only` and `all_ok`, closing/shutting both down in `finally`
  - `apps/api/tests/test_rate_limits_alerts_and_otel.py`: added 7 offline unit tests covering recursive list/tuple redaction (`redact_alert_details` & `AlertEvent`), `indexer_worker` and `agent_worker` `process_message`/`run(check_only=False, once=True)` telemetry + alert lifecycle and injection ownership, and `--check` negative cases with `OTEL_ENABLED=true` & `ALERT_WEBHOOK_URL` set (now 19 tests in that file)
- [x] **Phase 7 Exit Gates Verified:** 100% of adversarial prompt-injection, sandbox breakout/OOM/fork-bomb/tmpfs/symlink/secret-leak, worker crash-recovery (`XAUTOCLAIM` + real `proc.kill()`), rate-limit, alert-hook, OTel span-export, and GitHub hardening tests pass (`721 passed` pre-review-fix full live suite; `37 passed` post-review-fix targeted suite + `616 passed` offline suite; `22 passed` targeted + `623 passed` offline after worker OTel/alert wiring fix); frontend `typecheck`/`lint`/`build` pass with zero warnings; zero leaked containers, DB rows, or Redis keys

### Part 31 — Phase 8.1 Benchmark Dataset Contracts, Curated 36-Issue Suite & SWE-bench Lite Subset
- [x] Created `apps/api/src/repomedic/modules/evals/dataset.py`: strict frozen Pydantic v2 (`extra="forbid"`) contracts (`BenchmarkSource`, `BenchmarkCase`, `BenchmarkDataset` with `schema_version=1` & unique `case_id` enforcement), `validate_commit_sha` reuse, relative POSIX path & pytest target validation (blocking `..`, leading `/`, `\`, NUL, drive letters, and leading `-` flags), `DatasetValidationError`, `load_benchmark_dataset`, `save_benchmark_dataset` (canonical sorted JSON with LF trailing newline), and `filter_benchmark_cases`
- [x] Created `apps/api/src/repomedic/modules/evals/curated_suite.py`: deterministic generator for 36 self-contained pure-Python/Pytest bug cases across 6 multi-file packages (`ledgerflow`, `cronpulse`, `textkit`, `pathguard`, `cartengine`, `statdesk`; 6 bugs & 13 `.py` files per package, >= 25 Tree-sitter AST chunks per repo, `pyproject.toml` with `pythonpath = ["src"]`), single-bug injection per case, programmatic `difflib` gold/repro unified diffs, safe allowlisted-env `subprocess.run(..., shell=False)` git materializer (`materialize_curated_case_repo`, `materialize_curated_suite`) pinned to `2026-01-01T00:00:00Z` + `core.autocrlf=false`, and `build_curated_dataset`
- [x] Generated and checked in `evals/datasets/curated_python_36.json` (`repomedic-curated-python-36`, 36 cases with exact deterministic 40-char `commit_sha`s)
- [x] Created and checked in `evals/datasets/swebench_lite_subset.json` (`swebench-lite-subset-10`, 10 real verified Python/Pytest instances fetched from `princeton-nlp/SWE-bench_Lite` test split across `astropy/astropy`, `mwaskom/seaborn`, `pallets/flask`, `psf/requests`, and `pytest-dev/pytest`)
- [x] Created `evals/build_datasets.py` CLI (`--verify`, `--regenerate`, `--materialize-dir`) and exported all public dataset/curated symbols from `apps/api/src/repomedic/modules/evals/__init__.py`
- [x] Added offline unit tests (`apps/api/tests/test_eval_datasets.py`, 17 tests) and live Docker sandbox integration tests (`apps/api/tests/test_eval_datasets_integration.py`, 7 `@pytest.mark.integration` tests proving `TwoStageVerifier` + `DockerSandboxAdapter` pass on 1 representative case per package and fail when `gold_patch` is omitted, with zero leaked containers)

### Part 32 — Phase 8.2 Automated 3-Way `Recall@5` Retrieval Ablation Harness & Checked-In Report
- [x] Implemented `apps/api/src/repomedic/modules/evals/ablation.py`: frozen Pydantic v2 (`extra="forbid"`) models (`CaseRetrievalResult`, `ModeAblationSummary` with `EvalsView`-compatible `.to_eval_run_metrics(...)`, `AblationReport`), blind `build_retrieval_query` (strictly `issue_title` + `issue_body`), `score_case_retrieval` (exact file + exact/qualified-suffix symbol matching within `top_k`), deterministic `percentile`, `aggregate_mode_metrics` (with per-package rollups & `degraded_cases`), `render_ablation_markdown` (with embedding provenance note), `save_ablation_json`/`save_ablation_markdown` (LF), async `run_retrieval_ablation` (indexes each case once at exact pinned `commit_sha`, short per-query DB sessions, deletes temp `eval-ablation-<short_uuid>` `Repository` rows in `finally` unless `keep_snapshots=True`), and `persist_ablation_eval_runs`
- [x] Fixed circular import (`evals/__init__.py` → `evals/ablation.py` → `indexing/retrieval.py` → `evals/models.py`) by keeping `indexing.embeddings`/`indexing.retrieval` type imports under `TYPE_CHECKING` with lazy runtime imports inside `run_retrieval_ablation`
- [x] Exported all public ablation symbols from `apps/api/src/repomedic/modules/evals/__init__.py`
- [x] Created CLI runner `evals/run_ablation.py` (`--dataset`, `--limit`, `--provider {auto,hash,gemini}`, `--top-k`, `--rrf-k`, `--output-json`, `--output-md`, `--persist`, `--keep-snapshots`; defaults leave local DB clean)
- [x] Ran 36-case live PostgreSQL 16 + `pgvector` ablation (`hash-embedding-v1`, `top_k=5`, `rrf_k=60`) and checked in `evals/reports/retrieval_ablation.json` and `evals/reports/retrieval_ablation.md`
- [x] **Lexical OR-Disjunction Fix (`retrieval.py` & `indexing/__init__.py`):** Added and exported `build_lexical_tsquery_expression(query, *, max_terms=32)` (splits non-alphanumeric & camelCase boundaries, strips stopwords/1-char tokens, keeps strictly ASCII `[a-z0-9]{2,}`, deduplicates preserving order, caps at `max_terms`, returns `" | ".join(tokens)` or `None`). Updated `_query_lexical_candidates` to use `func.to_tsquery("english", expr)` (falling back to `plainto_tsquery` when `expr is None`) and `func.ts_rank(CodeChunk.search_tsv, ts_query, 32)`. Added offline & live Postgres tests (`test_retrieval_rrf.py`, `test_retrieval_integration.py`, strengthened `test_eval_ablation_integration.py`) and regenerated `evals/reports/retrieval_ablation.{json,md}`: `lexical` jumped from `0.0% (0/36)` to **`94.4%` R@1 / `100.0%` File R@5 (`36/36`) / `100.0%` Symbol R@5 (`36/36`) / `0.968` MRR@5**, and `hybrid` jumped from `58.3%` R@1 / `0.759` MRR@5 to **`86.1%` R@1 / `100.0%` File & Symbol R@5 (`36/36`) / `0.921` MRR@5**.
- [x] Added offline unit tests (`apps/api/tests/test_eval_ablation_unit.py`, 4 tests) and live PostgreSQL 16 + `pgvector` integration test (`apps/api/tests/test_eval_ablation_integration.py`, 1 test covering 6-case 3-way run, `lexical recall_at_5 > 0.0`, automatic cleanup, `persist_ablation_eval_runs`, FastAPI `GET /api/evals`, and teardown)

### Part 33 — Phase 8.3 End-to-End Resolution Benchmark Runner & Checked-In Report
- [x] Implemented `apps/api/src/repomedic/modules/evals/benchmark.py`: frozen Pydantic v2 (`extra="forbid"`) models (`BenchmarkExecutionMode`, `StageUsageSummary`, `CaseBenchmarkResult`, `E2EBenchmarkSummary` with `EvalsView`-compatible `.to_eval_run_metrics(...)`, `E2EBenchmarkReport`), pure `aggregate_e2e_metrics` (exact `SPEC.md` §7 `pass_at_1`, `patch_success_rate`, `regression_rate = regression_count / patched_count` with zero-patch guard, `Decimal` `0.000001` USD totals/averages, stage-wise `diagnosing`/`patching`/`verifying` rollups, `state_counts`, `by_package`), `build_deterministic_case_llm` (hybrid `search_code` + `RootCauseAssessment` + `apply_patch` using `gemini-2.5-flash` pricing table), LF writers + provenance-explicit `render_e2e_benchmark_markdown`, async `run_e2e_benchmark` (real `index_snapshot` + real `AgentOrchestrator` + real `ToolRegistry` + real `DockerSandboxAdapter`, short DB txs, cascading cleanup of temp `eval-bench-<short_uuid>` repos in `finally` unless `keep_runs=True`), and `persist_benchmark_eval_run` (keeping `agent`/`indexing` imports under `TYPE_CHECKING` + lazy imports to avoid circular imports)
- [x] Exported all public benchmark symbols from `apps/api/src/repomedic/modules/evals/__init__.py`
- [x] Created CLI runner `evals/run_benchmark.py` (`--dataset`, `--limit`, `--mode {deterministic,live}`, `--provider {auto,hash,gemini}`, `--timeout-seconds`, `--output-json`, `--output-md`, `--persist`, `--keep-runs`) using real `DockerSandboxAdapter` with guaranteed `close()` and `engine.dispose()` in `finally`
- [x] Ran full 36-case live PostgreSQL 16 + `pgvector` + Docker sandbox benchmark (`--mode deterministic`, `hash-embedding-v1`, `scripted-gold-baseline-v1`) and checked in `evals/reports/e2e_benchmark.json` and `evals/reports/e2e_benchmark.md` (**`100.0%` `Pass@1` `36/36`**, `100.0%` Patch Success `36/36`, `0.0%` Regression Rate `0/36`, `VERIFYING: 36`, `7.17s` median / `9.60s` p95, `3310.0` avg tokens / `$0.0020` estimated avg cost)
- [x] **Slice 8.3 Review Fixes Applied (`curated_suite.py`, `benchmark.py`, `test_eval_benchmark_unit.py`):**
  - Fixed `statdesk-percentile-unsorted-input` non-discriminating input (`[40, 10, 30, 20]` → `[40, 30, 10, 20]` so unsorted `p=25.0` produces `32.5` vs sorted `17.5`), regenerated & verified `evals/datasets/curated_python_36.json`, refreshed `evals/reports/retrieval_ablation.{json,md}`, and re-ran full 36-case live Docker benchmark to **`100.0%` `Pass@1` (`36/36`, `VERIFYING: 36`, `LOW_CONFIDENCE: 0`)**
  - Extracted `_classify_patch_outcome(static_valid, fail_to_pass_passed, pass_to_pass_passed)` in `benchmark.py` so only explicit `pass_to_pass_passed is False` marks `introduced_regression=True` (`None` is never misclassified as a regression), added `Patch.id.desc()` tie-breaker to the `Patch` query, and added `test_classify_patch_outcome_handles_nullable_p2p_accurately`
- [x] Added offline unit tests (`apps/api/tests/test_eval_benchmark_unit.py`, 3 tests) and live PostgreSQL + Docker integration test (`apps/api/tests/test_eval_benchmark_integration.py`, 1 test covering mixed outcomes `Pass@1`/regressing-patch/`LOW_CONFIDENCE` = `1/3`, `2/3`, `0.5`, automatic cleanup, `persist_benchmark_eval_run` + FastAPI `GET /api/evals`, and `0` leaked containers)

### Part 34 — Phase 8.4 `/evals` Dashboard Polish, Compose Worker Volume, Seeding CLI & Final Portfolio Docs
- [x] Updated `apps/web/src/components/evals-view.tsx`: fixed `headlineRun` selection to prefer newest `hybrid` run with `pass_at_1 !== null` (falling back to any run with `pass_at_1 !== null`, then newest `hybrid`, then `evalRuns[0]`), added runtime-guarded `readMetricString` helper, rendered provenance badges (`embedding_model` on 3-way `Recall@5` card; `execution_mode`, `llm_model`, and `cases_evaluated` on E2E headline cards), and updated empty-state copy to point to `evals/run_ablation.py --persist`, `evals/run_benchmark.py --persist`, or `evals/seed_eval_runs.py`
- [x] Updated `apps/web/src/components/sidebar.tsx` (`8 / 8`, `v1.0 · Complete`) and `apps/web/src/app/page.tsx` (`v1.0 · Control Plane`, cleaned stale phase tags on feature cards)
- [x] Created `evals/seed_eval_runs.py` CLI (`--ablation-json`, `--benchmark-json`, `--clear`) validating checked-in `retrieval_ablation.json` and `e2e_benchmark.json` and seeding/clearing 4 `[seeded]` `EvalRun` rows (moved JSON file reads into `main()` to satisfy `ruff` `ASYNC240`)
- [x] Added `apps/api/tests/test_eval_reports_and_dashboard_contract.py` (1 offline contract test + 2 `@pytest.mark.integration` order-independence tests verifying `ablation_then_benchmark` and `benchmark_then_ablation` via FastAPI `GET /api/evals` and `GET /api/evals/{id}` with clean teardown)
- [x] Updated `docker-compose.yml`: added shared named volume `snapshot_cache` mounted at `/var/lib/repomedic/snapshots` (`SNAPSHOT_CACHE_DIR`) on both `indexer-worker` and `agent-worker`, and passed optional `OTEL_ENABLED`, `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT`, and `ALERT_WEBHOOK_URL` (`${VAR:-}` defaults) to `api`, `indexer-worker`, and `agent-worker`
- [x] Finalized `evals/README.md` and root `README.md` with Mermaid system architecture + 11-state run state machine diagrams, security/hardening summary, verbatim benchmark/ablation tables with honest provenance notices, quickstart, quality gates, and all Phases 0–8 checked off `[x]`
- [x] **Phase 8 & v1.0 Exit Gates Verified:** `768 passed` across the full live PostgreSQL + Redis + Docker suite; `ruff`, `mypy --strict` (`src`, `tests`, `..\workers`), `alembic check`, `build_datasets.py --verify`, `seed_eval_runs.py` + `--clear`, `docker compose config`, frontend `typecheck`/`lint`/`build` (`8/8` routes), and strict boundary scan (`STRICT_BOUNDARY_HITS=0`) all passed with zero stray DB rows, zero Redis keys, zero leaked containers, and LF line endings

---

## Files Created / Modified

- **Root & `.github/`:** `.gitattributes`, `.gitignore`, `.env.example`, `AGENTS.md`, `CLAUDE.md`, `README.md`, `docker-compose.yml`, `.github/copilot-instructions.md`
- **Docs & Evals:** `docs/SPEC.md`, `docs/ARCHITECTURE.md`, `docs/PHASES.md`, `docs/CONVENTIONS.md`, `docs/PROGRESS.md`, `docs/adr/0001-modular-monolith-and-stack.md`, `docs/adr/0002-model-providers-and-embedding-strategy.md`, `docs/adr/0003-sse-streaming-and-observability-api.md`, `evals/README.md`
- **Backend (`apps/api/`):**
  - Phase 0: `pyproject.toml`, `Dockerfile`, `alembic.ini`, `alembic/env.py`, `alembic/script.py.mako`, `alembic/versions/.gitkeep`, `src/repomedic/__init__.py`, `src/repomedic/main.py`, `src/repomedic/core/__init__.py`, `src/repomedic/core/config.py`, `src/repomedic/core/logging.py`, `src/repomedic/core/telemetry.py`, `src/repomedic/core/db.py`, `src/repomedic/core/redis.py`, `src/repomedic/modules/__init__.py`, `src/repomedic/modules/{repos,issues,runs,indexing,agent,sandbox,github,evals}/__init__.py`, `tests/__init__.py`, `tests/test_health.py`
  - Phase 1.1:
    - Modified: `src/repomedic/core/db.py`, `alembic/env.py`, `pyproject.toml`
    - Created: `src/repomedic/core/models.py`, `src/repomedic/modules/repos/models.py`, `src/repomedic/modules/github/models.py`, `src/repomedic/modules/issues/models.py`, `src/repomedic/modules/runs/models.py`, `src/repomedic/modules/evals/models.py`, `alembic/versions/0bf508211706_initial_core_schema.py`, `tests/test_models_schema.py`, `tests/test_migrations_and_constraints.py`
  - Phase 1.2:
    - Modified: `src/repomedic/modules/runs/__init__.py`
    - Created: `src/repomedic/modules/runs/state_machine.py`, `src/repomedic/modules/runs/service.py`, `tests/test_run_state_machine.py`, `tests/test_run_state_machine_integration.py`
  - Phase 1.3:
    - Modified: `docker-compose.yml`, `src/repomedic/modules/runs/__init__.py`, `apps/workers/indexer_worker.py`, `apps/workers/agent_worker.py`
    - Created: `src/repomedic/core/streams.py`, `src/repomedic/modules/runs/outbox.py`, `src/repomedic/modules/runs/worker_consumer.py`, `tests/test_outbox_and_streams.py`, `tests/test_outbox_and_streams_integration.py`
  - Phase 1.4:
    - Modified: `src/repomedic/core/config.py`, `src/repomedic/core/db.py`, `src/repomedic/main.py`
    - Created: `src/repomedic/modules/repos/schemas.py`, `src/repomedic/modules/repos/router.py`, `src/repomedic/modules/runs/schemas.py`, `src/repomedic/modules/runs/router.py`, `src/repomedic/modules/github/schemas.py`, `src/repomedic/modules/github/service.py`, `src/repomedic/modules/github/router.py`, `tests/test_github_webhook_unit.py`, `tests/test_api_and_webhooks_integration.py`
  - Phase 2.1:
    - Modified: `.env.example`, `src/repomedic/core/config.py`, `src/repomedic/core/models.py`, `src/repomedic/modules/indexing/__init__.py`, `tests/test_models_schema.py`
    - Created: `docs/adr/0002-model-providers-and-embedding-strategy.md`, `src/repomedic/modules/indexing/models.py`, `src/repomedic/modules/indexing/snapshot_store.py`, `alembic/versions/03003be8438d_add_code_chunks_and_code_symbols.py`, `tests/test_snapshot_store.py`, `tests/test_indexing_schema_integration.py`
  - Phase 2.2:
    - Modified: `pyproject.toml`, `src/repomedic/modules/indexing/__init__.py`
    - Created: `src/repomedic/modules/indexing/ast_parser.py`, `tests/test_ast_extraction.py`
  - Phase 2.3:
    - Modified: `src/repomedic/core/config.py`, `src/repomedic/modules/indexing/__init__.py`, `apps/workers/indexer_worker.py`
    - Created: `src/repomedic/modules/indexing/embeddings.py`, `src/repomedic/modules/indexing/indexer.py`, `src/repomedic/modules/indexing/worker_handler.py`, `tests/test_embeddings.py`, `tests/test_indexing_pipeline_integration.py`
  - Phase 2.4:
    - Modified: `src/repomedic/modules/indexing/__init__.py`
    - Created: `src/repomedic/modules/indexing/retrieval.py`, `tests/test_retrieval_rrf.py`, `tests/test_retrieval_integration.py`
  - Pre-Phase-3 Hardening:
    - Modified: `src/repomedic/modules/indexing/retrieval.py`, `src/repomedic/modules/indexing/indexer.py`, `src/repomedic/modules/indexing/worker_handler.py`, `src/repomedic/modules/indexing/snapshot_store.py`, `src/repomedic/modules/github/router.py`, `apps/workers/indexer_worker.py`, `apps/workers/Dockerfile`, `tests/test_snapshot_store.py`, `tests/test_github_webhook_unit.py`, `tests/test_retrieval_rrf.py`, `tests/test_indexing_pipeline_integration.py`
  - Phase 3.1:
    - Modified: `src/repomedic/modules/agent/__init__.py`
    - Created: `src/repomedic/modules/agent/framing.py`, `src/repomedic/modules/agent/schemas.py`, `src/repomedic/modules/agent/patching.py`, `src/repomedic/modules/agent/sandbox_adapter.py`, `src/repomedic/modules/agent/registry.py`, `tests/test_agent_tools.py`, `tests/test_agent_tools_integration.py`
  - Phase 3.2:
    - Modified: `src/repomedic/core/config.py`, `src/repomedic/modules/agent/__init__.py`
    - Created: `src/repomedic/modules/agent/pricing.py`, `src/repomedic/modules/agent/llm.py`, `tests/test_llm_providers.py`
  - Phase 3.3:
    - Modified: `src/repomedic/core/config.py`, `src/repomedic/modules/agent/__init__.py`
    - Created: `src/repomedic/modules/agent/guardrails.py`, `src/repomedic/modules/agent/confidence.py`, `tests/test_agent_guardrails.py`
  - Phase 3.4:
    - Modified: `src/repomedic/modules/agent/__init__.py`, `apps/workers/agent_worker.py`
    - Created: `src/repomedic/modules/agent/orchestrator.py`, `src/repomedic/modules/agent/worker_handler.py`, `tests/test_agent_orchestrator_unit.py`, `tests/test_agent_orchestrator_integration.py`
  - Phase 4.1:
    - Modified: `pyproject.toml`, `src/repomedic/core/config.py`, `src/repomedic/modules/agent/patching.py`, `src/repomedic/modules/agent/sandbox_adapter.py`, `src/repomedic/modules/agent/registry.py`, `src/repomedic/modules/sandbox/__init__.py`, `infra/sandbox/Dockerfile.python-base`
    - Created: `src/repomedic/modules/sandbox/security.py`, `src/repomedic/modules/sandbox/workspace.py`, `src/repomedic/modules/sandbox/pytest_parser.py`, `src/repomedic/modules/sandbox/docker_runner.py`, `tests/test_sandbox_security_and_runner.py`, `tests/test_docker_sandbox_integration.py`
  - Phase 4.2:
    - Modified: `src/repomedic/modules/sandbox/__init__.py`, `src/repomedic/modules/sandbox/docker_runner.py`, `src/repomedic/modules/sandbox/security.py`, `src/repomedic/modules/agent/orchestrator.py`
    - Created: `src/repomedic/modules/sandbox/verifier.py`, `tests/test_verification_engine.py`, `tests/test_verification_engine_integration.py`
  - Phase 4.3:
    - Modified: `src/repomedic/modules/sandbox/docker_runner.py`, `src/repomedic/modules/sandbox/__init__.py`, `apps/workers/agent_worker.py`
    - Created: `tests/test_agent_worker_sandbox_unit.py`, `tests/test_phase4_worker_e2e_integration.py`
  - Phase 5.1:
    - Modified: `pyproject.toml`, `src/repomedic/core/config.py`, `src/repomedic/modules/github/__init__.py`, `.env.example`
    - Created: `src/repomedic/modules/github/errors.py`, `src/repomedic/modules/github/auth.py`, `src/repomedic/modules/github/client.py`, `tests/test_github_app_auth_and_client.py`
  - Phase 5.2:
    - Modified: `src/repomedic/modules/github/errors.py`, `src/repomedic/modules/github/client.py`, `src/repomedic/modules/github/__init__.py`
    - Created: `src/repomedic/modules/github/pr_body.py`, `src/repomedic/modules/github/pr_service.py`, `tests/test_github_pr_service_unit.py`, `tests/test_github_pr_service_integration.py`
  - Phase 5.3:
    - Modified: `src/repomedic/modules/indexing/snapshot_store.py`, `src/repomedic/modules/indexing/indexer.py`, `src/repomedic/modules/indexing/worker_handler.py`, `apps/workers/indexer_worker.py`, `src/repomedic/modules/agent/worker_handler.py`, `apps/workers/agent_worker.py`
    - Created: `tests/test_worker_pr_and_auth_fetch_unit.py`, `tests/test_phase5_e2e_pr_pipeline_integration.py`
  - Phase 5.4:
    - Modified: `src/repomedic/modules/github/client.py`, `src/repomedic/modules/github/__init__.py`, `src/repomedic/modules/github/schemas.py`, `src/repomedic/modules/github/service.py`, `src/repomedic/modules/github/router.py`, `src/repomedic/main.py`, `src/repomedic/modules/runs/router.py`, `apps/workers/indexer_worker.py`, `apps/workers/agent_worker.py`, `tests/test_github_webhook_unit.py`
    - Created: `tests/test_github_webhooks_phase5_integration.py`
  - Phase 6.1:
    - Modified: `src/repomedic/modules/runs/service.py`, `src/repomedic/modules/runs/router.py`, `src/repomedic/modules/runs/__init__.py`, `src/repomedic/modules/runs/worker_consumer.py`, `src/repomedic/modules/github/service.py`, `src/repomedic/modules/github/router.py`, `src/repomedic/modules/github/pr_service.py`, `src/repomedic/modules/indexing/worker_handler.py`, `src/repomedic/modules/agent/orchestrator.py`, `src/repomedic/modules/agent/worker_handler.py`
    - Created: `docs/adr/0003-sse-streaming-and-observability-api.md`, `src/repomedic/modules/runs/pubsub.py`, `tests/test_run_events_sse_unit.py`, `tests/test_run_events_sse_integration.py`
  - Phase 6.2:
    - Modified: `src/repomedic/modules/repos/schemas.py`, `src/repomedic/modules/repos/router.py`, `src/repomedic/modules/issues/__init__.py`, `src/repomedic/modules/runs/schemas.py`, `src/repomedic/modules/runs/router.py`, `src/repomedic/modules/evals/__init__.py`, `src/repomedic/main.py`, `apps/web/src/lib/api.ts`
    - Created: `src/repomedic/modules/issues/schemas.py`, `src/repomedic/modules/evals/schemas.py`, `src/repomedic/modules/evals/router.py`, `tests/test_observability_api_unit.py`, `tests/test_observability_api_integration.py`, `apps/web/src/lib/api-types.generated.ts`
  - Phase 7.1:
    - Modified: `src/repomedic/modules/agent/framing.py`, `src/repomedic/modules/agent/patching.py`, `src/repomedic/modules/agent/sandbox_adapter.py`, `src/repomedic/modules/github/pr_body.py`
    - Created: `tests/test_adversarial_prompt_injection.py`, `tests/test_adversarial_prompt_injection_integration.py`
  - Phase 7.2:
    - Created: `tests/test_sandbox_adversarial_unit.py`, `tests/test_sandbox_adversarial_integration.py`
  - Phase 7.3:
    - Created: `tests/test_worker_crash_recovery_integration.py`
  - Phase 7.4:
    - Modified: `.env.example`, `pyproject.toml`, `src/repomedic/core/config.py`, `src/repomedic/core/telemetry.py`, `src/repomedic/main.py`, `src/repomedic/modules/github/router.py`, `src/repomedic/modules/github/auth.py`, `src/repomedic/modules/github/pr_service.py`, `src/repomedic/modules/repos/router.py`, `src/repomedic/modules/runs/router.py`, `src/repomedic/modules/runs/worker_consumer.py`, `src/repomedic/modules/indexing/indexer.py`, `src/repomedic/modules/indexing/worker_handler.py`, `src/repomedic/modules/agent/orchestrator.py`, `src/repomedic/modules/agent/worker_handler.py`, `src/repomedic/modules/sandbox/docker_runner.py`, `tests/test_github_webhook_unit.py`
    - Created: `src/repomedic/core/alerts.py`, `src/repomedic/core/rate_limit.py`, `tests/test_rate_limits_alerts_and_otel.py`, `tests/test_rate_limits_and_otel_integration.py`
- **Workers (`apps/workers/`):** `Dockerfile`, `indexer_worker.py`, `agent_worker.py`
- **Frontend (`apps/web/`):**
  - Phase 0 scaffold: `package.json`, `package-lock.json`, `tsconfig.json`, `next.config.ts`, `eslint.config.mjs`, `components.json`, `Dockerfile`, `src/app/globals.css`, `src/app/layout.tsx`, `src/app/page.tsx`, `src/app/repos/page.tsx`, `src/app/runs/page.tsx`, `src/app/evals/page.tsx`, `src/components/providers.tsx`, `src/components/sidebar.tsx`, `src/components/system-health-card.tsx`, `src/components/ui/{button,badge,card,separator}.tsx`, `src/lib/api.ts`, `src/lib/utils.ts`
  - Phase 6.2: `src/lib/api-types.generated.ts`, updated `src/lib/api.ts`
  - Phase 6.3: created `src/lib/format.ts`, `src/components/status-badge.tsx`, `src/components/overview-metrics.tsx`, `src/components/repos-view.tsx`, `src/components/runs-view.tsx`; modified `src/components/sidebar.tsx`, `src/app/page.tsx`, `src/app/repos/page.tsx`, `src/app/runs/page.tsx`
  - Phase 6.4: created `src/lib/use-run-events-stream.ts`, `src/components/diff-verification-panel.tsx`, `src/components/run-detail-view.tsx`, `src/components/evals-view.tsx`, `src/app/runs/[id]/page.tsx`; modified `src/app/evals/page.tsx`, `src/components/sidebar.tsx`
- **Infra (`infra/`):** `postgres/init.sql`, `sandbox/Dockerfile.python-base`

---

## Verification Commands Run & Results

### Phase 8.4 Final Exit Gates — All Phases (0–8) Verified (`phase-8/dashboard-and-portfolio-packaging`, `apps/api` & `apps/web`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers ..\..\evals` | `0` | `All checks passed!` (after moving file reads into `main()` in `evals/seed_eval_runs.py`) |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 126 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\python.exe ..\workers\indexer_worker.py --check` | `0` | `ready: true` (`HashEmbeddingProvider`, `github_app_configured: false`) |
| `.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check` | `0` | `ready: true` (`sandbox: ok`, `DockerSandboxAdapter`, `github_app_configured: false`) |
| `.\.venv\Scripts\python.exe ..\..\evals\build_datasets.py --verify` | `0` | `VERIFIED: curated_python_36.json and swebench_lite_subset.json passed all checks.` |
| `.\.venv\Scripts\python.exe ..\..\evals\seed_eval_runs.py` / `--clear` | `0` | Seeded 4 rows, cleared 4 `[seeded]` rows |
| `.\.venv\Scripts\pytest.exe -v tests/test_eval_reports_and_dashboard_contract.py` | `0` | `3 passed in 2.17s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `649 passed, 119 deselected in 23.07s` |
| `.\.venv\Scripts\pytest.exe -q` (full live Postgres + Redis + Docker suite) | `0` | `768 passed in 206.34s (0:03:26)` |
| `npm run typecheck` (`apps/web`) | `0` | `tsc --noEmit` passed |
| `npm run lint` (`apps/web`) | `0` | `eslint` passed |
| `npm run build` (`apps/web`) | `0` | Next.js `16.5.3` (Turbopack) built 8/8 routes with zero warnings |
| Strict frontend import/XSS boundary scan (`apps/web/src`) | `0` | `STRICT_BOUNDARY_HITS=0` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Cleanup check confirmed `DB_TABLES=13 DB_NONZERO={}`, `REDIS_KEYS=0 []`, and LF line endings (`CR_COUNT=0`) on all 8 created/modified Slice 8.4 files (`evals-view.tsx`, `sidebar.tsx`, `page.tsx`, `seed_eval_runs.py`, `test_eval_reports_and_dashboard_contract.py`, `docker-compose.yml`, `evals/README.md`, `README.md`).

### Phase 8.3 End-to-End Resolution Benchmark (`phase-8/e2e-benchmark-reporter`, `apps/api`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\python.exe ..\..\evals\build_datasets.py --regenerate` / `--verify` | `0` | `VERIFIED: curated_python_36.json and swebench_lite_subset.json passed all checks.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers ..\..\evals` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 125 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_eval_datasets.py tests/test_eval_benchmark_unit.py tests/test_eval_benchmark_integration.py` | `0` | `21 passed in 34.16s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `648 passed, 117 deselected in 25.05s` |
| `.\.venv\Scripts\python.exe ..\..\evals\run_ablation.py` (36 curated cases, `hash-embedding-v1`, refreshed) | `0` | `vector`: `58.3%` R@1 / `100.0%` R@5 (`36/36`) / `97.2%` Sym R@5 (`35/36`) / `0.759` MRR@5 (`5.8`/`8.0` ms); `lexical`: `94.4%` R@1 / `100.0%` R@5 (`36/36`) / `100.0%` Sym R@5 (`36/36`) / `0.968` MRR@5 (`5.0`/`7.6` ms); `hybrid`: `86.1%` R@1 / `100.0%` R@5 (`36/36`) / `100.0%` Sym R@5 (`36/36`) / `0.921` MRR@5 (`7.0`/`8.4` ms) |
| `.\.venv\Scripts\python.exe ..\..\evals\run_benchmark.py --mode deterministic` (36 curated cases, live Postgres + real Docker sandbox, refreshed) | `0` | `Pass@1`: **`100.0%` (`36/36`)**, Patch Success: `100.0%` (`36/36`), Regression: `0.0%` (`0/36`), `VERIFYING: 36`, Median/p95: `7.17s` / `9.60s`, Avg Tokens: `3310.0` (`total: 119160`), Avg Cost: `$0.0020` (`total: $0.0720`) |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Provenance: `deterministic_pipeline_baseline` (`scripted-gold-baseline-v1` + `hash-embedding-v1`; estimated USD from `gemini-2.5-flash` pricing — NOT a live LLM solve rate).
- Cleanup check confirmed `DB_TABLES=13 DB_NONZERO={}`, `REDIS_KEYS=0 []`, and LF line endings (`CR_COUNT=0`) on all modified/generated files (`curated_suite.py`, `benchmark.py`, `test_eval_benchmark_unit.py`, `curated_python_36.json`, `retrieval_ablation.json`, `retrieval_ablation.md`, `e2e_benchmark.json`, `e2e_benchmark.md`).

### Phase 8.2 Automated 3-Way `Recall@5` Retrieval Ablation (`phase-8/retrieval-ablation-runner`, `apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers ..\..\evals` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 122 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_retrieval_rrf.py tests/test_retrieval_integration.py tests/test_eval_ablation_unit.py tests/test_eval_ablation_integration.py` | `0` | `23 passed in 15.31s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `645 passed, 116 deselected in 23.07s` |
| `.\.venv\Scripts\python.exe ..\..\evals\run_ablation.py` (36 curated cases, `hash-embedding-v1`, post-lexical-fix) | `0` | `vector`: `58.3%` R@1 / `100.0%` R@5 (`36/36`) / `97.2%` Sym R@5 (`35/36`) / `0.759` MRR@5 (`5.3`/`6.8` ms); `lexical`: `94.4%` R@1 / `100.0%` R@5 (`36/36`) / `100.0%` Sym R@5 (`36/36`) / `0.968` MRR@5 (`4.9`/`6.8` ms); `hybrid`: `86.1%` R@1 / `100.0%` R@5 (`36/36`) / `100.0%` Sym R@5 (`36/36`) / `0.921` MRR@5 (`6.7`/`7.9` ms) |

- Cleanup check confirmed `DB_TABLES=13 DB_NONZERO={}`, `REDIS_KEYS=0 []`, and LF line endings (`CR_COUNT=0`) on all modified/generated files (`retrieval.py`, `indexing/__init__.py`, `test_retrieval_rrf.py`, `test_retrieval_integration.py`, `test_eval_ablation_integration.py`, `evals/reports/retrieval_ablation.json`, `evals/reports/retrieval_ablation.md`, plus all Slice 8.2 files).
- Embedding provenance: `hash-embedding-v1` (deterministic offline 768-dim token-hashing provider; no `GEMINI_API_KEY` configured). Re-run with `GEMINI_API_KEY` and `--provider gemini` to measure dense semantic `gemini-embedding-001`.

### Phase 8.1 Benchmark Dataset Contracts, Curated 36-Issue Suite & SWE-bench Lite Subset (`phase-8/benchmark-dataset-and-harness`, `apps/api`, Docker Engine `29.8.0`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers ..\..\evals` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 119 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\python.exe ..\..\evals\build_datasets.py --verify` | `0` | `VERIFIED: curated_python_36.json and swebench_lite_subset.json passed all checks.` |
| `.\.venv\Scripts\pytest.exe -v tests/test_eval_datasets.py` | `0` | `17 passed in 14.57s` |
| `.\.venv\Scripts\pytest.exe -v tests/test_eval_datasets_integration.py` | `0` | `7 passed in 51.84s` (6 positive representative cases + 1 negative repro-only case) |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `640 passed, 114 deselected in 25.68s` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- LF line-ending check confirmed `CR_COUNT=0` on all 8 created/modified Slice 8.1 files (`__init__.py`, `dataset.py`, `curated_suite.py`, `test_eval_datasets.py`, `test_eval_datasets_integration.py`, `build_datasets.py`, `curated_python_36.json`, `swebench_lite_subset.json`).
- Note: `curated_suite.py` line-wrapping edits after the initial Docker run were purely string-literal splits with zero generated-file or runtime changes; `ruff`, `mypy`, and LF checks were re-run cleanly after the final wrap.

### Phase 7.4 Hardening Fix — Worker OTel/Alert Wiring & Recursive Alert Redaction (`fix/worker-otel-and-alert-wiring`, `apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 115 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\python.exe ..\workers\indexer_worker.py --check` | `0` | `ready: true` (`HashEmbeddingProvider`, `github_app_configured: false`) |
| `.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check` | `0` | `ready: true` (`sandbox: ok`, `DockerSandboxAdapter`, `github_app_configured: false`) |
| `.\.venv\Scripts\python.exe ..\workers\indexer_worker.py --check` (with `OTEL_ENABLED=true`, `OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318/v1/traces`, `ALERT_WEBHOOK_URL=https://127.0.0.1:9/unreachable`) | `0` | `ready: true` (did not hang or fail) |
| `.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check` (with `OTEL_ENABLED=true`, `OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318/v1/traces`, `ALERT_WEBHOOK_URL=https://127.0.0.1:9/unreachable`) | `0` | `ready: true` (did not hang or fail) |
| `.\.venv\Scripts\pytest.exe -v tests/test_rate_limits_alerts_and_otel.py tests/test_agent_worker_sandbox_unit.py` | `0` | `22 passed in 2.34s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `623 passed, 107 deselected in 10.09s` |

- LF line-ending check confirmed `CR_COUNT=0` on `apps/api/src/repomedic/core/alerts.py`, `apps/workers/indexer_worker.py`, `apps/workers/agent_worker.py`, and `apps/api/tests/test_rate_limits_alerts_and_otel.py`.

### Phase 7.4 Rate Limits, Alerts, OTel Export & Phase 7 Exit Gates (`apps/api` & `apps/web`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 115 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\python.exe ..\workers\indexer_worker.py --check` | `0` | `ready: true` (`HashEmbeddingProvider`, `github_app_configured: false`) |
| `.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check` | `0` | `ready: true` (`sandbox: ok`, `DockerSandboxAdapter`, `github_app_configured: false`) |
| `.\.venv\Scripts\pytest.exe -v tests/test_rate_limits_alerts_and_otel.py tests/test_rate_limits_and_otel_integration.py tests/test_run_events_sse_unit.py tests/test_run_events_sse_integration.py` | `0` | `37 passed in 8.22s` (post-review-fix) |
| `.\.venv\Scripts\pytest.exe -v tests/test_rate_limits_alerts_and_otel.py tests/test_rate_limits_and_otel_integration.py tests/test_github_webhook_unit.py tests/test_github_app_auth_and_client.py` | `0` | `47 passed in 10.31s` (pre-review-fix) |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `616 passed, 107 deselected in 9.13s` (post-review-fix) |
| `.\.venv\Scripts\pytest.exe -q` | `0` | `721 passed in 146.34s (0:02:26)` (pre-review-fix full live suite) |
| `npm run typecheck` (`apps/web`) | `0` | `tsc --noEmit` passed |
| `npm run lint` (`apps/web`) | `0` | `eslint` passed |
| `npm run build` (`apps/web`) | `0` | Next.js `16.5.3` (Turbopack) built 8/8 routes with zero warnings |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_TABLES=13 DB_NONZERO={}`), `0` stray Redis keys (`REDIS_KEYS=0 []`), and LF line endings (`CRLF_FILES= []`) on all 21 created/modified Slice 7.4 files.

### Phase 7.3 Worker Kill & Restart Recovery Drills (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 111 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_worker_crash_recovery_integration.py` | `0` | `6 passed in 14.81s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `604 passed, 104 deselected in 11.11s` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_TABLES=13 DB_NONZERO={}`), `0` stray Redis keys (`REDIS_KEYS=0 []`), and LF line endings (`CRLF_FILES= []`) on `test_worker_crash_recovery_integration.py`.

### Phase 7.2 Container Breakout, Fork-Bomb, OOM, Symlink-Escape & Secret-Leak Suite (`apps/api`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 110 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_sandbox_adversarial_unit.py tests/test_sandbox_adversarial_integration.py` | `0` | `35 passed in 13.54s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `604 passed, 98 deselected in 9.76s` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_TABLES=13 DB_NONZERO={}`), `0` stray Redis keys (`REDIS_KEYS=0 []`), `0` leaked `repomedic-sbx-*` temp dirs, and LF line endings (`CRLF_FILES= []`) on both created Slice 7.2 files.

### Phase 7.1 Adversarial Prompt-Injection & Guardrail Red-Team Suite (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 108 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_adversarial_prompt_injection.py tests/test_adversarial_prompt_injection_integration.py` | `0` | `103 passed in 4.81s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `576 passed, 91 deselected in 10.47s` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_TABLES=13 DB_NONZERO={}`), `0` stray Redis keys (`REDIS_KEYS=0 []`), and LF line endings (`CRLF_FILES= []`) on all 6 created/modified Slice 7.1 files.

### Phase 6.4 Live Run Trace, Diff & Verification Inspector, `/evals` & Phase 6 Exit Gates (`apps/web` & `apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `npm run typecheck` (`apps/web`) | `0` | `tsc --noEmit` passed |
| `npm run lint` (`apps/web`) | `0` | `eslint` passed |
| `npm run build` (`apps/web`) | `0` | Next.js `16.5.3` (Turbopack) built 8/8 routes (`/`, `/_not-found`, `/evals`, `/repos`, `/runs`, `◐ /runs/[id]`) with zero warnings |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 106 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `476 passed, 88 deselected in 11.02s` |
| `.\.venv\Scripts\pytest.exe -v tests/test_run_events_sse_unit.py tests/test_run_events_sse_integration.py tests/test_observability_api_unit.py tests/test_observability_api_integration.py` | `0` | `43 passed in 3.43s` |

### Phase 6.3 Overview, `/repos`, and `/runs` Views (`apps/web`, Node v24.8.0 / Next.js `16.5.3`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `npm run typecheck` (`apps/web`) | `0` | `tsc --noEmit` passed |
| `npm run lint` (`apps/web`) | `0` | `eslint` passed |
| `npm run build` (`apps/web`) | `0` | Next.js `16.5.3` (Turbopack) compiled & prerendered 7/7 static pages (`/`, `/_not-found`, `/evals`, `/repos`, `/runs`) with zero warnings |

### Phase 6.2 Read-Only Observability Endpoints & OpenAPI TypeScript Client (`apps/api` & `apps/web`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 106 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_observability_api_unit.py tests/test_observability_api_integration.py` | `0` | `21 passed in 2.09s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `476 passed, 88 deselected in 8.19s` |
| `.\.venv\Scripts\pytest.exe -q tests/test_api_and_webhooks_integration.py tests/test_github_webhooks_phase5_integration.py` | `0` | `5 passed in 3.21s` |
| `npm run typecheck` (`apps/web`) | `0` | `tsc --noEmit` passed |
| `npm run lint` (`apps/web`) | `0` | `eslint` passed |
| `npm run build` (`apps/web`) | `0` | Next.js `16.5.3` built 7/7 static pages |

### Phase 6.1 ADR-0003, Post-Commit Redis Pub/Sub & Native FastAPI SSE (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 101 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_run_events_sse_unit.py tests/test_run_events_sse_integration.py` | `0` | `22 passed in 1.89s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `456 passed, 87 deselected in 7.69s` |
| `.\.venv\Scripts\pytest.exe -q tests/test_api_and_webhooks_integration.py tests/test_github_webhooks_phase5_integration.py tests/test_run_state_machine_integration.py` | `0` | `17 passed in 2.92s` |

### Phase 5.4 Webhook SHA Resolution, PR/Check Tracking & Phase 5 Exit Gate (`apps/api`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 98 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_github_webhook_unit.py tests/test_api_and_webhooks_integration.py tests/test_github_webhooks_phase5_integration.py` | `0` | `20 passed in 2.36s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `436 passed, 85 deselected in 7.64s` |
| `.\.venv\Scripts\pytest.exe -q` | `0` | `521 passed in 95.07s (0:01:35)` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_TABLES= 13 DB_NONZERO= {}`), `0` stray Redis keys (`REDIS_KEYS= 0 []`), and zero CRLF files (`CRLF_FILES=`) across all 11 created/modified Slice 5.4 files.

### Phase 5.3 Worker PR Pipeline Wiring & Auth Snapshot Fetch (`apps/api`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 97 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\python.exe ..\workers\indexer_worker.py --check` | `0` | `ready: true`, `github_app_configured: false` |
| `.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check` | `0` | `ready: true`, `github_app_configured: false`, `sandbox_adapter: DockerSandboxAdapter` |
| `.\.venv\Scripts\pytest.exe -v tests/test_phase5_e2e_pr_pipeline_integration.py tests/test_phase4_worker_e2e_integration.py` | `0` | `5 passed` (all 3 Phase 5 E2E + both Phase 4 E2E passed against live Postgres/Redis/Docker) |
| `.\.venv\Scripts\pytest.exe -v tests/test_worker_pr_and_auth_fetch_unit.py` | `0` | `5 passed in 2.32s` (post `created_at` fixture fix) |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `434 passed, 83 deselected in 7.41s` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_TABLES= 13 DB_NONZERO= {}`), `0` stray Redis keys (`REDIS_KEYS= 0 []`), and zero CRLF files (`CRLF_FILES=`) across all 8 created/modified Slice 5.3 files.

### Phase 5.2 Evidence-Backed PR Service (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 95 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_github_pr_service_unit.py tests/test_github_pr_service_integration.py` | `0` | `22 passed in 2.76s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `429 passed, 80 deselected in 7.34s` |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_TABLES= 13 DB_NONZERO= {}`) and zero CRLF files (`CRLF_FILES=`) across all modified Slice 5.2 files.

### Phase 5.1 GitHub App Auth & REST Client (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 91 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v tests/test_github_app_auth_and_client.py` | `0` | `19 passed in 4.04s` |
| `.\.venv\Scripts\pytest.exe -q -m "not integration"` | `0` | `418 passed, 69 deselected in 7.73s` |

- LF line-ending check confirmed zero CRLF files (`CRLF_FILES=`) across all 8 created/modified Slice 5.1 files.

### Phase 4.3 Backend, Agent Worker & Full E2E (`apps/api`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 87 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check` | `0` | `ready: true` (`postgres: ok`, `pgvector_enabled: true`, `redis: ok`, `sandbox: ok` / `repomedic-sandbox-python:latest`, `DockerSandboxAdapter`) |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `399 passed, 69 deselected in 4.96s` |
| `.\.venv\Scripts\pytest.exe -v tests/test_phase4_worker_e2e_integration.py` | `0` | `2 passed in 19.10s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `468 passed in 80.32s (0:01:20)` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_NONZERO= {}`), `0` stray Redis keys (`REDIS_KEYS= 0 []`), and LF line endings (`CRLF_FILES= []`) on all 5 Slice 4.3 files.

### Phase 4.2 Backend & Live Docker Two-Stage Verifier (`apps/api`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 85 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `396 passed, 67 deselected in 5.79s` (post review-fix) |
| `.\.venv\Scripts\pytest.exe -v tests/test_agent_orchestrator_integration.py` | `0` | `10 passed in 14.30s` (post review-fix) |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `460 passed in 85.79s` (pre review-fix full suite; all 6 live Docker two-stage verifier cases passed) |
| `.\.venv\Scripts\pytest.exe -q tests/test_verification_engine.py` | `0` | `44 passed in 2.73s` (post-`E501` formatting pass) |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_NONZERO= {}`), `0` stray Redis keys (`REDIS_KEYS= 0 []`), and LF line endings (`CRLF_FILES= []`) on all 7 Slice 4.2 files.

### Phase 4.1 Backend & Live Docker Sandbox (`apps/api`, Docker Engine `29.8.0`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker build -f infra/sandbox/Dockerfile.python-base -t repomedic-sandbox-python:latest infra/sandbox` | `0` | Built `docker.io/library/repomedic-sandbox-python:latest` with `git`, `pytest 9.2.0`, `pytest-timeout 2.4.0`, UID `10001:10001` |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 82 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `350 passed, 60 deselected in 6.09s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `410 passed in 54.11s` |
| `docker ps -a --filter label=repomedic.sandbox=true --format "{{.ID}} {{.Status}}"` | `0` | Empty (zero leaked sandbox containers) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables (`DB_NONZERO= {}`), `0` stray Redis keys (`REDIS_KEYS= 0 []`), and LF line endings (`CRLF_FILES= []`) on all 13 created/modified files.
- Protocol note: `SandboxAdapter.run_tests` and `run_command` now accept `snapshot_root: Path` (passed from `ToolRegistry`); `MockSandboxAdapter` keeps a backwards-compatible default `snapshot_root: Path | None = None`.

### Phase 3.4 Backend & Agent Worker (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 76 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check` | `0` | `ready: true` (`postgres: ok`, `pgvector_enabled: true`, `redis: ok`, `HashEmbeddingProvider`, `llm_configured: false`, `MockSandboxAdapter`) |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `279 passed, 57 deselected in 5.04s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `336 passed in 34.83s` |

- Live cleanup check verified `0` stray DB rows across all 13 public tables, `0` stray Redis keys (`REDIS_KEYS=0 []`), and LF line endings (`CRLF=False`) on all 6 created/modified files.

### Phase 3.3 Backend (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 72 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `277 passed, 48 deselected in 6.47s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `325 passed in 26.73s` |

### Phase 3.2 Backend (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 69 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `268 passed, 48 deselected in 4.55s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `316 passed in 20.12s` |

### Phase 3.1 Backend (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 66 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `256 passed, 48 deselected in 5.51s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `304 passed in 30.83s` |

- Live cleanup check verified `0` stray DB rows across all 13 public tables, `0` stray Redis keys (`REDIS_KEYS=0 []`), and LF line endings (`CRLF=False`) on all 8 created/modified files.

### Pre-Phase-3 Hardening (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 59 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `202 passed, 47 deselected in 3.58s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `249 passed in 15.78s` |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |

- Live cleanup check verified `0` stray DB rows across all 13 public tables, `0` stray Redis keys (`KEYS *` empty), and LF line endings on all 7 modified source/Dockerfile files.

### Phase 2.4 Backend (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 59 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `197 passed, 45 deselected in 3.61s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `242 passed in 14.28s` |

- Live cleanup check verified `0` stray DB rows across all 13 public tables and `0` stray Redis keys (`KEYS *` empty).

### Phase 2.3 Backend & Indexer Worker (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 56 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `186 passed, 41 deselected in 4.46s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `227 passed in 10.53s` |
| `.\.venv\Scripts\python.exe ..\workers\indexer_worker.py --check` | `0` | `ready: true` (`postgres: ok`, `pgvector_enabled: true`, `redis: ok`, `HashEmbeddingProvider` / `hash-embedding-v1`) |

- Live cleanup check verified `0` stray DB rows across all 13 public tables and `0` stray Redis keys (`KEYS *` empty).

### Phase 2.2 Backend (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 51 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `177 passed, 38 deselected in 4.67s` |
| `.\.venv\Scripts\pytest.exe -q` | `0` | `215 passed in 7.31s` |

### Phase 2.1 Backend (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\alembic.exe upgrade head` | `0` | `Running upgrade 0bf508211706 -> 03003be8438d, add code_chunks and code_symbols` |
| `.\.venv\Scripts\alembic.exe downgrade 0bf508211706` | `0` | `Running downgrade 03003be8438d -> 0bf508211706, add code_chunks and code_symbols` |
| `.\.venv\Scripts\alembic.exe upgrade head` | `0` | `Running upgrade 0bf508211706 -> 03003be8438d, add code_chunks and code_symbols` |
| `.\.venv\Scripts\alembic.exe check` | `0` | `No new upgrade operations detected.` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 49 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `169 passed, 38 deselected in 3.30s` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `207 passed in 5.69s` |

- Live DB check confirmed `alembic_version = 03003be8438d` and `0` stray rows across all 13 public tables (`code_chunks`, `code_symbols`, `eval_runs`, `issues`, `outbox_events`, `patches`, `pull_requests`, `repo_snapshots`, `repositories`, `run_events`, `run_steps`, `runs`, `webhook_deliveries`).

### Phase 1.4 Backend (`apps/api`, `DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 45 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `151 passed, 29 deselected in 1.84s` |
| `.\.venv\Scripts\pytest.exe -v` (live Postgres + Redis) | `0` | `180 passed in 3.47s` |

- Live cleanup check verified `0` stray DB rows (`repos=0, issues=0, deliveries=0, runs=0, run_events=0, outbox_events=0`) and `0` stray Redis keys (`KEYS *` empty).

### Phase 1.3 Backend, Workers & Compose (`DATABASE_URL` on `localhost:5435`, `REDIS_URL` on `localhost:6381`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `docker compose config --quiet` | `0` | Valid |
| `docker compose --profile workers config --quiet` | `0` | Valid |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 36 source files` |
| `.\.venv\Scripts\mypy.exe ..\workers` | `0` | `Success: no issues found in 2 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `141 passed, 26 deselected in 1.28s` |
| `.\.venv\Scripts\pytest.exe -v` (live Postgres + Redis) | `0` | `167 passed in 2.73s` |
| `.\.venv\Scripts\python.exe ..\workers\indexer_worker.py --check` | `0` | `ready: true` (`postgres: ok`, `pgvector_enabled: true`, `redis: ok`) |
| `.\.venv\Scripts\python.exe ..\workers\agent_worker.py --check` | `0` | `ready: true` (`postgres: ok`, `pgvector_enabled: true`, `redis: ok`) |

- Live cleanup check verified `0` stray DB rows (`repos=0, runs=0, run_events=0, outbox_events=0`) and `0` stray Redis keys (`KEYS *` empty).

### Phase 1.2 Backend (`apps/api`, Python 3.12.10 virtualenv `.venv`, PostgreSQL 16 + `pgvector 0.8.7` on `localhost:5435`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 31 source files` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `132 passed, 21 deselected in 2.29s` |
| `.\.venv\Scripts\pytest.exe -v` (with `DATABASE_URL` on `localhost:5435`) | `0` | `153 passed in 3.12s` |

- Live DB check after test run verified `0` stray rows in `repositories`, `issues`, `runs`, and `run_events`.

### Phase 1.1 Backend (`apps/api`, Python 3.12.10 virtualenv `.venv`, PostgreSQL 16 + `pgvector 0.8.7` on `localhost:5435`)
| Command | Exit Code | Result |
| :--- | :---: | :--- |
| `.\.venv\Scripts\alembic.exe upgrade head` | `0` | `Running upgrade  -> 0bf508211706, initial core schema` |
| `.\.venv\Scripts\alembic.exe downgrade base` | `0` | `Running downgrade 0bf508211706 -> , initial core schema` |
| `.\.venv\Scripts\alembic.exe upgrade head` | `0` | `Running upgrade  -> 0bf508211706, initial core schema` |
| `.\.venv\Scripts\ruff.exe check src tests alembic ..\workers` | `0` | `All checks passed!` |
| `.\.venv\Scripts\mypy.exe src tests` | `0` | `Success: no issues found in 27 source files` |
| `.\.venv\Scripts\pytest.exe -v` | `0` | `18 passed in 1.52s` |
| `.\.venv\Scripts\pytest.exe -v -m "not integration"` | `0` | `9 passed, 9 deselected in 1.03s` |

- Live DB inspection verified all 11 domain tables + `alembic_version` (`0bf508211706`), `vector` extension `0.8.7` intact, and `0` stray rows left in `repositories`, `runs`, `webhook_deliveries`, and `eval_runs`.

### Phase 0 Backend Baseline (`apps/api`, Python 3.12.10 virtualenv `.venv`)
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
5. **Strict Phase 0 scope upheld:** No business DB tables, no Alembic revisions, no Tree-sitter parsing, no LLM calls, no Redis Streams consumer loops, and no Docker SDK sandbox execution were implemented in Phase 0.
6. **Host port collisions for Compose `postgres`/`redis`:** On this machine, port `5432` is occupied by `sih_postgis_db` (`postgis/postgis:15-3.4`) and port `6379` is occupied by `inkloom_redis` (`redis:7-alpine`). RepoMedic's `repo-issue-ai-postgres-1` (`pgvector/pgvector:pg16`) runs on `POSTGRES_PORT=5435` (`DATABASE_URL=postgresql+asyncpg://repomedic:repomedic_dev_password@localhost:5435/repomedic`), and `repo-issue-ai-redis-1` (`redis:7-alpine`) runs on `REDIS_PORT=6381` (`REDIS_URL=redis://localhost:6381/0`). `docker-compose.yml` parameterizes both host ports with backwards-compatible defaults (`${POSTGRES_PORT:-5432}`, `${REDIS_PORT:-6379}`).
7. **`pull_requests.run_id` cascade choice:** Set `ondelete="CASCADE"` (instead of `RESTRICT`) so deleting a `repositories` row cleanly cascades through `runs` and `pull_requests` without an order-dependent foreign-key violation.
8. **`run_events` `(run_id, seq)` index:** The `UNIQUE (run_id, seq)` constraint (`uq_run_events_run_id_seq`) creates the backing B-tree index on `(run_id, seq)` automatically in PostgreSQL, avoiding a redundant duplicate non-unique index.
9. **`redis-py` 8.2.1 typing boundary:** Isolated `redis-py` union-typed `xreadgroup`/`xautoclaim`/`xadd` response and input boundaries inside `apps/api/src/repomedic/core/streams.py` with zero `# type: ignore` or `# noqa` suppressions.
10. **Phase 2.1 Windows & PostgreSQL identifier fixes:**
    - Autogenerated unique constraint name `uq_code_chunks_snapshot_id_file_path_start_line_end_line_content_sha256` exceeded PostgreSQL's 63-char identifier limit (71 chars); replaced with explicit `name="uq_code_chunks_snapshot_span_sha"`.
    - Shortened snapshot staging directory name to `.staging-<8-hex>` and added `core.longpaths=true` so git init/fetch under deep Windows temp paths does not hit `MAX_PATH`.
    - `test_resolve_safe_path_rejects_escaping_symlink` uses a real symlink and passed on this host (includes a fallback guard if another Windows environment lacks symlink privilege).
    - `pgvector` Python client version installed in `.venv` is `0.5.1`.
11. **Phase 2.2 Tree-sitter notes:**
    - Installed `tree-sitter==0.27.0` and `tree-sitter-python==0.25.0`; both passed `mypy --strict` natively with zero `# type: ignore` suppressions.
    - Chunks are sliced as full 1-indexed source lines (`start_line`..`end_line` inclusive) so indentation stays uniform and aligns 1:1 with future `get_file` windows.
    - Call receivers that are themselves attribute expressions (e.g., `decimal.Decimal(...)`, `self._apply_rate(...)`) are emitted strictly as `CALL` references without duplicating the immediate callee as an `ATTRIBUTE` reference.
12. **Phase 2.3 Indexing Pipeline & Worker notes:**
    - `GeminiEmbeddingProvider` authenticates exclusively via the `x-goog-api-key` header and redacts the key from any error preview text.
    - `indexer_worker.py` uses `GeminiEmbeddingProvider` when `GEMINI_API_KEY` is non-empty and falls back to deterministic offline `HashEmbeddingProvider` (`hash-embedding-v1`) for local development/testing.
    - `worker_consumer.py` remains untouched so all Phase 1 worker tests remain backwards-compatible.
13. **Phase 2.4 Retrieval notes:**
    - All lexical search uses `plainto_tsquery('english', query)` (never raw `to_tsquery`), and all `LIKE` patterns (`path_prefix` and symbol suffix matching) escape `\`, `%`, and `_` with `ESCAPE '\'`.
    - Phase 2.3, 2.4, and Pre-Phase-3 hardening fixes are all committed on history leading to `c04bdae`.
14. **Phase 5/6 Compose Backlog:** Wire a dedicated `OutboxRelay` runner and a shared snapshot cache volume between `indexer-worker` and `agent-worker` in `docker-compose.yml` during Phase 5/6 deployment wiring.

---

## Exact Next Task for Next Agent

**RepoMedic v1.0 (Phases 0–8) is complete and verified.** Recommended optional post-v1.0 follow-ups:

1. Commit and merge `phase-8/dashboard-and-portfolio-packaging` into `main` and tag `v1.0.0`.
2. Re-run `evals/run_ablation.py --provider gemini --persist` and `evals/run_benchmark.py --mode live --provider gemini --persist` with live `GEMINI_API_KEY` (and optional `XAI_API_KEY`) to publish live-LLM metrics alongside the deterministic baselines.
3. Optionally extend `evals/` with remote cloning support for `swebench_lite_subset.json` in a dedicated sandboxed runner environment.
