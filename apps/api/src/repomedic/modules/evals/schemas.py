"""Pydantic v2 response schemas for benchmark and ablation evaluation runs."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class EvalRunResponse(BaseModel):
    """Public representation of a recorded benchmark or ablation evaluation run."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    dataset_name: str
    retrieval_mode: str
    commit_sha: str | None
    metrics: dict[str, object]
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
