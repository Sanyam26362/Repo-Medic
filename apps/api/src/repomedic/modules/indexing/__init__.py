"""Indexing domain module (Phase 2): snapshots, AST chunking, pgvector, tsvector, and RRF."""

from repomedic.modules.indexing.models import (
    EMBEDDING_DIMENSIONS,
    ChunkKind,
    CodeChunk,
    CodeSymbol,
    SymbolEntryKind,
    SymbolKind,
)
from repomedic.modules.indexing.snapshot_store import (
    SNAPSHOT_COMPLETE_MARKER,
    InvalidCommitShaError,
    PathEscapeError,
    SnapshotCheckoutError,
    SnapshotError,
    iter_python_files,
    materialize_snapshot,
    resolve_safe_path,
    validate_commit_sha,
)

__all__ = [
    "EMBEDDING_DIMENSIONS",
    "SNAPSHOT_COMPLETE_MARKER",
    "ChunkKind",
    "CodeChunk",
    "CodeSymbol",
    "InvalidCommitShaError",
    "PathEscapeError",
    "SnapshotCheckoutError",
    "SnapshotError",
    "SymbolEntryKind",
    "SymbolKind",
    "iter_python_files",
    "materialize_snapshot",
    "resolve_safe_path",
    "validate_commit_sha",
]
