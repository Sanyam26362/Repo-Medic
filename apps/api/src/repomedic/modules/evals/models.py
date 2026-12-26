"""SQLAlchemy 2.0 ORM models for benchmark and ablation evaluation runs."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from repomedic.core.db import Base, enum_check_sql


class RetrievalMode(StrEnum):
    """Retrieval strategy evaluated during a benchmark or ablation run."""

    VECTOR = "vector"
    LEXICAL = "lexical"
    HYBRID = "hybrid"


class EvalRun(Base):
    """Recorded evaluation run storing retrieval and end-to-end metrics."""

    __tablename__ = "eval_runs"
    __table_args__ = (
        CheckConstraint(
            enum_check_sql("retrieval_mode", RetrievalMode),
            name="retrieval_mode_valid",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    dataset_name: Mapped[str] = mapped_column(String(255), nullable=False)
    retrieval_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    metrics: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
