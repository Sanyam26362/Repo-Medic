# ADR 0003: Live SSE Streaming and Observability API

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Phase 6 introduces real-time observability for RepoMedic runs so the Next.js 16 dashboard can follow state transitions, tool execution, verification outcomes, and post-PR GitHub webhook updates with low latency and zero missed events on reconnect.

At the same time, earlier phases already established `GET /api/runs/{run_id}/events` returning a JSON array (`list[RunEventResponse]`) used by REST callers, tests, and OpenAPI schema generation (`npm run gen:api`). Replacing that route's media type with `text/event-stream` would break existing clients and complicate typed REST codegen. Additionally, publishing events directly from domain helpers before PostgreSQL commits would risk leaking uncommitted or rolled-back events to live subscribers, while holding a database session open across a long-lived SSE stream would exhaust the connection pool.

## Decision

1. **Preserve JSON REST Endpoint & Add Dedicated Native SSE Route:**
   - Keep `GET /api/runs/{run_id}/events` strictly as `application/json` returning `list[RunEventResponse]` for backwards compatibility, polling fallbacks, and clean OpenAPI TypeScript codegen.
   - Add `GET /api/runs/{run_id}/events/stream` using FastAPI's native `fastapi.sse.EventSourceResponse` and `ServerSentEvent` (built into FastAPI `0.168.4`, no extra PyPI dependency).
   - Validate `Last-Event-ID` (`400 Bad Request` on invalid values, taking precedence over `after_seq`) and `Run` existence (`404 Not Found` if missing) in a FastAPI dependency using a short `session_factory()` block **before** starting the stream.
   - Emit `Cache-Control: no-cache` and `X-Accel-Buffering: no` (enforced by FastAPI `EventSourceResponse`).
2. **Post-Commit Redis Pub/Sub Publishing (`runs:{run_id}:events`):**
   - Keep `append_run_event` and `transition_run_state` strictly `flush()`-only so callers continue to own transaction boundaries.
   - Track flushed `RunEvent` rows on `session.sync_session.info` with an `after_rollback` listener that clears pending events on rollback, so rolled-back transactions publish zero messages.
   - Provide `commit_and_publish_run_events(session, redis_client)` which pops pending events, snapshots them as immutable `RunEventResponse` objects prior to `await session.commit()`, commits PostgreSQL, and only then issues best-effort Redis `PUBLISH` calls in ascending `seq` order to channel `runs:{run_id}:events`.
   - Treat Pub/Sub publishing as best-effort: log a structured warning (`run_events.pubsub_publish_failed`) on transient Redis errors and never raise to fail an already-committed PostgreSQL transaction.
3. **Subscribe-Before-Replay & `seq` Deduplication:**
   - `stream_run_events` subscribes to `runs:{run_id}:events` **first**, then replays missed rows from PostgreSQL (`seq > last_sent_seq ORDER BY seq ASC`) using short-lived sessions (never holding an `AsyncSession` across yields or Pub/Sub waits).
   - Live Pub/Sub messages with `seq <= last_sent_seq` are deduplicated and skipped.
   - When a Pub/Sub message arrives with `seq > last_sent_seq + 1` (missed or out-of-order notification), the streamer performs a short PostgreSQL catch-up query (`seq > last_sent_seq ORDER BY seq ASC`) so clients observe strictly monotonic sequences with zero gaps.
   - Malformed Pub/Sub payloads are logged and skipped without terminating the stream.
   - Periodic SSE keepalive comments (`: keepalive`) are emitted during idle intervals, and `close_on_terminal` defaults to `False` so post-`PR_CREATED` GitHub webhook events (`github.pr_merged`, `github.pr_checks_failed`, etc.) continue streaming; when `close_on_terminal=True`, any co-committed trailing events are drained from PostgreSQL before closing cleanly.
   - Always call `pubsub.unsubscribe(channel)` and `pubsub.aclose()` inside `finally`.

## Alternatives Considered

- **Replacing `GET /api/runs/{run_id}/events` with SSE directly:** Rejected because it breaks existing JSON callers, complicates `openapi-typescript` REST generation, and prevents simple JSON inspection endpoints.
- **Publishing to Redis Pub/Sub inside `append_run_event` before `commit()`:** Rejected because a subsequent rollback or failed commit would broadcast phantom events that do not exist in PostgreSQL.
- **Polling PostgreSQL in a tight loop instead of Redis Pub/Sub:** Rejected due to higher latency and unnecessary read load on PostgreSQL for idle dashboard connections.
- **Adding `sse-starlette` as an external dependency:** Rejected because FastAPI `0.168.4` ships native `fastapi.sse.EventSourceResponse` and `ServerSentEvent` with OpenAPI 3.2 support.

## Consequences

- Zero breaking changes to Phase 1–5 REST endpoints, worker signatures, or database schemas (no Alembic migration required).
- PostgreSQL `run_events` remains the single durable source of truth; Redis Pub/Sub acts solely as a low-latency notification channel, making transient Redis hiccups fully recoverable on reconnect or gap catch-up.
- Reconnecting SSE clients sending `Last-Event-ID` receive every missed event in exact monotonic order with zero gaps and zero duplicates.
- Dashboard observability views in Slices 6.2–6.4 can rely on strongly typed JSON endpoints alongside `/api/runs/{run_id}/events/stream`.
