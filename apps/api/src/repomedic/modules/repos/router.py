"""FastAPI routes for repository registration and inspection."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from repomedic.core.db import get_db_session
from repomedic.modules.repos.models import Repository
from repomedic.modules.repos.schemas import RepositoryCreate, RepositoryResponse

router = APIRouter(prefix="/api/repos", tags=["repos"])


@router.post(
    "",
    response_model=RepositoryResponse,
    status_code=status.HTTP_201_CREATED,
    responses={status.HTTP_409_CONFLICT: {"description": "Repository already registered"}},
)
async def create_repository(
    payload: RepositoryCreate,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> RepositoryResponse:
    """Register a GitHub repository."""
    repo = Repository(
        owner=payload.owner.strip(),
        name=payload.name.strip(),
        default_branch=payload.default_branch.strip(),
        test_command=payload.test_command.strip(),
        protected_paths=list(payload.protected_paths),
        installation_id=payload.installation_id,
    )
    session.add(repo)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Repository {repo.owner}/{repo.name} is already registered",
        ) from exc

    await session.refresh(repo)
    return RepositoryResponse.model_validate(repo)


@router.get("", response_model=list[RepositoryResponse])
async def list_repositories(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[RepositoryResponse]:
    """List registered repositories ordered newest first."""
    stmt = (
        select(Repository)
        .order_by(Repository.created_at.desc(), Repository.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.scalars(stmt)).all()
    return [RepositoryResponse.model_validate(row) for row in rows]


@router.get(
    "/{repo_id}",
    response_model=RepositoryResponse,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Repository not found"}},
)
async def get_repository(
    repo_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> RepositoryResponse:
    """Fetch a single registered repository by UUID."""
    repo = await session.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository {repo_id} not found",
        )
    return RepositoryResponse.model_validate(repo)
