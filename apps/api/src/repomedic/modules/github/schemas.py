"""Pydantic v2 response schemas for GitHub webhooks and pull request inspection."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class WebhookIngestionResponse(BaseModel):
    """Result payload returned by POST /webhooks/github."""

    status: Literal["accepted", "duplicate", "ignored"]
    delivery_id: str
    run_id: uuid.UUID | None = None
    outbox_event_id: int | None = None
    reason: str | None = None


class PullRequestResponse(BaseModel):
    """Read-only API representation of a tracked RepoMedic pull request."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    run_id: uuid.UUID
    repository_id: uuid.UUID
    patch_id: uuid.UUID | None = None
    commit_sha: str
    branch_name: str
    pr_number: int
    pr_url: str
    status: str
    created_at: datetime
    updated_at: datetime
