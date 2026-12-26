"""Pydantic v2 response schemas for runs and ordered run events."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


class RunResponse(BaseModel):
    """Public representation of a RepoMedic run."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    issue_id: uuid.UUID
    repo_snapshot_id: uuid.UUID | None
    commit_sha: str
    state: str
    version: int
    max_steps: int
    steps_used: int
    max_tokens: int | None
    tokens_used: int
    max_cost_usd: Decimal | None
    cost_usd: Decimal
    confidence_payload: dict[str, object] | None
    error_message: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class RunEventResponse(BaseModel):
    """Public representation of an append-only monotonic run event."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    run_id: uuid.UUID
    seq: int
    event_type: str
    payload: dict[str, object]
    created_at: datetime
