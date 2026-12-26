"""SQLAlchemy 2.0 ORM models for repositories and commit-pinned snapshots."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from repomedic.core.db import Base, enum_check_sql

DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    ".github/workflows/",
    "Dockerfile",
    ".env",
)


class SnapshotStatus(StrEnum):
    """Lifecycle status for a commit-pinned repository snapshot."""

    PENDING = "PENDING"
    INDEXING = "INDEXING"
    READY = "READY"
    FAILED = "FAILED"


class Repository(Base):
    """Registered GitHub repository and its test/safety configuration."""

    __tablename__ = "repositories"
    __table_args__ = (UniqueConstraint("owner", "name"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    owner: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    default_branch: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        default="main",
        server_default=text("'main'"),
    )
    test_command: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        default="pytest",
        server_default=text("'pytest'"),
    )
    protected_paths: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: list(DEFAULT_PROTECTED_PATHS),
        server_default=text('\'[".github/workflows/", "Dockerfile", ".env"]\'::jsonb'),
    )
    installation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    @property
    def full_name(self) -> str:
        """Canonical owner/name identifier."""
        return f"{self.owner}/{self.name}"


class RepoSnapshot(Base):
    """Immutable snapshot metadata bound to (repository_id, commit_sha)."""

    __tablename__ = "repo_snapshots"
    __table_args__ = (
        UniqueConstraint("repository_id", "commit_sha"),
        CheckConstraint(enum_check_sql("status", SnapshotStatus), name="status_valid"),
        CheckConstraint("index_version >= 1", name="index_version_positive"),
        Index("ix_repo_snapshots_repository_id_status", "repository_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=SnapshotStatus.PENDING.value,
        server_default=text("'PENDING'"),
    )
    index_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    indexed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
