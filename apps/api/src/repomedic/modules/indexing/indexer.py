"""Idempotent commit-pinned snapshot indexing pipeline."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from opentelemetry.trace import StatusCode
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.logging import get_logger
from repomedic.core.telemetry import get_tracer, safe_span_attributes
from repomedic.modules.indexing.ast_parser import extract_snapshot_ast
from repomedic.modules.indexing.embeddings import (
    EmbeddingError,
    EmbeddingProvider,
    EmbeddingTaskType,
    build_chunk_embedding_text,
)
from repomedic.modules.indexing.models import EMBEDDING_DIMENSIONS, CodeChunk, CodeSymbol
from repomedic.modules.indexing.snapshot_store import materialize_snapshot, validate_commit_sha
from repomedic.modules.repos.models import RepoSnapshot, SnapshotStatus

logger = get_logger(__name__)
tracer = get_tracer("repomedic.indexing")


@dataclass(frozen=True, slots=True)
class IndexSnapshotResult:
    """Summary returned by `index_snapshot`."""

    snapshot_id: uuid.UUID
    repository_id: uuid.UUID
    commit_sha: str
    status: SnapshotStatus
    chunks_count: int
    symbols_count: int
    files_parsed: int
    files_skipped: int
    reused_existing: bool
    embedding_model: str


async def _mark_snapshot_failed(
    session_factory: async_sessionmaker[AsyncSession],
    snapshot_id: uuid.UUID,
) -> None:
    try:
        async with session_factory() as session:
            await session.execute(
                update(RepoSnapshot)
                .where(
                    RepoSnapshot.id == snapshot_id,
                    RepoSnapshot.status != SnapshotStatus.READY.value,
                )
                .values(status=SnapshotStatus.FAILED.value, updated_at=datetime.now(UTC))
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - preserve original indexing exception
        logger.warning(
            "indexing.mark_failed_error",
            snapshot_id=str(snapshot_id),
            error=f"{type(exc).__name__}: {exc}",
        )


async def index_snapshot(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    repository_id: uuid.UUID,
    commit_sha: str,
    source_url_or_path: str,
    cache_root: Path,
    embedding_provider: EmbeddingProvider,
    force_reindex: bool = False,
    timeout_seconds: float = 120.0,
    auth_token: str | None = None,
) -> IndexSnapshotResult:
    """Materialize, AST-parse, embed, and persist a commit-pinned repository snapshot.

    Never holds a database transaction open across git subprocess or embedding API calls.
    """
    with tracer.start_as_current_span(
        "indexing.index_snapshot",
        attributes=safe_span_attributes(
            {
                "repository_id": str(repository_id),
                "commit_sha": commit_sha,
                "force_reindex": force_reindex,
                "embedding_model": embedding_provider.model_name,
            }
        ),
    ) as span:
        try:
            result = await _index_snapshot_impl(
                session_factory=session_factory,
                repository_id=repository_id,
                commit_sha=commit_sha,
                source_url_or_path=source_url_or_path,
                cache_root=cache_root,
                embedding_provider=embedding_provider,
                force_reindex=force_reindex,
                timeout_seconds=timeout_seconds,
                auth_token=auth_token,
            )
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(StatusCode.ERROR, type(exc).__name__)
            raise
        span.set_attribute("snapshot_id", str(result.snapshot_id))
        span.set_attribute("chunks_count", result.chunks_count)
        span.set_attribute("symbols_count", result.symbols_count)
        span.set_attribute("reused_existing", result.reused_existing)
        return result


async def _index_snapshot_impl(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    repository_id: uuid.UUID,
    commit_sha: str,
    source_url_or_path: str,
    cache_root: Path,
    embedding_provider: EmbeddingProvider,
    force_reindex: bool = False,
    timeout_seconds: float = 120.0,
    auth_token: str | None = None,
) -> IndexSnapshotResult:
    normalized_sha = validate_commit_sha(commit_sha)
    if embedding_provider.dimensions != EMBEDDING_DIMENSIONS:
        raise EmbeddingError(
            f"Embedding provider dimensions mismatch: expected {EMBEDDING_DIMENSIONS}, "
            f"got {embedding_provider.dimensions}"
        )

    # Phase 1: short DB transaction to upsert/lock RepoSnapshot and check idempotency.
    async with session_factory() as session:
        insert_stmt = (
            pg_insert(RepoSnapshot)
            .values(
                repository_id=repository_id,
                commit_sha=normalized_sha,
                status=SnapshotStatus.PENDING.value,
                index_version=1,
            )
            .on_conflict_do_nothing(index_elements=["repository_id", "commit_sha"])
        )
        await session.execute(insert_stmt)

        snapshot = await session.scalar(
            select(RepoSnapshot)
            .where(
                RepoSnapshot.repository_id == repository_id,
                RepoSnapshot.commit_sha == normalized_sha,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if snapshot is None:
            raise RuntimeError("Failed to upsert or lock repo_snapshots row")

        snapshot_id = snapshot.id
        if snapshot.status == SnapshotStatus.READY.value and not force_reindex:
            chunks_count = int(
                (
                    await session.execute(
                        select(func.count(CodeChunk.id)).where(CodeChunk.snapshot_id == snapshot_id)
                    )
                ).scalar_one()
            )
            symbols_count = int(
                (
                    await session.execute(
                        select(func.count(CodeSymbol.id)).where(
                            CodeSymbol.snapshot_id == snapshot_id
                        )
                    )
                ).scalar_one()
            )
            existing_model = await session.scalar(
                select(CodeChunk.embedding_model)
                .where(CodeChunk.snapshot_id == snapshot_id)
                .limit(1)
            )
            await session.commit()
            return IndexSnapshotResult(
                snapshot_id=snapshot_id,
                repository_id=repository_id,
                commit_sha=normalized_sha,
                status=SnapshotStatus.READY,
                chunks_count=chunks_count,
                symbols_count=symbols_count,
                files_parsed=0,
                files_skipped=0,
                reused_existing=True,
                embedding_model=existing_model or embedding_provider.model_name,
            )

        snapshot.status = SnapshotStatus.INDEXING.value
        snapshot.updated_at = datetime.now(UTC)
        await session.commit()

    try:
        # Phase 2: git checkout + Tree-sitter AST extraction strictly outside DB transactions.
        snapshot_dir = await materialize_snapshot(
            source_url_or_path=source_url_or_path,
            repository_id=repository_id,
            commit_sha=normalized_sha,
            cache_root=cache_root,
            timeout_seconds=timeout_seconds,
            auth_token=auth_token,
        )
        extraction = await asyncio.to_thread(extract_snapshot_ast, snapshot_dir)

        # Phase 3: embeddings strictly outside DB transactions.
        vectors: list[list[float]] = []
        if extraction.chunks:
            texts = [build_chunk_embedding_text(chunk) for chunk in extraction.chunks]
            vectors = await embedding_provider.embed_texts(
                texts,
                task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT,
            )
            if len(vectors) != len(extraction.chunks):
                raise EmbeddingError(
                    f"Embedding vector count mismatch: expected {len(extraction.chunks)}, "
                    f"got {len(vectors)}"
                )
            for idx, vec in enumerate(vectors):
                if len(vec) != EMBEDDING_DIMENSIONS:
                    raise EmbeddingError(
                        f"Embedding vector dimension mismatch at index {idx}: "
                        f"expected {EMBEDDING_DIMENSIONS}, got {len(vec)}"
                    )

        # Phase 4: short atomic DB transaction locking snapshot BEFORE replacing rows.
        now_utc = datetime.now(UTC)
        async with session_factory() as session:
            locked_snapshot = await session.scalar(
                select(RepoSnapshot)
                .where(RepoSnapshot.id == snapshot_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if locked_snapshot is None:
                raise RuntimeError(f"Snapshot {snapshot_id} disappeared during indexing commit")

            if locked_snapshot.status == SnapshotStatus.READY.value and not force_reindex:
                existing_chunks = int(
                    (
                        await session.execute(
                            select(func.count(CodeChunk.id)).where(
                                CodeChunk.snapshot_id == snapshot_id
                            )
                        )
                    ).scalar_one()
                )
                existing_symbols = int(
                    (
                        await session.execute(
                            select(func.count(CodeSymbol.id)).where(
                                CodeSymbol.snapshot_id == snapshot_id
                            )
                        )
                    ).scalar_one()
                )
                existing_model = await session.scalar(
                    select(CodeChunk.embedding_model)
                    .where(CodeChunk.snapshot_id == snapshot_id)
                    .limit(1)
                )
                await session.commit()
                return IndexSnapshotResult(
                    snapshot_id=snapshot_id,
                    repository_id=repository_id,
                    commit_sha=normalized_sha,
                    status=SnapshotStatus.READY,
                    chunks_count=existing_chunks,
                    symbols_count=existing_symbols,
                    files_parsed=0,
                    files_skipped=0,
                    reused_existing=True,
                    embedding_model=existing_model or embedding_provider.model_name,
                )

            await session.execute(delete(CodeChunk).where(CodeChunk.snapshot_id == snapshot_id))
            await session.execute(delete(CodeSymbol).where(CodeSymbol.snapshot_id == snapshot_id))

            chunk_rows = [
                CodeChunk(
                    snapshot_id=snapshot_id,
                    commit_sha=normalized_sha,
                    file_path=chunk.file_path,
                    chunk_kind=chunk.chunk_kind.value,
                    symbol_name=chunk.symbol_name,
                    qualified_name=chunk.qualified_name,
                    start_line=chunk.start_line,
                    end_line=chunk.end_line,
                    content=chunk.content,
                    content_sha256=chunk.content_sha256,
                    embedding_model=embedding_provider.model_name,
                    embedding=vector,
                )
                for chunk, vector in zip(extraction.chunks, vectors, strict=True)
            ]
            symbol_rows = [
                CodeSymbol(
                    snapshot_id=snapshot_id,
                    commit_sha=normalized_sha,
                    symbol_name=sym.symbol_name,
                    qualified_name=sym.qualified_name,
                    entry_kind=sym.entry_kind.value,
                    symbol_kind=sym.symbol_kind.value,
                    file_path=sym.file_path,
                    start_line=sym.start_line,
                    end_line=sym.end_line,
                    enclosing_symbol=sym.enclosing_symbol,
                    signature=sym.signature,
                    docstring=sym.docstring,
                    context=sym.context,
                )
                for sym in extraction.symbols
            ]

            if chunk_rows:
                session.add_all(chunk_rows)
            if symbol_rows:
                session.add_all(symbol_rows)

            locked_snapshot.status = SnapshotStatus.READY.value
            locked_snapshot.indexed_at = now_utc
            locked_snapshot.updated_at = now_utc
            await session.commit()

        logger.info(
            "indexing.snapshot_completed",
            repository_id=str(repository_id),
            snapshot_id=str(snapshot_id),
            commit_sha=normalized_sha,
            chunks_count=len(extraction.chunks),
            symbols_count=len(extraction.symbols),
            files_parsed=extraction.files_parsed,
            files_skipped=extraction.files_skipped,
            embedding_model=embedding_provider.model_name,
        )
        return IndexSnapshotResult(
            snapshot_id=snapshot_id,
            repository_id=repository_id,
            commit_sha=normalized_sha,
            status=SnapshotStatus.READY,
            chunks_count=len(extraction.chunks),
            symbols_count=len(extraction.symbols),
            files_parsed=extraction.files_parsed,
            files_skipped=extraction.files_skipped,
            reused_existing=False,
            embedding_model=embedding_provider.model_name,
        )
    except Exception:
        await _mark_snapshot_failed(session_factory, snapshot_id)
        raise
