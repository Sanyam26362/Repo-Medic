"""FastAPI read-only routes for inspecting benchmark and ablation evaluation runs."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from repomedic.core.db import get_db_session
from repomedic.modules.evals.models import EvalRun, RetrievalMode
from repomedic.modules.evals.schemas import EvalRunResponse

router = APIRouter(prefix="/api/evals", tags=["evals"])


@router.get("", response_model=list[EvalRunResponse])
async def list_eval_runs(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    dataset_name: Annotated[str | None, Query()] = None,
    retrieval_mode: Annotated[RetrievalMode | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[EvalRunResponse]:
    """List evaluation runs with optional dataset and retrieval-mode filters."""
    stmt = select(EvalRun)
    if dataset_name is not None:
        stmt = stmt.where(EvalRun.dataset_name == dataset_name)
    if retrieval_mode is not None:
        stmt = stmt.where(EvalRun.retrieval_mode == retrieval_mode.value)
    stmt = stmt.order_by(EvalRun.created_at.desc(), EvalRun.id.desc()).limit(limit).offset(offset)
    rows = (await session.scalars(stmt)).all()
    return [EvalRunResponse.model_validate(row) for row in rows]


@router.get(
    "/{eval_run_id}",
    response_model=EvalRunResponse,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Evaluation run not found"}},
)
async def get_eval_run(
    eval_run_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> EvalRunResponse:
    """Fetch a single evaluation run by UUID."""
    eval_run = await session.get(EvalRun, eval_run_id)
    if eval_run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Evaluation run {eval_run_id} not found",
        )
    return EvalRunResponse.model_validate(eval_run)
