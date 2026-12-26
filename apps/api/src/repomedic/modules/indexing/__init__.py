"""Indexing domain module (Phase 2): snapshots, AST chunking, pgvector, tsvector, and RRF."""

from repomedic.modules.indexing.ast_parser import (
    DEFAULT_MAX_FILE_BYTES,
    ExtractedChunk,
    ExtractedSymbol,
    FileAstExtraction,
    SnapshotAstExtraction,
    extract_snapshot_ast,
    module_name_from_path,
    parse_python_source,
)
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
    "DEFAULT_MAX_FILE_BYTES",
    "EMBEDDING_DIMENSIONS",
    "SNAPSHOT_COMPLETE_MARKER",
    "ChunkKind",
    "CodeChunk",
    "CodeSymbol",
    "ExtractedChunk",
    "ExtractedSymbol",
    "FileAstExtraction",
    "InvalidCommitShaError",
    "PathEscapeError",
    "SnapshotAstExtraction",
    "SnapshotCheckoutError",
    "SnapshotError",
    "SymbolEntryKind",
    "SymbolKind",
    "extract_snapshot_ast",
    "iter_python_files",
    "materialize_snapshot",
    "module_name_from_path",
    "parse_python_source",
    "resolve_safe_path",
    "validate_commit_sha",
]
