"""Pydantic v2 response schemas for GitHub webhook ingestion."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel


class WebhookIngestionResponse(BaseModel):
    """Result payload returned by POST /webhooks/github."""

    status: Literal["accepted", "duplicate", "ignored"]
    delivery_id: str
    run_id: uuid.UUID | None = None
    outbox_event_id: int | None = None
    reason: str | None = None
