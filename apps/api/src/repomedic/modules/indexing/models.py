"""SQLAlchemy 2.0 ORM models for commit-pinned code chunks and symbols."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from repomedic.core.db import Base, enum_check_sql

EMBEDDING_DIMENSIONS: int = 768


class ChunkKind(StrEnum):
    """AST chunk category stored in code_chunks."""

    MODULE_HEADER = "module_header"
    CLASS = "class"
    FUNCTION = "function"
    METHOD = "method"


class SymbolEntryKind(StrEnum):
    """Whether a code_symbols row represents a definition or a reference."""

    DEFINITION = "definition"
    REFERENCE = "reference"


class SymbolKind(StrEnum):
    """Python symbol category stored in code_symbols."""

    MODULE = "module"
    CLASS = "class"
    FUNCTION = "function"
    METHOD = "method"
    CALL = "call"
    IMPORT = "import"
    ATTRIBUTE = "attribute"


_SEARCH_TSV_EXPRESSION = (
    "to_tsvector('english', coalesce(symbol_name, '') || ' ' || "
    "coalesce(qualified_name, '') || ' ' || file_path || ' ' || content)"
)


class CodeChunk(Base):
    """AST-derived Python code chunk with pinned pgvector embedding and tsvector."""

    __tablename__ = "code_chunks"
    __table_args__ = (
        UniqueConstraint(
            "snapshot_id",
            "file_path",
            "start_line",
            "end_line",
            "content_sha256",
            name="uq_code_chunks_snapshot_span_sha",
        ),
        CheckConstraint(enum_check_sql("chunk_kind", ChunkKind), name="chunk_kind_valid"),
        CheckConstraint("start_line >= 1", name="start_line_positive"),
        CheckConstraint("end_line >= start_line", name="end_line_gte_start_line"),
        Index("ix_code_chunks_snapshot_commit", "snapshot_id", "commit_sha"),
        Index("ix_code_chunks_commit_file", "commit_sha", "file_path"),
        Index("ix_code_chunks_search_tsv", "search_tsv", postgresql_using="gin"),
        Index(
            "ix_code_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("repo_snapshots.id", ondelete="CASCADE"),
        nullable=False,
    )
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    file_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    chunk_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    qualified_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(128), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(
        Vector(EMBEDDING_DIMENSIONS),
        nullable=False,
    )
    search_tsv: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(_SEARCH_TSV_EXPRESSION, persisted=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class CodeSymbol(Base):
    """Extracted Python symbol definition or reference pinned to a snapshot commit."""

    __tablename__ = "code_symbols"
    __table_args__ = (
        CheckConstraint(enum_check_sql("entry_kind", SymbolEntryKind), name="entry_kind_valid"),
        CheckConstraint(enum_check_sql("symbol_kind", SymbolKind), name="symbol_kind_valid"),
        CheckConstraint("start_line >= 1", name="start_line_positive"),
        CheckConstraint("end_line >= start_line", name="end_line_gte_start_line"),
        Index("ix_code_symbols_snapshot_name_kind", "snapshot_id", "symbol_name", "entry_kind"),
        Index("ix_code_symbols_commit_file", "commit_sha", "file_path"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("repo_snapshots.id", ondelete="CASCADE"),
        nullable=False,
    )
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    symbol_name: Mapped[str] = mapped_column(String(255), nullable=False)
    qualified_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    entry_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    file_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    enclosing_symbol: Mapped[str | None] = mapped_column(String(512), nullable=True)
    signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    docstring: Mapped[str | None] = mapped_column(Text, nullable=True)
    context: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
