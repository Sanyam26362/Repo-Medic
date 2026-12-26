"""Pydantic v2 response schemas for normalized GitHub issues."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class IssueResponse(BaseModel):
    """Public representation of a normalized GitHub issue."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    issue_number: int
    title: str
    body: str
    state: str
    author: str | None
    labels: list[str]
    url: str
    github_issue_id: int | None
    created_at: datetime
    updated_at: datetime
