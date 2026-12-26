"""GitHub webhook HMAC verification and atomic idempotent ingestion service."""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from repomedic.core.logging import get_logger
from repomedic.core.streams import TOPIC_INDEXING
from repomedic.modules.github.models import WebhookDelivery, WebhookDeliveryStatus
from repomedic.modules.github.schemas import WebhookIngestionResponse
from repomedic.modules.issues.models import Issue, IssueState
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Run, RunState
from repomedic.modules.runs.outbox import enqueue_outbox_event
from repomedic.modules.runs.service import append_run_event

logger = get_logger(__name__)

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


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


async def ingest_github_webhook(
    session: AsyncSession,
    *,
    delivery_id: str,
    event_type: str,
    signature_valid: bool,
    payload: dict[str, object],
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

    if event_type != "issues" or payload.get("action") != "opened":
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
            reason="unsupported_event",
        )
        return WebhookIngestionResponse(
            status="ignored",
            delivery_id=delivery_id,
            reason="unsupported_event",
        )

    repo_payload = payload.get("repository")
    issue_payload = payload.get("issue")
    if not isinstance(repo_payload, Mapping) or not isinstance(issue_payload, Mapping):
        await _mark_delivery_status(
            session,
            delivery_id=delivery_id,
            delivery_status=WebhookDeliveryStatus.IGNORED,
        )
        await session.commit()
        return WebhookIngestionResponse(
            status="ignored",
            delivery_id=delivery_id,
            reason="missing_repository_or_issue",
        )

    owner_name = _parse_owner_name(repo_payload)
    commit_sha = _normalize_commit_sha(
        payload.get("commit_sha") or repo_payload.get("default_branch_sha")
    )
    if owner_name is None or commit_sha is None:
        reason = "missing_repository_identity" if owner_name is None else "missing_commit_sha"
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

    owner, name = owner_name
    repo = await session.scalar(
        select(Repository).where(
            Repository.owner == owner,
            Repository.name == name,
            Repository.is_active.is_(True),
        )
    )
    if repo is None:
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
            reason="repository_not_registered",
        )
        return WebhookIngestionResponse(
            status="ignored",
            delivery_id=delivery_id,
            reason="repository_not_registered",
        )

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
        await _mark_delivery_status(
            session,
            delivery_id=delivery_id,
            delivery_status=WebhookDeliveryStatus.IGNORED,
        )
        await session.commit()
        return WebhookIngestionResponse(
            status="ignored",
            delivery_id=delivery_id,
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
    await session.commit()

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
