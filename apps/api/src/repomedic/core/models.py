"""Central SQLAlchemy model registry for Alembic and schema introspection."""

from __future__ import annotations

from repomedic.core.db import Base
from repomedic.modules.evals.models import EvalRun
from repomedic.modules.github.models import PullRequest, WebhookDelivery
from repomedic.modules.indexing.models import CodeChunk, CodeSymbol
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository, RepoSnapshot
from repomedic.modules.runs.models import OutboxEvent, Patch, Run, RunEvent, RunStep

ALL_MODELS: tuple[type[Base], ...] = (
    Repository,
    RepoSnapshot,
    CodeChunk,
    CodeSymbol,
    WebhookDelivery,
    Issue,
    Run,
    RunStep,
    RunEvent,
    OutboxEvent,
    Patch,
    PullRequest,
    EvalRun,
)

__all__ = [
    "ALL_MODELS",
    "Base",
    "CodeChunk",
    "CodeSymbol",
    "EvalRun",
    "Issue",
    "OutboxEvent",
    "Patch",
    "PullRequest",
    "RepoSnapshot",
    "Repository",
    "Run",
    "RunEvent",
    "RunStep",
    "WebhookDelivery",
]
