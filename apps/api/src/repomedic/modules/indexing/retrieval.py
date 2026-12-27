"""Commit-pinned hybrid retrieval (pgvector + tsvector + RRF) and symbol/reference lookup."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from repomedic.core.logging import get_logger
from repomedic.modules.evals.models import RetrievalMode
from repomedic.modules.indexing.embeddings import (
    EmbeddingError,
    EmbeddingProvider,
    EmbeddingTaskType,
)
from repomedic.modules.indexing.models import (
    EMBEDDING_DIMENSIONS,
    CodeChunk,
    CodeSymbol,
    SymbolEntryKind,
)
from repomedic.modules.indexing.snapshot_store import validate_commit_sha
from repomedic.modules.repos.models import RepoSnapshot

logger = get_logger(__name__)

DEFAULT_RRF_K: int = 60
MAX_TOP_K: int = 50
MAX_SYMBOL_RESULTS: int = 50
_MIN_CANDIDATE_POOL: int = 40
_CANDIDATE_MULTIPLIER: int = 4
_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_LEXICAL_TOKEN_RE = re.compile(r"[a-z0-9]+", re.ASCII)
_LEXICAL_STOPWORDS: frozenset[str] = frozenset(
    {
        "about",
        "after",
        "all",
        "also",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "during",
        "each",
        "else",
        "for",
        "from",
        "had",
        "has",
        "have",
        "here",
        "how",
        "if",
        "in",
        "instead",
        "into",
        "is",
        "it",
        "its",
        "just",
        "like",
        "may",
        "might",
        "more",
        "most",
        "must",
        "no",
        "not",
        "of",
        "on",
        "only",
        "onto",
        "or",
        "other",
        "our",
        "over",
        "same",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "under",
        "upon",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "within",
        "without",
        "would",
        "you",
        "your",
    }
)


def build_lexical_tsquery_expression(query: str, *, max_terms: int = 32) -> str | None:
    """Build a safe OR-disjunction PostgreSQL `to_tsquery` string from natural-language/code text.

    Splits on non-alphanumeric separators and camelCase boundaries, removes stopwords and 1-char
    tokens, keeps strictly ASCII `[a-z0-9]{2,}` tokens, deduplicates preserving order, and caps at
    `max_terms`. Returns `None` if no safe searchable tokens remain.
    """
    if max_terms < 1:
        raise ValueError(f"max_terms must be >= 1, got {max_terms}")
    split_camel = _CAMEL_BOUNDARY_1.sub(r"\1 \2", query)
    split_camel = _CAMEL_BOUNDARY_2.sub(r"\1 \2", split_camel)
    tokens: list[str] = []
    seen: set[str] = set()
    for token in _LEXICAL_TOKEN_RE.findall(split_camel.lower()):
        if len(token) < 2 or token in _LEXICAL_STOPWORDS or token in seen:
            continue
        seen.add(token)
        tokens.append(token)
        if len(tokens) >= max_terms:
            break
    if not tokens:
        return None
    return " | ".join(tokens)


class RetrievalError(Exception):
    """Base exception for retrieval validation and commit-pin failures."""


class SnapshotCommitMismatchError(RetrievalError):
    """Raised when snapshot_id is missing or does not match the requested commit_sha."""


@dataclass(frozen=True, slots=True)
class RrfFusionEntry:
    """Fused Reciprocal Rank Fusion score and contributing 1-indexed ranks."""

    rrf_score: float
    vector_rank: int | None
    lexical_rank: int | None


class CodeSearchHit(BaseModel):
    """Single ranked code chunk matching SPEC.md §3 `search_code` output shape."""

    model_config = ConfigDict(frozen=True)

    chunk_id: uuid.UUID
    file_path: str
    chunk_kind: str
    start_line: int
    end_line: int
    symbol_name: str | None
    qualified_name: str | None
    snippet: str
    rrf_score: float
    vector_rank: int | None
    lexical_rank: int | None
    vector_distance: float | None
    lexical_score: float | None


class SearchCodeResponse(BaseModel):
    """Commit-pinned search response with explicit mode/degradation metadata."""

    model_config = ConfigDict(frozen=True)

    snapshot_id: uuid.UUID
    commit_sha: str
    requested_mode: RetrievalMode
    effective_mode: RetrievalMode
    degraded_to_lexical: bool
    hits: list[CodeSearchHit]


class SymbolDefinitionHit(BaseModel):
    """Symbol definition matching SPEC.md §3 `get_symbol` output shape."""

    model_config = ConfigDict(frozen=True)

    symbol_id: uuid.UUID
    symbol_name: str
    qualified_name: str | None
    symbol_kind: str
    file_path: str
    start_line: int
    end_line: int
    enclosing_symbol: str | None
    signature: str | None
    docstring: str | None
    body: str | None


class SymbolReferenceHit(BaseModel):
    """Symbol reference matching SPEC.md §3 `get_references` output shape."""

    model_config = ConfigDict(frozen=True)

    symbol_id: uuid.UUID
    symbol_name: str
    qualified_name: str | None
    symbol_kind: str
    file_path: str
    line: int
    end_line: int
    enclosing_symbol: str | None
    context: str | None


@dataclass(frozen=True, slots=True)
class _CandidateChunk:
    chunk_id: uuid.UUID
    file_path: str
    chunk_kind: str
    start_line: int
    end_line: int
    symbol_name: str | None
    qualified_name: str | None
    content: str


def escape_like(value: str) -> str:
    """Escape SQL LIKE special characters (backslash, percent, underscore)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_path_prefix(path_prefix: str) -> str:
    """Validate and normalize a relative POSIX path prefix for safe LIKE matching."""
    if "\x00" in path_prefix:
        raise RetrievalError(f"path_prefix contains NUL byte: {path_prefix!r}")

    normalized = path_prefix.strip().replace("\\", "/")
    if not normalized:
        raise RetrievalError("path_prefix must be non-empty")

    if (
        path_prefix.startswith(("/", "\\"))
        or normalized.startswith("/")
        or PurePosixPath(normalized).is_absolute()
        or PureWindowsPath(path_prefix).is_absolute()
    ):
        raise RetrievalError(f"Absolute path_prefix is not allowed: {path_prefix!r}")

    if ".." in PurePosixPath(normalized).parts or ".." in PureWindowsPath(path_prefix).parts:
        raise RetrievalError(
            f"Path traversal ('..') is not allowed in path_prefix: {path_prefix!r}"
        )

    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized:
        raise RetrievalError("path_prefix must be non-empty")
    return normalized


def fuse_rrf_rankings(
    vector_ids: Sequence[uuid.UUID],
    lexical_ids: Sequence[uuid.UUID],
    *,
    k: int = DEFAULT_RRF_K,
) -> dict[uuid.UUID, RrfFusionEntry]:
    """Fuse dense vector and lexical ranked ID lists using Reciprocal Rank Fusion."""
    if k < 1:
        raise ValueError(f"rrf k must be >= 1, got {k}")

    vector_ranks: dict[uuid.UUID, int] = {}
    for item_id in vector_ids:
        if item_id not in vector_ranks:
            vector_ranks[item_id] = len(vector_ranks) + 1

    lexical_ranks: dict[uuid.UUID, int] = {}
    for item_id in lexical_ids:
        if item_id not in lexical_ranks:
            lexical_ranks[item_id] = len(lexical_ranks) + 1

    all_ids = set(vector_ranks) | set(lexical_ranks)
    fused: dict[uuid.UUID, RrfFusionEntry] = {}
    for item_id in all_ids:
        v_rank = vector_ranks.get(item_id)
        l_rank = lexical_ranks.get(item_id)
        score = 0.0
        if v_rank is not None:
            score += 1.0 / (k + v_rank)
        if l_rank is not None:
            score += 1.0 / (k + l_rank)
        fused[item_id] = RrfFusionEntry(
            rrf_score=score,
            vector_rank=v_rank,
            lexical_rank=l_rank,
        )
    return fused


async def _verify_snapshot_commit(
    session: AsyncSession,
    *,
    snapshot_id: uuid.UUID,
    commit_sha: str,
) -> None:
    persisted_sha = await session.scalar(
        select(RepoSnapshot.commit_sha).where(RepoSnapshot.id == snapshot_id)
    )
    if persisted_sha is None:
        raise SnapshotCommitMismatchError(f"Snapshot {snapshot_id} does not exist")
    if persisted_sha.lower() != commit_sha:
        raise SnapshotCommitMismatchError(
            f"Snapshot {snapshot_id} is pinned to commit {persisted_sha}, not {commit_sha}"
        )


async def _embed_query(
    embedding_provider: EmbeddingProvider,
    query: str,
) -> list[float]:
    vectors = await embedding_provider.embed_texts(
        [query],
        task_type=EmbeddingTaskType.RETRIEVAL_QUERY,
    )
    if len(vectors) != 1:
        raise EmbeddingError(
            f"Query embedding returned {len(vectors)} vectors; expected exactly 1"
        )
    vector = vectors[0]
    if len(vector) != EMBEDDING_DIMENSIONS:
        raise EmbeddingError(
            f"Query embedding dimension mismatch: expected {EMBEDDING_DIMENSIONS}, "
            f"got {len(vector)}"
        )
    return vector


async def _query_vector_candidates(
    session: AsyncSession,
    *,
    snapshot_id: uuid.UUID,
    commit_sha: str,
    query_vector: list[float],
    like_prefix: str | None,
    candidate_limit: int,
) -> tuple[list[uuid.UUID], dict[uuid.UUID, _CandidateChunk], dict[uuid.UUID, float]]:
    distance = CodeChunk.embedding.cosine_distance(query_vector).label("vector_distance")
    stmt = (
        select(
            CodeChunk.id,
            CodeChunk.file_path,
            CodeChunk.chunk_kind,
            CodeChunk.start_line,
            CodeChunk.end_line,
            CodeChunk.symbol_name,
            CodeChunk.qualified_name,
            CodeChunk.content,
            distance,
        )
        .where(
            CodeChunk.snapshot_id == snapshot_id,
            CodeChunk.commit_sha == commit_sha,
        )
        .order_by(distance.asc(), CodeChunk.file_path.asc(), CodeChunk.start_line.asc())
        .limit(candidate_limit)
    )
    if like_prefix is not None:
        stmt = stmt.where(CodeChunk.file_path.like(f"{like_prefix}%", escape="\\"))

    rows = (await session.execute(stmt)).all()
    ids: list[uuid.UUID] = []
    chunks: dict[uuid.UUID, _CandidateChunk] = {}
    distances: dict[uuid.UUID, float] = {}
    for row in rows:
        chunk_id: uuid.UUID = row.id
        ids.append(chunk_id)
        chunks[chunk_id] = _CandidateChunk(
            chunk_id=chunk_id,
            file_path=row.file_path,
            chunk_kind=row.chunk_kind,
            start_line=row.start_line,
            end_line=row.end_line,
            symbol_name=row.symbol_name,
            qualified_name=row.qualified_name,
            content=row.content,
        )
        distances[chunk_id] = float(row.vector_distance)
    return ids, chunks, distances


async def _query_lexical_candidates(
    session: AsyncSession,
    *,
    snapshot_id: uuid.UUID,
    commit_sha: str,
    query: str,
    like_prefix: str | None,
    candidate_limit: int,
) -> tuple[list[uuid.UUID], dict[uuid.UUID, _CandidateChunk], dict[uuid.UUID, float]]:
    lex_expr = build_lexical_tsquery_expression(query)
    if lex_expr is not None:
        ts_query = func.to_tsquery("english", lex_expr)
    else:
        ts_query = func.plainto_tsquery("english", query)
    rank_expr = func.ts_rank(CodeChunk.search_tsv, ts_query, 32).label("lexical_score")
    stmt = (
        select(
            CodeChunk.id,
            CodeChunk.file_path,
            CodeChunk.chunk_kind,
            CodeChunk.start_line,
            CodeChunk.end_line,
            CodeChunk.symbol_name,
            CodeChunk.qualified_name,
            CodeChunk.content,
            rank_expr,
        )
        .where(
            CodeChunk.snapshot_id == snapshot_id,
            CodeChunk.commit_sha == commit_sha,
            CodeChunk.search_tsv.op("@@")(ts_query),
        )
        .order_by(rank_expr.desc(), CodeChunk.file_path.asc(), CodeChunk.start_line.asc())
        .limit(candidate_limit)
    )
    if like_prefix is not None:
        stmt = stmt.where(CodeChunk.file_path.like(f"{like_prefix}%", escape="\\"))

    rows = (await session.execute(stmt)).all()
    ids: list[uuid.UUID] = []
    chunks: dict[uuid.UUID, _CandidateChunk] = {}
    scores: dict[uuid.UUID, float] = {}
    for row in rows:
        chunk_id: uuid.UUID = row.id
        ids.append(chunk_id)
        chunks[chunk_id] = _CandidateChunk(
            chunk_id=chunk_id,
            file_path=row.file_path,
            chunk_kind=row.chunk_kind,
            start_line=row.start_line,
            end_line=row.end_line,
            symbol_name=row.symbol_name,
            qualified_name=row.qualified_name,
            content=row.content,
        )
        scores[chunk_id] = float(row.lexical_score)
    return ids, chunks, scores


async def search_code(
    session: AsyncSession,
    *,
    snapshot_id: uuid.UUID,
    commit_sha: str,
    query: str,
    top_k: int = 10,
    mode: RetrievalMode = RetrievalMode.HYBRID,
    path_prefix: str | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    rrf_k: int = DEFAULT_RRF_K,
) -> SearchCodeResponse:
    """Search AST chunks pinned strictly to `(snapshot_id, commit_sha)`."""
    normalized_sha = validate_commit_sha(commit_sha)
    normalized_query = query.strip()
    if not normalized_query:
        raise ValueError("query must be non-empty")
    if not (1 <= top_k <= MAX_TOP_K):
        raise ValueError(f"top_k must be between 1 and {MAX_TOP_K}, got {top_k}")
    if rrf_k < 1:
        raise ValueError(f"rrf_k must be >= 1, got {rrf_k}")

    like_prefix: str | None = None
    if path_prefix is not None:
        like_prefix = escape_like(normalize_path_prefix(path_prefix))

    # Perform outbound embedding HTTP I/O strictly BEFORE opening any DB transaction.
    candidate_limit = max(top_k * _CANDIDATE_MULTIPLIER, _MIN_CANDIDATE_POOL)
    effective_mode = mode
    degraded_to_lexical = False
    query_vector: list[float] | None = None

    if mode in (RetrievalMode.VECTOR, RetrievalMode.HYBRID):
        if embedding_provider is None:
            if mode is RetrievalMode.VECTOR:
                raise EmbeddingError("embedding_provider is required for vector retrieval mode")
            effective_mode = RetrievalMode.LEXICAL
            degraded_to_lexical = True
            logger.warning(
                "retrieval.degraded_to_lexical",
                snapshot_id=str(snapshot_id),
                commit_sha=normalized_sha,
                reason="missing_embedding_provider",
            )
        else:
            try:
                query_vector = await _embed_query(embedding_provider, normalized_query)
            except EmbeddingError as exc:
                if mode is RetrievalMode.VECTOR:
                    raise
                effective_mode = RetrievalMode.LEXICAL
                degraded_to_lexical = True
                logger.warning(
                    "retrieval.degraded_to_lexical",
                    snapshot_id=str(snapshot_id),
                    commit_sha=normalized_sha,
                    reason=f"{type(exc).__name__}: {exc}",
                )

    await _verify_snapshot_commit(session, snapshot_id=snapshot_id, commit_sha=normalized_sha)

    vector_ids: list[uuid.UUID] = []
    lexical_ids: list[uuid.UUID] = []
    candidates: dict[uuid.UUID, _CandidateChunk] = {}
    vector_distances: dict[uuid.UUID, float] = {}
    lexical_scores: dict[uuid.UUID, float] = {}

    if effective_mode in (RetrievalMode.VECTOR, RetrievalMode.HYBRID) and query_vector is not None:
        vector_ids, v_chunks, vector_distances = await _query_vector_candidates(
            session,
            snapshot_id=snapshot_id,
            commit_sha=normalized_sha,
            query_vector=query_vector,
            like_prefix=like_prefix,
            candidate_limit=candidate_limit,
        )
        candidates.update(v_chunks)

    if effective_mode in (RetrievalMode.LEXICAL, RetrievalMode.HYBRID):
        lexical_ids, l_chunks, lexical_scores = await _query_lexical_candidates(
            session,
            snapshot_id=snapshot_id,
            commit_sha=normalized_sha,
            query=normalized_query,
            like_prefix=like_prefix,
            candidate_limit=candidate_limit,
        )
        for chunk_id, chunk in l_chunks.items():
            candidates.setdefault(chunk_id, chunk)

    fused = fuse_rrf_rankings(vector_ids, lexical_ids, k=rrf_k)

    def _sort_key(item: tuple[uuid.UUID, RrfFusionEntry]) -> tuple[float, float, str, int, str]:
        chunk_id, entry = item
        chunk = candidates[chunk_id]
        best_rank = min(
            float(entry.vector_rank) if entry.vector_rank is not None else math.inf,
            float(entry.lexical_rank) if entry.lexical_rank is not None else math.inf,
        )
        return (-entry.rrf_score, best_rank, chunk.file_path, chunk.start_line, str(chunk_id))

    ordered = sorted(fused.items(), key=_sort_key)[:top_k]
    hits = [
        CodeSearchHit(
            chunk_id=chunk_id,
            file_path=candidates[chunk_id].file_path,
            chunk_kind=candidates[chunk_id].chunk_kind,
            start_line=candidates[chunk_id].start_line,
            end_line=candidates[chunk_id].end_line,
            symbol_name=candidates[chunk_id].symbol_name,
            qualified_name=candidates[chunk_id].qualified_name,
            snippet=candidates[chunk_id].content,
            rrf_score=entry.rrf_score,
            vector_rank=entry.vector_rank,
            lexical_rank=entry.lexical_rank,
            vector_distance=vector_distances.get(chunk_id),
            lexical_score=lexical_scores.get(chunk_id),
        )
        for chunk_id, entry in ordered
    ]

    return SearchCodeResponse(
        snapshot_id=snapshot_id,
        commit_sha=normalized_sha,
        requested_mode=mode,
        effective_mode=effective_mode,
        degraded_to_lexical=degraded_to_lexical,
        hits=hits,
    )


async def get_symbol(
    session: AsyncSession,
    *,
    snapshot_id: uuid.UUID,
    commit_sha: str,
    symbol_name: str,
    file_path: str | None = None,
    max_results: int = 20,
) -> list[SymbolDefinitionHit]:
    """Lookup symbol definitions pinned strictly to `(snapshot_id, commit_sha)`."""
    normalized_sha = validate_commit_sha(commit_sha)
    normalized_symbol = symbol_name.strip()
    if not normalized_symbol:
        raise ValueError("symbol_name must be non-empty")
    if not (1 <= max_results <= MAX_SYMBOL_RESULTS):
        raise ValueError(
            f"max_results must be between 1 and {MAX_SYMBOL_RESULTS}, got {max_results}"
        )

    normalized_file_path: str | None = None
    if file_path is not None:
        normalized_file_path = normalize_path_prefix(file_path)

    await _verify_snapshot_commit(session, snapshot_id=snapshot_id, commit_sha=normalized_sha)

    suffix_pattern = f"%.{escape_like(normalized_symbol)}"
    stmt = (
        select(CodeSymbol)
        .where(
            CodeSymbol.snapshot_id == snapshot_id,
            CodeSymbol.commit_sha == normalized_sha,
            CodeSymbol.entry_kind == SymbolEntryKind.DEFINITION.value,
            or_(
                CodeSymbol.symbol_name == normalized_symbol,
                CodeSymbol.qualified_name == normalized_symbol,
                CodeSymbol.qualified_name.like(suffix_pattern, escape="\\"),
            ),
        )
        .order_by(CodeSymbol.file_path.asc(), CodeSymbol.start_line.asc(), CodeSymbol.id.asc())
        .limit(max_results)
    )
    if normalized_file_path is not None:
        stmt = stmt.where(CodeSymbol.file_path == normalized_file_path)

    symbols = list((await session.scalars(stmt)).all())
    if not symbols:
        return []

    span_keys = list({(s.file_path, s.start_line, s.end_line) for s in symbols})
    chunk_stmt = select(
        CodeChunk.file_path,
        CodeChunk.start_line,
        CodeChunk.end_line,
        CodeChunk.content,
    ).where(
        CodeChunk.snapshot_id == snapshot_id,
        CodeChunk.commit_sha == normalized_sha,
        tuple_(CodeChunk.file_path, CodeChunk.start_line, CodeChunk.end_line).in_(span_keys),
    )
    bodies_by_span: dict[tuple[str, int, int], str] = {}
    for row in (await session.execute(chunk_stmt)).all():
        bodies_by_span.setdefault((row.file_path, row.start_line, row.end_line), row.content)

    return [
        SymbolDefinitionHit(
            symbol_id=sym.id,
            symbol_name=sym.symbol_name,
            qualified_name=sym.qualified_name,
            symbol_kind=sym.symbol_kind,
            file_path=sym.file_path,
            start_line=sym.start_line,
            end_line=sym.end_line,
            enclosing_symbol=sym.enclosing_symbol,
            signature=sym.signature,
            docstring=sym.docstring,
            body=bodies_by_span.get((sym.file_path, sym.start_line, sym.end_line)),
        )
        for sym in symbols
    ]


async def get_references(
    session: AsyncSession,
    *,
    snapshot_id: uuid.UUID,
    commit_sha: str,
    symbol_name: str,
    max_results: int = 50,
) -> list[SymbolReferenceHit]:
    """Lookup symbol references pinned strictly to `(snapshot_id, commit_sha)`."""
    normalized_sha = validate_commit_sha(commit_sha)
    normalized_symbol = symbol_name.strip()
    if not normalized_symbol:
        raise ValueError("symbol_name must be non-empty")
    if not (1 <= max_results <= MAX_SYMBOL_RESULTS):
        raise ValueError(
            f"max_results must be between 1 and {MAX_SYMBOL_RESULTS}, got {max_results}"
        )

    await _verify_snapshot_commit(session, snapshot_id=snapshot_id, commit_sha=normalized_sha)

    suffix_pattern = f"%.{escape_like(normalized_symbol)}"
    stmt = (
        select(CodeSymbol)
        .where(
            CodeSymbol.snapshot_id == snapshot_id,
            CodeSymbol.commit_sha == normalized_sha,
            CodeSymbol.entry_kind == SymbolEntryKind.REFERENCE.value,
            or_(
                CodeSymbol.symbol_name == normalized_symbol,
                CodeSymbol.qualified_name == normalized_symbol,
                CodeSymbol.qualified_name.like(suffix_pattern, escape="\\"),
            ),
        )
        .order_by(CodeSymbol.file_path.asc(), CodeSymbol.start_line.asc(), CodeSymbol.id.asc())
        .limit(max_results)
    )
    symbols = list((await session.scalars(stmt)).all())
    return [
        SymbolReferenceHit(
            symbol_id=sym.id,
            symbol_name=sym.symbol_name,
            qualified_name=sym.qualified_name,
            symbol_kind=sym.symbol_kind,
            file_path=sym.file_path,
            line=sym.start_line,
            end_line=sym.end_line,
            enclosing_symbol=sym.enclosing_symbol,
            context=sym.context,
        )
        for sym in symbols
    ]
