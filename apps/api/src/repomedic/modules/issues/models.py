"""SQLAlchemy 2.0 ORM models for normalized GitHub issues."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from repomedic.core.db import Base, enum_check_sql


class IssueState(StrEnum):
    """Normalized GitHub issue state."""

    OPEN = "OPEN"
    CLOSED = "CLOSED"


class Issue(Base):
    """Normalized GitHub issue belonging to a registered repository."""

    __tablename__ = "issues"
    __table_args__ = (
        UniqueConstraint("repository_id", "issue_number"),
        CheckConstraint("issue_number > 0", name="issue_number_positive"),
        CheckConstraint(enum_check_sql("state", IssueState), name="state_valid"),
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
    issue_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    body: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=text("''"),
    )
    state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=IssueState.OPEN.value,
        server_default=text("'OPEN'"),
    )
    author: Mapped[str | None] = mapped_column(String(128), nullable=True)
    labels: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    github_issue_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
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
