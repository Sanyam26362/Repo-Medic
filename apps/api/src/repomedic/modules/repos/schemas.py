"""Pydantic v2 request and response schemas for repositories."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from repomedic.modules.repos.models import DEFAULT_PROTECTED_PATHS


class RepositoryCreate(BaseModel):
    """Payload to register a GitHub repository with RepoMedic."""

    owner: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    default_branch: str = Field(default="main", min_length=1, max_length=128)
    test_command: str = Field(default="pytest", min_length=1, max_length=512)
    protected_paths: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PROTECTED_PATHS)
    )
    installation_id: int | None = Field(default=None, ge=1)


class RepositoryResponse(BaseModel):
    """Public representation of a registered repository."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    owner: str
    name: str
    default_branch: str
    test_command: str
    protected_paths: list[str]
    installation_id: int | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class RepoSnapshotResponse(BaseModel):
    """Public representation of a commit-pinned repository snapshot."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    commit_sha: str
    status: str
    index_version: int
    indexed_at: datetime | None
    created_at: datetime
    updated_at: datetime
