"""GitHub webhook HMAC verification, base-SHA lookup, PR/check tracking, and ingestion."""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.logging import get_logger
from repomedic.core.streams import TOPIC_INDEXING
from repomedic.modules.github.models import (
    PullRequest,
    PullRequestStatus,
    WebhookDelivery,
    WebhookDeliveryStatus,
)
from repomedic.modules.github.schemas import WebhookIngestionResponse
from repomedic.modules.issues.models import Issue, IssueState
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Run, RunState
from repomedic.modules.runs.outbox import enqueue_outbox_event
from repomedic.modules.runs.service import append_run_event, commit_and_publish_run_events

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from repomedic.modules.github.client import GitHubClient

logger = get_logger(__name__)

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_FAILING_CHECK_CONCLUSIONS: frozenset[str] = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
)
_PASSING_CHECK_CONCLUSIONS: frozenset[str] = frozenset({"success", "neutral", "skipped"})


def verify_github_signature(
    secret: str,
    raw_body: bytes,
    signature_header: str | None,
) -> bool:
    """Verify GitHub's `X-Hub-Signature-256` header using constant-time HMAC-SHA256."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}"
    return hmac.compare_digest(expected, signature_header)


def _normalize_commit_sha(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if _COMMIT_SHA_RE.match(candidate):
        return candidate.lower()
    return None


def _extract_positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _parse_installation_id(payload: Mapping[str, object]) -> int | None:
    installation = payload.get("installation")
    if isinstance(installation, Mapping):
        return _extract_positive_int(installation.get("id"))
    return None


def _parse_owner_name(repo_payload: Mapping[str, object]) -> tuple[str, str] | None:
    full_name = repo_payload.get("full_name")
    if isinstance(full_name, str) and "/" in full_name:
        parts = full_name.split("/", 1)
        owner = parts[0].strip()
        name = parts[1].strip()
        if owner and name:
            return owner, name

    owner_obj = repo_payload.get("owner")
    name_obj = repo_payload.get("name")
    if isinstance(owner_obj, Mapping) and isinstance(name_obj, str):
        login = owner_obj.get("login")
        if isinstance(login, str) and login.strip() and name_obj.strip():
            return login.strip(), name_obj.strip()
    return None


def _parse_labels(raw_labels: object) -> list[str]:
    if not isinstance(raw_labels, list):
        return []
    labels: list[str] = []
    for item in raw_labels:
        if isinstance(item, str):
            labels.append(item)
        elif isinstance(item, Mapping):
            name = item.get("name")
            if isinstance(name, str):
                labels.append(name)
    return labels


async def _mark_delivery_status(
    session: AsyncSession,
    *,
    delivery_id: str,
    delivery_status: WebhookDeliveryStatus,
) -> None:
    await session.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.delivery_id == delivery_id)
        .values(status=delivery_status.value, processed_at=datetime.now(UTC))
    )


async def _ignore_delivery(
    session: AsyncSession,
    *,
    delivery_id: str,
    event_type: str,
    reason: str,
) -> WebhookIngestionResponse:
    await _mark_delivery_status(
        session,
        delivery_id=delivery_id,
        delivery_status=WebhookDeliveryStatus.IGNORED,
    )
    await session.commit()
    logger.info(
        "webhook.ignored",
        delivery_id=delivery_id,
        event_type=event_type,
        status="ignored",
        reason=reason,
    )
    return WebhookIngestionResponse(
        status="ignored",
        delivery_id=delivery_id,
        reason=reason,
    )


async def _handle_pull_request_event(
    session: AsyncSession,
    *,
    delivery_id: str,
    event_type: str,
    payload: Mapping[str, object],
    redis_client: Redis | None = None,
) -> WebhookIngestionResponse:
    action = payload.get("action")
    if action not in ("closed", "reopened", "synchronize"):
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="unsupported_event",
        )

    repo_payload = payload.get("repository")
    pr_payload = payload.get("pull_request")
    if not isinstance(repo_payload, Mapping) or not isinstance(pr_payload, Mapping):
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="invalid_pull_request_payload",
        )

    owner_name = _parse_owner_name(repo_payload)
    pr_number = _extract_positive_int(pr_payload.get("number")) or _extract_positive_int(
        payload.get("number")
    )
    if owner_name is None or pr_number is None:
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="invalid_pull_request_payload",
        )

    owner, name = owner_name
    repo = await session.scalar(
        select(Repository).where(
            Repository.owner == owner,
            Repository.name == name,
            Repository.is_active.is_(True),
        )
    )
    if repo is None:
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="repository_not_registered",
        )

    pr_row = await session.scalar(
        select(PullRequest)
        .where(
            PullRequest.repository_id == repo.id,
            PullRequest.pr_number == pr_number,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if pr_row is None:
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="pull_request_not_tracked",
        )

    head_sha: str | None = None
    head_obj = pr_payload.get("head")
    if isinstance(head_obj, Mapping):
        head_sha = _normalize_commit_sha(head_obj.get("sha"))
    if head_sha is None:
        head_sha = _normalize_commit_sha(payload.get("after"))

    if action == "closed":
        if pr_payload.get("merged") is True:
            pr_row.status = PullRequestStatus.MERGED.value
            run_event_type = "github.pr_merged"
            reason = "pr_merged"
        else:
            pr_row.status = PullRequestStatus.CLOSED.value
            run_event_type = "github.pr_closed"
            reason = "pr_closed"
        pr_row.updated_at = datetime.now(UTC)
    elif action == "reopened":
        pr_row.status = PullRequestStatus.OPEN.value
        pr_row.updated_at = datetime.now(UTC)
        run_event_type = "github.pr_reopened"
        reason = "pr_reopened"
    else:
        run_event_type = "github.pr_synchronized"
        reason = "pr_synchronized"

    event_payload: dict[str, object] = {
        "delivery_id": delivery_id,
        "pull_request_id": str(pr_row.id),
        "pr_number": pr_row.pr_number,
        "pr_url": pr_row.pr_url,
        "branch_name": pr_row.branch_name,
        "action": str(action),
        "status": pr_row.status,
    }
    if head_sha is not None:
        event_payload["head_sha"] = head_sha

    await append_run_event(
        session,
        run_id=pr_row.run_id,
        event_type=run_event_type,
        payload=event_payload,
        lock_run=True,
    )
    await _mark_delivery_status(
        session,
        delivery_id=delivery_id,
        delivery_status=WebhookDeliveryStatus.PROCESSED,
    )
    await commit_and_publish_run_events(session, redis_client)

    logger.info(
        "webhook.pull_request_tracked",
        delivery_id=delivery_id,
        event_type=event_type,
        run_id=str(pr_row.run_id),
        pr_number=pr_row.pr_number,
        action=str(action),
        status=pr_row.status,
    )
    return WebhookIngestionResponse(
        status="accepted",
        delivery_id=delivery_id,
        run_id=pr_row.run_id,
        reason=reason,
    )


async def _find_tracked_pr_for_check(
    session: AsyncSession,
    *,
    repository_id: object,
    check_obj: Mapping[str, object],
) -> PullRequest | None:
    raw_prs = check_obj.get("pull_requests")
    if isinstance(raw_prs, list):
        pr_numbers: list[int] = []
        for item in raw_prs:
            if isinstance(item, Mapping):
                num = _extract_positive_int(item.get("number"))
                if num is not None:
                    pr_numbers.append(num)
        if pr_numbers:
            matched = await session.scalar(
                select(PullRequest)
                .where(
                    PullRequest.repository_id == repository_id,
                    PullRequest.pr_number.in_(pr_numbers),
                )
                .order_by(PullRequest.created_at.desc())
                .with_for_update()
                .execution_options(populate_existing=True)
                .limit(1)
            )
            if matched is not None:
                return matched

    raw_branch = check_obj.get("head_branch")
    if not isinstance(raw_branch, str) or not raw_branch.strip():
        nested_suite = check_obj.get("check_suite")
        if isinstance(nested_suite, Mapping):
            raw_branch = nested_suite.get("head_branch")
    if isinstance(raw_branch, str) and raw_branch.strip():
        return await session.scalar(
            select(PullRequest)
            .where(
                PullRequest.repository_id == repository_id,
                PullRequest.branch_name == raw_branch.strip(),
            )
            .order_by(PullRequest.created_at.desc())
            .with_for_update()
            .execution_options(populate_existing=True)
            .limit(1)
        )
    return None


async def _handle_check_event(
    session: AsyncSession,
    *,
    delivery_id: str,
    event_type: str,
    payload: Mapping[str, object],
    redis_client: Redis | None = None,
) -> WebhookIngestionResponse:
    if payload.get("action") != "completed":
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="unsupported_event",
        )

    repo_payload = payload.get("repository")
    check_obj = payload.get(event_type)
    if not isinstance(repo_payload, Mapping) or not isinstance(check_obj, Mapping):
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="invalid_check_payload",
        )

    owner_name = _parse_owner_name(repo_payload)
    if owner_name is None:
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="missing_repository_identity",
        )

    owner, name = owner_name
    repo = await session.scalar(
        select(Repository).where(
            Repository.owner == owner,
            Repository.name == name,
            Repository.is_active.is_(True),
        )
    )
    if repo is None:
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="repository_not_registered",
        )

    pr_row = await _find_tracked_pr_for_check(
        session,
        repository_id=repo.id,
        check_obj=check_obj,
    )
    if pr_row is None:
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="pull_request_not_tracked",
        )

    raw_conclusion = check_obj.get("conclusion")
    conclusion = raw_conclusion.strip().lower() if isinstance(raw_conclusion, str) else ""
    if conclusion in _FAILING_CHECK_CONCLUSIONS:
        run_event_type = "github.pr_checks_failed"
        reason = "pr_checks_failed"
    elif conclusion in _PASSING_CHECK_CONCLUSIONS:
        run_event_type = "github.pr_checks_passed"
        reason = "pr_checks_passed"
    else:
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="unsupported_check_conclusion",
        )

    event_payload: dict[str, object] = {
        "delivery_id": delivery_id,
        "source_event": event_type,
        "pull_request_id": str(pr_row.id),
        "pr_number": pr_row.pr_number,
        "branch_name": pr_row.branch_name,
        "conclusion": conclusion,
    }
    check_name = check_obj.get("name")
    if isinstance(check_name, str) and check_name.strip():
        event_payload["check_name"] = check_name.strip()
    head_sha = _normalize_commit_sha(check_obj.get("head_sha"))
    if head_sha is not None:
        event_payload["head_sha"] = head_sha

    await append_run_event(
        session,
        run_id=pr_row.run_id,
        event_type=run_event_type,
        payload=event_payload,
        lock_run=True,
    )
    await _mark_delivery_status(
        session,
        delivery_id=delivery_id,
        delivery_status=WebhookDeliveryStatus.PROCESSED,
    )
    await commit_and_publish_run_events(session, redis_client)

    logger.info(
        "webhook.check_tracked",
        delivery_id=delivery_id,
        event_type=event_type,
        run_id=str(pr_row.run_id),
        pr_number=pr_row.pr_number,
        conclusion=conclusion,
    )
    return WebhookIngestionResponse(
        status="accepted",
        delivery_id=delivery_id,
        run_id=pr_row.run_id,
        reason=reason,
    )


async def process_github_webhook(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    github_client: GitHubClient | None,
    delivery_id: str,
    event_type: str,
    signature_valid: bool,
    payload: dict[str, object],
    redis_client: Redis | None = None,
) -> WebhookIngestionResponse:
    """Resolve missing base `commit_sha` outside DB TX, then ingest webhook atomically."""
    resolved_commit_sha: str | None = None

    if event_type == "issues" and payload.get("action") == "opened":
        repo_payload = payload.get("repository")
        default_branch_sha = (
            repo_payload.get("default_branch_sha") if isinstance(repo_payload, Mapping) else None
        )
        explicit_sha = _normalize_commit_sha(payload.get("commit_sha") or default_branch_sha)
        if explicit_sha is None and isinstance(repo_payload, Mapping):
            owner_name = _parse_owner_name(repo_payload)
            lookup_target: tuple[str, str, str, int] | None = None
            if owner_name is not None:
                owner, name = owner_name
                async with session_factory() as read_session:
                    already_seen = await read_session.scalar(
                        select(WebhookDelivery.id).where(
                            WebhookDelivery.delivery_id == delivery_id
                        )
                    )
                    if already_seen is None:
                        repo = await read_session.scalar(
                            select(Repository).where(
                                Repository.owner == owner,
                                Repository.name == name,
                                Repository.is_active.is_(True),
                            )
                        )
                        if repo is not None:
                            raw_default = repo_payload.get("default_branch")
                            branch = (
                                repo.default_branch
                                or (raw_default.strip() if isinstance(raw_default, str) else "")
                                or "main"
                            )
                            installation_id = (
                                repo.installation_id
                                if repo.installation_id is not None
                                else _parse_installation_id(payload)
                            )
                            if installation_id is not None:
                                lookup_target = (owner, name, branch, installation_id)

            if lookup_target is not None and github_client is not None:
                owner, name, branch, installation_id = lookup_target
                # Outbound GitHub call strictly outside any DB transaction; errors return 502.
                resolved_commit_sha = await github_client.get_branch_head_sha(
                    installation_id=installation_id,
                    owner=owner,
                    repo=name,
                    branch=branch,
                )

    async with session_factory() as session:
        return await ingest_github_webhook(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            signature_valid=signature_valid,
            payload=payload,
            resolved_commit_sha=resolved_commit_sha,
            redis_client=redis_client,
        )


async def ingest_github_webhook(
    session: AsyncSession,
    *,
    delivery_id: str,
    event_type: str,
    signature_valid: bool,
    payload: dict[str, object],
    resolved_commit_sha: str | None = None,
    redis_client: Redis | None = None,
) -> WebhookIngestionResponse:
    """Atomically deduplicate and ingest a GitHub webhook inside one DB transaction."""
    insert_stmt = (
        pg_insert(WebhookDelivery)
        .values(
            delivery_id=delivery_id,
            event_type=event_type,
            signature_valid=signature_valid,
            payload=payload,
            status=WebhookDeliveryStatus.RECEIVED.value,
        )
        .on_conflict_do_nothing(index_elements=["delivery_id"])
        .returning(WebhookDelivery.id)
    )
    inserted_delivery_id = await session.scalar(insert_stmt)
    if inserted_delivery_id is None:
        await session.commit()
        logger.info(
            "webhook.duplicate",
            delivery_id=delivery_id,
            event_type=event_type,
            status="duplicate",
        )
        return WebhookIngestionResponse(status="duplicate", delivery_id=delivery_id)

    if event_type == "pull_request":
        return await _handle_pull_request_event(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            payload=payload,
            redis_client=redis_client,
        )

    if event_type in ("check_run", "check_suite"):
        return await _handle_check_event(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            payload=payload,
            redis_client=redis_client,
        )

    if event_type != "issues" or payload.get("action") != "opened":
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="unsupported_event",
        )

    repo_payload = payload.get("repository")
    issue_payload = payload.get("issue")
    if not isinstance(repo_payload, Mapping) or not isinstance(issue_payload, Mapping):
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="missing_repository_or_issue",
        )

    owner_name = _parse_owner_name(repo_payload)
    commit_sha = _normalize_commit_sha(
        payload.get("commit_sha") or repo_payload.get("default_branch_sha")
    ) or _normalize_commit_sha(resolved_commit_sha)
    if owner_name is None or commit_sha is None:
        reason = "missing_repository_identity" if owner_name is None else "missing_commit_sha"
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason=reason,
        )

    owner, name = owner_name
    repo = await session.scalar(
        select(Repository).where(
            Repository.owner == owner,
            Repository.name == name,
            Repository.is_active.is_(True),
        )
    )
    if repo is None:
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="repository_not_registered",
        )

    payload_installation_id = _parse_installation_id(payload)
    if repo.installation_id is None and payload_installation_id is not None:
        repo.installation_id = payload_installation_id

    issue_number = issue_payload.get("number")
    title = issue_payload.get("title")
    html_url = issue_payload.get("html_url")
    if (
        isinstance(issue_number, bool)
        or not isinstance(issue_number, int)
        or issue_number <= 0
        or not isinstance(title, str)
        or not title.strip()
        or not isinstance(html_url, str)
        or not html_url.strip()
    ):
        return await _ignore_delivery(
            session,
            delivery_id=delivery_id,
            event_type=event_type,
            reason="invalid_issue_payload",
        )

    body_raw = issue_payload.get("body")
    body = body_raw if isinstance(body_raw, str) else ""
    user_obj = issue_payload.get("user")
    author = (
        str(user_obj["login"])
        if isinstance(user_obj, Mapping) and isinstance(user_obj.get("login"), str)
        else None
    )
    labels = _parse_labels(issue_payload.get("labels"))
    github_issue_id_raw = issue_payload.get("id")
    github_issue_id = (
        github_issue_id_raw
        if isinstance(github_issue_id_raw, int) and not isinstance(github_issue_id_raw, bool)
        else None
    )

    upsert_issue = pg_insert(Issue).values(
        repository_id=repo.id,
        issue_number=issue_number,
        title=title.strip()[:512],
        body=body,
        state=IssueState.OPEN.value,
        author=author[:128] if author is not None else None,
        labels=labels,
        url=html_url.strip()[:1024],
        github_issue_id=github_issue_id,
    )
    upsert_stmt = upsert_issue.on_conflict_do_update(
        index_elements=["repository_id", "issue_number"],
        set_={
            "title": upsert_issue.excluded.title,
            "body": upsert_issue.excluded.body,
            "state": upsert_issue.excluded.state,
            "author": upsert_issue.excluded.author,
            "labels": upsert_issue.excluded.labels,
            "url": upsert_issue.excluded.url,
            "github_issue_id": upsert_issue.excluded.github_issue_id,
            "updated_at": datetime.now(UTC),
        },
    ).returning(Issue.id)
    issue_id = await session.scalar(upsert_stmt)
    if issue_id is None:
        raise RuntimeError("Failed to upsert issue row")

    run = Run(
        repository_id=repo.id,
        issue_id=issue_id,
        commit_sha=commit_sha,
        state=RunState.QUEUED.value,
    )
    session.add(run)
    await session.flush()

    await append_run_event(
        session,
        run_id=run.id,
        event_type="run.queued",
        payload={"delivery_id": delivery_id, "commit_sha": commit_sha},
        lock_run=True,
    )
    outbox = await enqueue_outbox_event(
        session,
        topic=TOPIC_INDEXING,
        aggregate_type="run",
        aggregate_id=str(run.id),
        payload={
            "run_id": str(run.id),
            "repository_id": str(repo.id),
            "issue_id": str(issue_id),
            "commit_sha": commit_sha,
            "delivery_id": delivery_id,
        },
    )
    await _mark_delivery_status(
        session,
        delivery_id=delivery_id,
        delivery_status=WebhookDeliveryStatus.PROCESSED,
    )
    await commit_and_publish_run_events(session, redis_client)

    logger.info(
        "webhook.accepted",
        delivery_id=delivery_id,
        event_type=event_type,
        status="accepted",
        run_id=str(run.id),
        commit_sha=commit_sha,
    )
    return WebhookIngestionResponse(
        status="accepted",
        delivery_id=delivery_id,
        run_id=run.id,
        outbox_event_id=outbox.id,
    )
