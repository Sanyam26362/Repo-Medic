"""FastAPI routes for inspecting runs and ordered run events."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from repomedic.core.db import get_db_session
from repomedic.modules.github.models import PullRequest
from repomedic.modules.github.schemas import PullRequestResponse
from repomedic.modules.runs.models import Run, RunEvent, RunState
from repomedic.modules.runs.schemas import RunEventResponse, RunResponse

router = APIRouter(prefix="/api/runs", tags=["runs"])


@router.get("", response_model=list[RunResponse])
async def list_runs(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    repository_id: Annotated[uuid.UUID | None, Query()] = None,
    state: Annotated[RunState | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[RunResponse]:
    """List runs with optional repository and state filters, ordered newest first."""
    stmt = select(Run)
    if repository_id is not None:
        stmt = stmt.where(Run.repository_id == repository_id)
    if state is not None:
        stmt = stmt.where(Run.state == state.value)
    stmt = stmt.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit).offset(offset)
    rows = (await session.scalars(stmt)).all()
    return [RunResponse.model_validate(row) for row in rows]


@router.get(
    "/{run_id}",
    response_model=RunResponse,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Run not found"}},
)
async def get_run(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> RunResponse:
    """Fetch a single run by UUID."""
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )
    return RunResponse.model_validate(run)


@router.get(
    "/{run_id}/events",
    response_model=list[RunEventResponse],
    responses={status.HTTP_404_NOT_FOUND: {"description": "Run not found"}},
)
async def list_run_events(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[RunEventResponse]:
    """Return ordered JSON run events (`seq > after_seq`, `ORDER BY seq ASC`)."""
    exists = await session.scalar(select(Run.id).where(Run.id == run_id))
    if exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )

    stmt = (
        select(RunEvent)
        .where(RunEvent.run_id == run_id, RunEvent.seq > after_seq)
        .order_by(RunEvent.seq.asc())
        .limit(limit)
    )
    rows = (await session.scalars(stmt)).all()
    return [RunEventResponse.model_validate(row) for row in rows]


@router.get(
    "/{run_id}/pull-request",
    response_model=PullRequestResponse,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Run or pull request not found"}},
)
async def get_run_pull_request(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PullRequestResponse:
    """Return the tracked pull request opened for a run, or 404 if none exists."""
    exists = await session.scalar(select(Run.id).where(Run.id == run_id))
    if exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )
    pr_row = await session.scalar(
        select(PullRequest)
        .where(PullRequest.run_id == run_id)
        .order_by(PullRequest.created_at.desc())
        .limit(1)
    )
    if pr_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pull request for run {run_id} not found",
        )
    return PullRequestResponse.model_validate(pr_row)
