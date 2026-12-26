"""FastAPI routes for repository registration and inspection."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from repomedic.core.alerts import AlertDispatcher, emit_alert
from repomedic.core.config import Settings
from repomedic.core.db import get_db_session
from repomedic.core.rate_limit import FixedWindowRateLimiter
from repomedic.modules.repos.models import Repository, RepoSnapshot, SnapshotStatus
from repomedic.modules.repos.schemas import (
    RepositoryCreate,
    RepositoryResponse,
    RepoSnapshotResponse,
)

router = APIRouter(prefix="/api/repos", tags=["repos"])


async def _enforce_repo_write_rate_limit(request: Request) -> None:
    settings: Settings = request.app.state.settings
    limiter: FixedWindowRateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    if not settings.app.rate_limit_enabled or limiter is None:
        return
    client_ip = (
        request.client.host if request.client is not None and request.client.host else "unknown"
    )
    decision = await limiter.check(
        f"api_write:{client_ip}",
        limit=settings.app.rate_limit_api_write_requests,
        window_seconds=settings.app.rate_limit_window_seconds,
    )
    if not decision.allowed:
        alert_dispatcher: AlertDispatcher | None = getattr(
            request.app.state,
            "alert_dispatcher",
            None,
        )
        await emit_alert(
            alert_dispatcher,
            alert_type="rate_limit.exceeded",
            severity="warning",
            service=settings.app.service_name,
            summary="Repository registration rate limit exceeded",
            details={
                "endpoint": "/api/repos",
                "client_ip": client_ip,
                "limit": decision.limit,
                "retry_after_seconds": decision.retry_after_seconds,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded",
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )


@router.post(
    "",
    response_model=RepositoryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_enforce_repo_write_rate_limit)],
    responses={
        status.HTTP_409_CONFLICT: {"description": "Repository already registered"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"description": "API write rate limit exceeded"},
    },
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


@router.get(
    "/{repo_id}/snapshots",
    response_model=list[RepoSnapshotResponse],
    responses={status.HTTP_404_NOT_FOUND: {"description": "Repository not found"}},
)
async def list_repo_snapshots(
    repo_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    snapshot_status: Annotated[SnapshotStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[RepoSnapshotResponse]:
    """List commit-pinned snapshots for a repository, ordered newest first."""
    exists = await session.scalar(select(Repository.id).where(Repository.id == repo_id))
    if exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository {repo_id} not found",
        )

    stmt = select(RepoSnapshot).where(RepoSnapshot.repository_id == repo_id)
    if snapshot_status is not None:
        stmt = stmt.where(RepoSnapshot.status == snapshot_status.value)
    stmt = (
        stmt.order_by(RepoSnapshot.created_at.desc(), RepoSnapshot.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.scalars(stmt)).all()
    return [RepoSnapshotResponse.model_validate(row) for row in rows]
