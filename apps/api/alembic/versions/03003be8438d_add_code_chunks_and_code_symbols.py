"""add code_chunks and code_symbols

Revision ID: 03003be8438d
Revises: 0bf508211706
Create Date: 2026-12-26 12:53:54.547307
"""

from __future__ import annotations

from collections.abc import Sequence

import pgvector.sqlalchemy
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "03003be8438d"
down_revision: str | None = "0bf508211706"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SEARCH_TSV_EXPR = (
    "to_tsvector('english', coalesce(symbol_name, '') || ' ' || "
    "coalesce(qualified_name, '') || ' ' || file_path || ' ' || content)"
)


def upgrade() -> None:
    op.create_table(
        "code_chunks",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("snapshot_id", sa.UUID(), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column("file_path", sa.String(length=1024), nullable=False),
        sa.Column("chunk_kind", sa.String(length=32), nullable=False),
        sa.Column("symbol_name", sa.String(length=255), nullable=True),
        sa.Column("qualified_name", sa.String(length=512), nullable=True),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("embedding_model", sa.String(length=128), nullable=False),
        sa.Column("embedding", pgvector.sqlalchemy.Vector(dim=768), nullable=False),
        sa.Column(
            "search_tsv",
            postgresql.TSVECTOR(),
            sa.Computed(_SEARCH_TSV_EXPR, persisted=True),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "chunk_kind IN ('module_header', 'class', 'function', 'method')",
            name=op.f("ck_code_chunks_chunk_kind_valid"),
        ),
        sa.CheckConstraint(
            "end_line >= start_line",
            name=op.f("ck_code_chunks_end_line_gte_start_line"),
        ),
        sa.CheckConstraint(
            "start_line >= 1",
            name=op.f("ck_code_chunks_start_line_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["repo_snapshots.id"],
            name=op.f("fk_code_chunks_snapshot_id_repo_snapshots"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_code_chunks")),
        sa.UniqueConstraint(
            "snapshot_id",
            "file_path",
            "start_line",
            "end_line",
            "content_sha256",
            name="uq_code_chunks_snapshot_span_sha",
        ),
    )
    op.create_index(
        "ix_code_chunks_commit_file",
        "code_chunks",
        ["commit_sha", "file_path"],
        unique=False,
    )
    op.create_index(
        "ix_code_chunks_embedding_hnsw",
        "code_chunks",
        ["embedding"],
        unique=False,
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.create_index(
        "ix_code_chunks_search_tsv",
        "code_chunks",
        ["search_tsv"],
        unique=False,
        postgresql_using="gin",
    )
    op.create_index(
        "ix_code_chunks_snapshot_commit",
        "code_chunks",
        ["snapshot_id", "commit_sha"],
        unique=False,
    )
    op.create_table(
        "code_symbols",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("snapshot_id", sa.UUID(), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column("symbol_name", sa.String(length=255), nullable=False),
        sa.Column("qualified_name", sa.String(length=512), nullable=True),
        sa.Column("entry_kind", sa.String(length=16), nullable=False),
        sa.Column("symbol_kind", sa.String(length=32), nullable=False),
        sa.Column("file_path", sa.String(length=1024), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("enclosing_symbol", sa.String(length=512), nullable=True),
        sa.Column("signature", sa.Text(), nullable=True),
        sa.Column("docstring", sa.Text(), nullable=True),
        sa.Column("context", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "entry_kind IN ('definition', 'reference')",
            name=op.f("ck_code_symbols_entry_kind_valid"),
        ),
        sa.CheckConstraint(
            "symbol_kind IN ('module', 'class', 'function', 'method', "
            "'call', 'import', 'attribute')",
            name=op.f("ck_code_symbols_symbol_kind_valid"),
        ),
        sa.CheckConstraint(
            "end_line >= start_line",
            name=op.f("ck_code_symbols_end_line_gte_start_line"),
        ),
        sa.CheckConstraint(
            "start_line >= 1",
            name=op.f("ck_code_symbols_start_line_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["repo_snapshots.id"],
            name=op.f("fk_code_symbols_snapshot_id_repo_snapshots"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_code_symbols")),
    )
    op.create_index(
        "ix_code_symbols_commit_file",
        "code_symbols",
        ["commit_sha", "file_path"],
        unique=False,
    )
    op.create_index(
        "ix_code_symbols_snapshot_name_kind",
        "code_symbols",
        ["snapshot_id", "symbol_name", "entry_kind"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_code_symbols_snapshot_name_kind", table_name="code_symbols")
    op.drop_index("ix_code_symbols_commit_file", table_name="code_symbols")
    op.drop_table("code_symbols")
    op.drop_index("ix_code_chunks_snapshot_commit", table_name="code_chunks")
    op.drop_index("ix_code_chunks_search_tsv", table_name="code_chunks", postgresql_using="gin")
    op.drop_index(
        "ix_code_chunks_embedding_hnsw",
        table_name="code_chunks",
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.drop_index("ix_code_chunks_commit_file", table_name="code_chunks")
    op.drop_table("code_chunks")
