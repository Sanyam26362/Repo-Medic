# ADR 0002: Model Providers and Pinned Embedding Strategy

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Phase 2 introduces commit-pinned semantic vector indexing (`pgvector` HNSW cosine index) alongside PostgreSQL full-text search (`tsvector` GIN index), and Phase 3 introduces bounded agent reasoning over repository code. Mixing vectors from different embedding models or dimensions inside a single `pgvector` index corrupts similarity rankings and breaks distance semantics. At the same time, automated CI and local unit/integration tests must run deterministically without live API keys or external network calls.

## Decision

1. **Single Pinned Embedding Space (Phase 2):**
   - Standardize on Gemini `gemini-embedding-001` with `output_dimensionality=768`, stored in PostgreSQL as `vector(768)` (`EMBEDDING_DIMENSIONS = 768`) with an HNSW cosine index (`vector_cosine_ops`).
   - Record `embedding_model` on every `code_chunks` row so provenance is explicit and auditable.
   - **Never mix vectors from different embedding models in one index.** Changing the embedding model or dimensionality requires a dedicated migration / re-index strategy rather than silently writing incompatible vectors into existing snapshots.
2. **Embedding Outage Fallback:**
   - During indexing, transient embedding API failures are retried with exponential backoff before marking a snapshot failed.
   - During live retrieval, if query-time embedding generation is unavailable, retrieval degrades explicitly to `lexical`-only mode (`tsvector` GIN) rather than returning corrupted rankings or failing silently.
3. **Agent Reasoning LLM Providers (Phase 3):**
   - Use **Gemini** as the primary reasoning provider with **Grok** (xAI OpenAI-compatible API) as fallback behind a typed `LLMProvider` abstraction.
   - Account for input tokens, output tokens, and USD cost on every call (persisted to `run_steps` and rolled up to `runs`).
4. **Deterministic Offline Test Provider:**
   - Provide a deterministic offline `HashEmbeddingProvider` producing normalized 768-dim vectors so unit and integration tests exercise schema constraints, `pgvector` cosine distance, `tsvector` search, and RRF ranking with zero API keys or external network dependencies.

## Alternatives Considered

- **Mixing multiple embedding providers inside one `code_chunks.embedding` column:** Rejected because vectors from distinct embedding models occupy incompatible semantic spaces even when truncated or projected to the same dimension.
- **Higher-dimensional embeddings (1536 or 3072 dims):** Rejected for v1 because `vector(768)` balances retrieval fidelity, PostgreSQL storage footprint, HNSW index build speed, and `pgvector` HNSW dimension limits (standard `vector` HNSW supports up to 2000 dims).
- **Single vendor lock-in for Phase 3 reasoning LLMs:** Rejected because introducing a typed `LLMProvider` boundary keeps provider fallback (Gemini → Grok) and deterministic test fakes simple without leaking vendor SDK types into orchestration logic.
- **Requiring live API keys for CI/integration tests:** Rejected because tests must remain fast, repeatable, offline, and free of flaky network/quota failures.

## Consequences

- `code_chunks.embedding` is strictly typed as `vector(768)` with `ix_code_chunks_embedding_hnsw` (`hnsw`, `vector_cosine_ops`), enforcing dimensionality invariants at the database layer.
- Every chunk carries `embedding_model`, enabling safe audits and future zero-ambiguity re-indexing if the embedding model changes.
- Live retrieval stays resilient during embedding provider outages via explicit `lexical`-only degradation.
- Phase 2/3 configuration placeholders remain strictly in `AppSettings` (never `SandboxSettings`) so untrusted sandbox containers never receive model credentials.
