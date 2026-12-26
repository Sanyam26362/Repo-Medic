"""Evidence-backed Git Data API branch publisher and idempotent PR creation service."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from opentelemetry.trace import StatusCode
from pydantic import BaseModel, ConfigDict, ValidationError
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.logging import get_logger
from repomedic.core.telemetry import get_tracer, safe_span_attributes
from repomedic.modules.agent.patching import (
    RunWorkspaceState,
    apply_unified_diff,
    compute_diff_sha256,
    is_protected_path,
)
from repomedic.modules.github.client import (
    GitHubClient,
    GitHubPullRequest,
    GitHubTreeEntry,
)
from repomedic.modules.github.errors import GitHubConflictError, PRPreconditionError
from repomedic.modules.github.models import PullRequest, PullRequestStatus
from repomedic.modules.github.pr_body import (
    build_branch_name,
    build_commit_message,
    build_pr_body,
    build_pr_title,
)
from repomedic.modules.indexing.snapshot_store import InvalidCommitShaError, validate_commit_sha
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Patch, Run, RunState
from repomedic.modules.runs.service import (
    append_run_event,
    commit_and_publish_run_events,
    transition_run_state,
)
from repomedic.modules.sandbox.verifier import (
    VerificationReport,
    validate_workspace_for_verification,
)

logger = get_logger(__name__)
tracer = get_tracer("repomedic.github.pr_service")


class PreparedPatchChanges(BaseModel):
    """Validated in-memory file writes and deletions ready for Git Data API publishing."""

    model_config = ConfigDict(frozen=True)

    file_writes: dict[str, str]
    file_deletes: tuple[str, ...]
    files_changed: tuple[str, ...]
    diff_sha256: str


class PublishedBranchResult(BaseModel):
    """Outcome of committing prepared patch changes and creating/updating the PR branch ref."""

    model_config = ConfigDict(frozen=True)

    branch_name: str
    base_commit_sha: str
    head_commit_sha: str
    tree_sha: str
    reused_existing_ref: bool


class PRCreationResult(BaseModel):
    """Outcome of `create_pr_for_verified_run` (including dry-run and idempotent reuse)."""

    model_config = ConfigDict(frozen=True)

    run_id: uuid.UUID
    patch_id: uuid.UUID
    pull_request_id: uuid.UUID | None
    pr_number: int | None
    pr_url: str | None
    branch_name: str
    commit_sha: str
    head_sha: str | None
    dry_run: bool
    reused_existing: bool
    pr_title: str
    pr_body: str


class _VerifiedRunContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: uuid.UUID
    repository_id: uuid.UUID
    owner: str
    repo_name: str
    default_branch: str
    installation_id: int | None
    protected_paths: tuple[str, ...]
    issue_number: int
    issue_title: str
    commit_sha: str
    confidence_payload: dict[str, object] | None
    steps_used: int
    tokens_used: int
    cost_usd: Decimal
    patch_id: uuid.UUID
    unified_diff: str
    diff_sha256: str
    files_changed: tuple[str, ...]
    verification_report: VerificationReport


def prepare_patch_changes(
    *,
    snapshot_root: Path,
    unified_diff: str,
    expected_diff_sha256: str,
    files_changed: Sequence[str],
    protected_paths: Sequence[str],
) -> PreparedPatchChanges:
    """Re-apply and statically re-validate a verified patch purely in memory.

    Never mutates `snapshot_root` and never executes `git` or any subprocess.
    """
    actual_sha = compute_diff_sha256(unified_diff)
    if actual_sha != expected_diff_sha256.strip().lower():
        raise PRPreconditionError(
            f"Patch diff_sha256 mismatch: expected {expected_diff_sha256!r}, got {actual_sha!r}"
        )

    if not snapshot_root.exists() or not snapshot_root.is_dir():
        raise PRPreconditionError(
            f"Snapshot directory does not exist or is not a directory: {snapshot_root}"
        )

    workspace = RunWorkspaceState()
    outcome = apply_unified_diff(
        snapshot_root=snapshot_root,
        workspace_state=workspace,
        unified_diff=unified_diff,
        target_files=files_changed,
        protected_paths=protected_paths,
    )
    if not outcome.applied:
        raise PRPreconditionError(
            f"Patch failed re-application against snapshot: {outcome.validation_errors}"
        )

    static_report = validate_workspace_for_verification(
        snapshot_root=snapshot_root,
        workspace_state=workspace,
        protected_paths=protected_paths,
    )
    if not static_report.valid:
        raise PRPreconditionError(
            f"Patch failed static pre-PR validation: {static_report.errors}"
        )

    changed_set = set(static_report.files_changed)
    file_writes = {
        path: workspace.files[path]
        for path in sorted(workspace.files)
        if path in changed_set and path not in workspace.deleted_files
    }
    file_deletes = tuple(sorted(path for path in workspace.deleted_files if path in changed_set))
    return PreparedPatchChanges(
        file_writes=file_writes,
        file_deletes=file_deletes,
        files_changed=tuple(static_report.files_changed),
        diff_sha256=actual_sha,
    )


async def publish_patch_branch(
    *,
    github_client: GitHubClient,
    installation_id: int,
    owner: str,
    repo: str,
    commit_sha: str,
    default_branch: str,
    branch_name: str,
    commit_message: str,
    changes: PreparedPatchChanges,
) -> PublishedBranchResult:
    """Publish validated patch writes/deletes via the Git Data API to a `repomedic/` branch."""
    normalized_sha = validate_commit_sha(commit_sha)
    if branch_name == default_branch or not branch_name.startswith("repomedic/"):
        raise PRPreconditionError(
            f"Refusing to publish to unsafe branch {branch_name!r}: "
            f"must start with 'repomedic/' and differ from default branch {default_branch!r}"
        )
    if not changes.file_writes and not changes.file_deletes:
        raise PRPreconditionError("PreparedPatchChanges contains no file writes or deletions")

    for path in (*changes.file_writes, *changes.file_deletes):
        if is_protected_path(path):
            raise PRPreconditionError(f"Refusing to publish protected path: {path!r}")

    base_commit = await github_client.get_commit(
        installation_id=installation_id,
        owner=owner,
        repo=repo,
        commit_sha=normalized_sha,
    )

    entries: list[GitHubTreeEntry] = []
    for path in sorted(changes.file_writes):
        blob_sha = await github_client.create_blob(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            content=changes.file_writes[path],
            encoding="utf-8",
        )
        entries.append(GitHubTreeEntry(path=path, mode="100644", type="blob", sha=blob_sha))
    for path in sorted(changes.file_deletes):
        entries.append(GitHubTreeEntry(path=path, mode="100644", type="blob", sha=None))

    new_tree_sha = await github_client.create_tree(
        installation_id=installation_id,
        owner=owner,
        repo=repo,
        base_tree_sha=base_commit.tree_sha,
        entries=entries,
    )
    new_commit = await github_client.create_commit(
        installation_id=installation_id,
        owner=owner,
        repo=repo,
        message=commit_message,
        tree_sha=new_tree_sha,
        parent_shas=[normalized_sha],
    )

    full_ref = f"refs/heads/{branch_name}"
    try:
        created_ref = await github_client.create_ref(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            ref=full_ref,
            sha=new_commit.sha,
        )
        return PublishedBranchResult(
            branch_name=branch_name,
            base_commit_sha=normalized_sha,
            head_commit_sha=created_ref.commit_sha,
            tree_sha=new_tree_sha,
            reused_existing_ref=False,
        )
    except GitHubConflictError:
        existing_ref = await github_client.get_ref(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            ref=full_ref,
        )
        if existing_ref is None:
            raise
        existing_commit = await github_client.get_commit(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            commit_sha=existing_ref.commit_sha,
        )
        if (
            existing_commit.parents == (normalized_sha,)
            and existing_commit.tree_sha == new_tree_sha
        ):
            return PublishedBranchResult(
                branch_name=branch_name,
                base_commit_sha=normalized_sha,
                head_commit_sha=existing_commit.sha,
                tree_sha=new_tree_sha,
                reused_existing_ref=True,
            )
        updated_ref = await github_client.update_ref(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            ref=full_ref,
            sha=new_commit.sha,
            force=True,
        )
        return PublishedBranchResult(
            branch_name=branch_name,
            base_commit_sha=normalized_sha,
            head_commit_sha=updated_ref.commit_sha,
            tree_sha=new_tree_sha,
            reused_existing_ref=False,
        )


def _pr_status_from_github(pr: GitHubPullRequest) -> PullRequestStatus:
    if pr.merged:
        return PullRequestStatus.MERGED
    if pr.state == "closed":
        return PullRequestStatus.CLOSED
    return PullRequestStatus.OPEN


async def _load_precondition_context(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: uuid.UUID,
    github_client: GitHubClient | None,
    dry_run: bool,
) -> tuple[PRCreationResult | None, _VerifiedRunContext | None]:
    """Short TX 1: load entities, short-circuit already-created PRs, or validate preconditions."""
    async with session_factory() as session:
        run = await session.scalar(select(Run).where(Run.id == run_id))
        if run is None:
            raise PRPreconditionError(f"Run {run_id} not found")

        repo = await session.scalar(select(Repository).where(Repository.id == run.repository_id))
        issue = await session.scalar(select(Issue).where(Issue.id == run.issue_id))
        latest_patch = await session.scalar(
            select(Patch)
            .where(Patch.run_id == run_id)
            .order_by(Patch.created_at.desc(), Patch.id.desc())
            .limit(1)
        )
        existing_pr = await session.scalar(
            select(PullRequest)
            .where(PullRequest.run_id == run_id)
            .order_by(PullRequest.created_at.desc())
            .limit(1)
        )

        if RunState(run.state) == RunState.PR_CREATED and existing_pr is not None:
            pr_title = f"PR #{existing_pr.pr_number}"
            pr_body = ""
            if issue is not None:
                pr_title = build_pr_title(issue_number=issue.issue_number, issue_title=issue.title)
                if latest_patch is not None and latest_patch.verification_logs is not None:
                    try:
                        report = VerificationReport.model_validate(latest_patch.verification_logs)
                    except ValidationError:
                        report = None
                    if report is not None:
                        pr_body = build_pr_body(
                            issue_number=issue.issue_number,
                            issue_title=issue.title,
                            run_id=run.id,
                            patch_id=latest_patch.id,
                            commit_sha=existing_pr.commit_sha,
                            files_changed=latest_patch.files_changed,
                            diff_sha256=latest_patch.diff_sha256,
                            unified_diff=latest_patch.unified_diff,
                            verification_report=report,
                            confidence_payload=run.confidence_payload,
                            steps_used=run.steps_used,
                            tokens_used=run.tokens_used,
                            cost_usd=run.cost_usd,
                        )
            return (
                PRCreationResult(
                    run_id=run.id,
                    patch_id=existing_pr.patch_id or (
                        latest_patch.id if latest_patch is not None else run.id
                    ),
                    pull_request_id=existing_pr.id,
                    pr_number=existing_pr.pr_number,
                    pr_url=existing_pr.pr_url,
                    branch_name=existing_pr.branch_name,
                    commit_sha=existing_pr.commit_sha,
                    head_sha=None,
                    dry_run=dry_run,
                    reused_existing=True,
                    pr_title=pr_title,
                    pr_body=pr_body,
                ),
                None,
            )

        if RunState(run.state) != RunState.VERIFYING:
            raise PRPreconditionError(
                f"Run {run_id} must be in VERIFYING state to create a PR (found {run.state})"
            )
        if repo is None:
            raise PRPreconditionError(f"Repository {run.repository_id} for run {run_id} not found")
        if issue is None:
            raise PRPreconditionError(f"Issue {run.issue_id} for run {run_id} not found")
        if latest_patch is None:
            raise PRPreconditionError(f"Run {run_id} has no persisted Patch")
        if latest_patch.static_valid is not True:
            raise PRPreconditionError(f"Latest patch {latest_patch.id} failed static validation")
        if latest_patch.fail_to_pass_passed is not True:
            raise PRPreconditionError(
                f"Latest patch {latest_patch.id} has not passed Fail-to-Pass verification"
            )
        if latest_patch.pass_to_pass_passed is not True:
            raise PRPreconditionError(
                f"Latest patch {latest_patch.id} has not passed Pass-to-Pass verification"
            )
        if latest_patch.verification_logs is None:
            raise PRPreconditionError(
                f"Latest patch {latest_patch.id} is missing verification_logs"
            )
        try:
            report = VerificationReport.model_validate(latest_patch.verification_logs)
        except ValidationError as exc:
            raise PRPreconditionError(
                f"Latest patch {latest_patch.id} has invalid VerificationReport: {exc}"
            ) from None
        if not report.overall_passed:
            raise PRPreconditionError(
                f"VerificationReport for patch {latest_patch.id} did not pass overall"
            )

        try:
            run_commit_sha = validate_commit_sha(run.commit_sha)
            patch_commit_sha = validate_commit_sha(latest_patch.commit_sha)
            report_commit_sha = validate_commit_sha(report.commit_sha)
        except InvalidCommitShaError as exc:
            raise PRPreconditionError(str(exc)) from None

        if patch_commit_sha != run_commit_sha or report_commit_sha != run_commit_sha:
            raise PRPreconditionError(
                f"Commit SHA mismatch for run {run_id}: run={run_commit_sha}, "
                f"patch={patch_commit_sha}, report={report_commit_sha}"
            )

        if not dry_run:
            if github_client is None:
                raise PRPreconditionError("github_client is required when dry_run=False")
            if repo.installation_id is None or repo.installation_id < 1:
                raise PRPreconditionError(
                    f"Repository {repo.full_name} is missing a valid GitHub installation_id"
                )

        context = _VerifiedRunContext(
            run_id=run.id,
            repository_id=repo.id,
            owner=repo.owner,
            repo_name=repo.name,
            default_branch=repo.default_branch,
            installation_id=repo.installation_id,
            protected_paths=tuple(repo.protected_paths),
            issue_number=issue.issue_number,
            issue_title=issue.title,
            commit_sha=run_commit_sha,
            confidence_payload=run.confidence_payload,
            steps_used=run.steps_used,
            tokens_used=run.tokens_used,
            cost_usd=run.cost_usd,
            patch_id=latest_patch.id,
            unified_diff=latest_patch.unified_diff,
            diff_sha256=latest_patch.diff_sha256,
            files_changed=tuple(latest_patch.files_changed),
            verification_report=report,
        )
        return None, context


async def _persist_pr_and_transition(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    ctx: _VerifiedRunContext,
    branch_name: str,
    published: PublishedBranchResult,
    pr: GitHubPullRequest,
    adopted_existing_pr: bool,
    redis_client: Redis | None = None,
) -> tuple[PullRequest, bool]:
    """Short TX 2: lock run, idempotently upsert PullRequest, transition VERIFYING -> PR_CREATED."""
    async with session_factory() as session:
        locked_run = await session.scalar(
            select(Run)
            .where(Run.id == ctx.run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_run is None:
            raise PRPreconditionError(f"Run {ctx.run_id} disappeared before PR persistence")

        state_now = RunState(locked_run.state)
        if state_now == RunState.PR_CREATED:
            existing_by_run = await session.scalar(
                select(PullRequest)
                .where(PullRequest.run_id == ctx.run_id)
                .order_by(PullRequest.created_at.desc())
                .limit(1)
            )
            if existing_by_run is not None:
                return existing_by_run, True
            raise PRPreconditionError(
                f"Run {ctx.run_id} is already PR_CREATED but has no PullRequest row"
            )
        if state_now != RunState.VERIFYING:
            raise PRPreconditionError(
                f"Run {ctx.run_id} transitioned to {state_now.value} before PR persistence"
            )

        existing_by_run = await session.scalar(
            select(PullRequest)
            .where(PullRequest.run_id == ctx.run_id)
            .order_by(PullRequest.created_at.desc())
            .limit(1)
        )
        reused_db = existing_by_run is not None
        if existing_by_run is not None:
            pr_row = existing_by_run
        else:
            pr_status = _pr_status_from_github(pr).value
            insert_stmt = (
                pg_insert(PullRequest)
                .values(
                    run_id=ctx.run_id,
                    repository_id=ctx.repository_id,
                    patch_id=ctx.patch_id,
                    commit_sha=ctx.commit_sha,
                    branch_name=branch_name,
                    pr_number=pr.number,
                    pr_url=pr.html_url,
                    status=pr_status,
                )
                .on_conflict_do_nothing(index_elements=["repository_id", "pr_number"])
                .returning(PullRequest.id)
            )
            inserted_id = await session.scalar(insert_stmt)
            if inserted_id is None:
                reused_db = True
                found = await session.scalar(
                    select(PullRequest).where(
                        PullRequest.repository_id == ctx.repository_id,
                        PullRequest.pr_number == pr.number,
                    )
                )
                if found is None:
                    raise RuntimeError("Failed to persist or retrieve PullRequest row")
                pr_row = found
            else:
                loaded = await session.scalar(
                    select(PullRequest).where(PullRequest.id == inserted_id)
                )
                if loaded is None:
                    raise RuntimeError("Inserted PullRequest row not found in transaction")
                pr_row = loaded

        event_payload: dict[str, object] = {
            "pull_request_id": str(pr_row.id),
            "pr_number": pr_row.pr_number,
            "pr_url": pr_row.pr_url,
            "branch_name": branch_name,
            "commit_sha": ctx.commit_sha,
            "head_sha": published.head_commit_sha,
        }
        await transition_run_state(
            session,
            run_id=ctx.run_id,
            to_state=RunState.PR_CREATED,
            reason="pr_created",
            metadata=event_payload,
        )
        await append_run_event(
            session,
            run_id=ctx.run_id,
            event_type="github.pr_created",
            payload=event_payload,
            lock_run=False,
        )

        await commit_and_publish_run_events(session, redis_client)
        return pr_row, adopted_existing_pr or reused_db


async def create_pr_for_verified_run(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    github_client: GitHubClient | None,
    run_id: uuid.UUID,
    snapshot_root: Path,
    dry_run: bool = False,
    draft: bool = False,
    redis_client: Redis | None = None,
) -> PRCreationResult:
    """Publish a verified run's patch to GitHub, open an evidence-backed PR, and persist state.

    Never holds a database transaction open across filesystem I/O or GitHub API calls.
    """
    with tracer.start_as_current_span(
        "github.create_pr",
        attributes=safe_span_attributes({"run_id": str(run_id), "dry_run": dry_run}),
    ) as span:
        try:
            result = await _create_pr_for_verified_run_impl(
                session_factory=session_factory,
                github_client=github_client,
                run_id=run_id,
                snapshot_root=snapshot_root,
                dry_run=dry_run,
                draft=draft,
                redis_client=redis_client,
            )
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(StatusCode.ERROR, type(exc).__name__)
            raise
        span.set_attribute("commit_sha", result.commit_sha)
        span.set_attribute("branch_name", result.branch_name)
        span.set_attribute("reused_existing", result.reused_existing)
        if result.pr_number is not None:
            span.set_attribute("pr_number", result.pr_number)
        return result


async def _create_pr_for_verified_run_impl(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    github_client: GitHubClient | None,
    run_id: uuid.UUID,
    snapshot_root: Path,
    dry_run: bool = False,
    draft: bool = False,
    redis_client: Redis | None = None,
) -> PRCreationResult:
    existing_result, ctx = await _load_precondition_context(
        session_factory,
        run_id=run_id,
        github_client=github_client,
        dry_run=dry_run,
    )
    if existing_result is not None:
        return existing_result
    assert ctx is not None

    # All patch validation, formatting, and GitHub API I/O run outside any DB transaction.
    prepared = prepare_patch_changes(
        snapshot_root=snapshot_root,
        unified_diff=ctx.unified_diff,
        expected_diff_sha256=ctx.diff_sha256,
        files_changed=ctx.files_changed,
        protected_paths=ctx.protected_paths,
    )
    branch_name = build_branch_name(ctx.issue_number, ctx.run_id)
    pr_title = build_pr_title(issue_number=ctx.issue_number, issue_title=ctx.issue_title)
    commit_message = build_commit_message(
        issue_number=ctx.issue_number,
        issue_title=ctx.issue_title,
        run_id=ctx.run_id,
        commit_sha=ctx.commit_sha,
    )
    pr_body = build_pr_body(
        issue_number=ctx.issue_number,
        issue_title=ctx.issue_title,
        run_id=ctx.run_id,
        patch_id=ctx.patch_id,
        commit_sha=ctx.commit_sha,
        files_changed=prepared.files_changed,
        diff_sha256=prepared.diff_sha256,
        unified_diff=ctx.unified_diff,
        verification_report=ctx.verification_report,
        confidence_payload=ctx.confidence_payload,
        steps_used=ctx.steps_used,
        tokens_used=ctx.tokens_used,
        cost_usd=ctx.cost_usd,
    )

    if dry_run:
        return PRCreationResult(
            run_id=ctx.run_id,
            patch_id=ctx.patch_id,
            pull_request_id=None,
            pr_number=None,
            pr_url=None,
            branch_name=branch_name,
            commit_sha=ctx.commit_sha,
            head_sha=None,
            dry_run=True,
            reused_existing=False,
            pr_title=pr_title,
            pr_body=pr_body,
        )

    assert github_client is not None
    assert ctx.installation_id is not None

    published = await publish_patch_branch(
        github_client=github_client,
        installation_id=ctx.installation_id,
        owner=ctx.owner,
        repo=ctx.repo_name,
        commit_sha=ctx.commit_sha,
        default_branch=ctx.default_branch,
        branch_name=branch_name,
        commit_message=commit_message,
        changes=prepared,
    )

    adopted_existing_pr = False
    try:
        pr = await github_client.create_pull_request(
            installation_id=ctx.installation_id,
            owner=ctx.owner,
            repo=ctx.repo_name,
            title=pr_title,
            body=pr_body,
            head=branch_name,
            base=ctx.default_branch,
            draft=draft,
        )
    except GitHubConflictError:
        open_prs = await github_client.list_open_pull_requests_for_head(
            installation_id=ctx.installation_id,
            owner=ctx.owner,
            repo=ctx.repo_name,
            head=branch_name,
            base=ctx.default_branch,
        )
        if not open_prs:
            raise
        pr = open_prs[0]
        adopted_existing_pr = True

    pr_row, reused_existing = await _persist_pr_and_transition(
        session_factory,
        ctx=ctx,
        branch_name=branch_name,
        published=published,
        pr=pr,
        adopted_existing_pr=adopted_existing_pr,
        redis_client=redis_client,
    )
    logger.info(
        "github.pr_pipeline.completed",
        run_id=str(ctx.run_id),
        commit_sha=ctx.commit_sha,
        branch_name=branch_name,
        pr_number=pr_row.pr_number,
        reused_existing=reused_existing,
    )
    return PRCreationResult(
        run_id=ctx.run_id,
        patch_id=ctx.patch_id,
        pull_request_id=pr_row.id,
        pr_number=pr_row.pr_number,
        pr_url=pr_row.pr_url,
        branch_name=pr_row.branch_name,
        commit_sha=pr_row.commit_sha,
        head_sha=published.head_commit_sha,
        dry_run=False,
        reused_existing=reused_existing,
        pr_title=pr_title,
        pr_body=pr_body,
    )
