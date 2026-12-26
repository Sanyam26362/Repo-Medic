"""FastAPI routes for inspecting runs and ordered run events."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.sse import EventSourceResponse, ServerSentEvent
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.alerts import AlertDispatcher, emit_alert
from repomedic.core.config import Settings
from repomedic.core.db import get_db_session
from repomedic.core.rate_limit import SSEConnectionLimiter
from repomedic.modules.github.models import PullRequest
from repomedic.modules.github.schemas import PullRequestResponse
from repomedic.modules.issues.models import Issue
from repomedic.modules.issues.schemas import IssueResponse
from repomedic.modules.runs.models import Patch, Run, RunEvent, RunState, RunStep
from repomedic.modules.runs.pubsub import parse_last_event_id, stream_run_events
from repomedic.modules.runs.schemas import (
    PatchResponse,
    RunEventResponse,
    RunResponse,
    RunStepResponse,
)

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


@dataclass(frozen=True, slots=True)
class _ValidatedStreamRequest:
    run_id: uuid.UUID
    last_event_id: int
    close_on_terminal: bool
    session_factory: async_sessionmaker[AsyncSession]
    redis_client: Redis
    sse_limiter: SSEConnectionLimiter | None


async def _validate_run_events_stream(
    run_id: uuid.UUID,
    request: Request,
    last_event_id_header: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    close_on_terminal: Annotated[bool, Query()] = False,
) -> _ValidatedStreamRequest:
    try:
        resolved_last_event_id = parse_last_event_id(last_event_id_header, after_seq=after_seq)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        exists = await session.scalar(select(Run.id).where(Run.id == run_id))
    if exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )

    redis_client: Redis = request.app.state.redis_client
    sse_limiter: SSEConnectionLimiter | None = getattr(request.app.state, "sse_limiter", None)
    if sse_limiter is not None:
        acquired = await sse_limiter.acquire(run_id)
        if not acquired:
            settings: Settings = request.app.state.settings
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
                summary="SSE concurrent connection limit exceeded",
                run_id=str(run_id),
                details={
                    "endpoint": f"/api/runs/{run_id}/events/stream",
                    "active_total": sse_limiter.active_total,
                    "active_for_run": sse_limiter.active_for_run(run_id),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many concurrent SSE connections",
                headers={"Retry-After": "5"},
            )

    return _ValidatedStreamRequest(
        run_id=run_id,
        last_event_id=resolved_last_event_id,
        close_on_terminal=close_on_terminal,
        session_factory=session_factory,
        redis_client=redis_client,
        sse_limiter=sse_limiter,
    )


@router.get(
    "/{run_id}/events/stream",
    response_class=EventSourceResponse,
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Invalid Last-Event-ID header"},
        status.HTTP_404_NOT_FOUND: {"description": "Run not found"},
        status.HTTP_429_TOO_MANY_REQUESTS: {"description": "Too many concurrent SSE connections"},
    },
)
async def stream_run_events_endpoint(
    request: Request,
    validated: Annotated[_ValidatedStreamRequest, Depends(_validate_run_events_stream)],
) -> AsyncIterator[ServerSentEvent]:
    """Stream ordered live run events via native FastAPI Server-Sent Events."""
    try:
        async for event in stream_run_events(
            run_id=validated.run_id,
            session_factory=validated.session_factory,
            redis_client=validated.redis_client,
            last_event_id=validated.last_event_id,
            is_disconnected=request.is_disconnected,
            close_on_terminal=validated.close_on_terminal,
        ):
            yield event
    finally:
        if validated.sse_limiter is not None:
            await validated.sse_limiter.release(validated.run_id)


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


@router.get(
    "/{run_id}/issue",
    response_model=IssueResponse,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Run or linked issue not found"}},
)
async def get_run_issue(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> IssueResponse:
    """Return the normalized GitHub issue linked to a run."""
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )
    issue = await session.get(Issue, run.issue_id)
    if issue is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Issue for run {run_id} not found",
        )
    return IssueResponse.model_validate(issue)


@router.get(
    "/{run_id}/steps",
    response_model=list[RunStepResponse],
    responses={status.HTTP_404_NOT_FOUND: {"description": "Run not found"}},
)
async def list_run_steps(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[RunStepResponse]:
    """Return ordered run steps (`step_number ASC`) for a run."""
    exists = await session.scalar(select(Run.id).where(Run.id == run_id))
    if exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )

    stmt = (
        select(RunStep)
        .where(RunStep.run_id == run_id)
        .order_by(RunStep.step_number.asc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.scalars(stmt)).all()
    return [RunStepResponse.model_validate(row) for row in rows]


@router.get(
    "/{run_id}/patches",
    response_model=list[PatchResponse],
    responses={status.HTTP_404_NOT_FOUND: {"description": "Run not found"}},
)
async def list_run_patches(
    run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[PatchResponse]:
    """Return patches and verification logs for a run, ordered newest first."""
    exists = await session.scalar(select(Run.id).where(Run.id == run_id))
    if exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )

    stmt = (
        select(Patch)
        .where(Patch.run_id == run_id)
        .order_by(Patch.created_at.desc(), Patch.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.scalars(stmt)).all()
    return [PatchResponse.model_validate(row) for row in rows]
