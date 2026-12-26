"""Redis Streams handler executing commit-pinned indexing for `repomedic.indexing` jobs."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.core.alerts import AlertDispatcher, emit_alert
from repomedic.core.logging import get_logger
from repomedic.core.streams import (
    TOPIC_RUNS,
    RawStreamMessage,
    StreamMessage,
    ack_message,
    get_delivery_count,
    send_to_dlq,
)
from repomedic.modules.indexing.embeddings import EmbeddingProvider
from repomedic.modules.indexing.indexer import index_snapshot
from repomedic.modules.indexing.snapshot_store import validate_commit_sha
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Run, RunState
from repomedic.modules.runs.outbox import enqueue_outbox_event
from repomedic.modules.runs.service import (
    append_run_event,
    commit_and_publish_run_events,
    transition_run_state,
)
from repomedic.modules.runs.state_machine import RunNotFoundError, is_terminal
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec

if TYPE_CHECKING:
    from repomedic.modules.github.client import GitHubClient

logger = get_logger(__name__)

_ALREADY_PAST_INDEXING_STATES: frozenset[RunState] = frozenset(
    {
        RunState.RETRIEVING,
        RunState.DIAGNOSING,
        RunState.PATCHING,
        RunState.VERIFYING,
    }
)


def _extract_run_id(message: StreamMessage) -> uuid.UUID:
    raw = message.payload.get("run_id")
    if raw is None and message.aggregate_type == "run":
        raw = message.aggregate_id
    if not isinstance(raw, str):
        raise ValueError("Indexing message is missing a string 'run_id'")
    return uuid.UUID(raw)


def _resolve_optional_uuid(value: object, field_name: str) -> uuid.UUID | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Indexing message field '{field_name}' must be a string UUID")
    return uuid.UUID(value)


async def handle_indexing_message(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    raw_message: RawStreamMessage,
    spec: WorkerStreamSpec,
    consumer: str,
    cache_root: Path,
    embedding_provider: EmbeddingProvider,
    timeout_seconds: float = 120.0,
    github_client: GitHubClient | None = None,
    alert_dispatcher: AlertDispatcher | None = None,
) -> bool:
    """Handle one `repomedic.indexing` stream message with idempotency and post-commit XACK."""
    run_uuid: uuid.UUID | None = None
    run_id_log: str | None = None
    outbox_id_log: int | None = None
    topic_log: str | None = None

    try:
        message = raw_message.parse()
        outbox_id_log = message.outbox_id
        topic_log = message.topic
        run_id = _extract_run_id(message)
        run_uuid = run_id
        run_id_log = str(run_id)

        payload_repo_id = _resolve_optional_uuid(
            message.payload.get("repository_id"),
            "repository_id",
        )
        raw_commit_sha = message.payload.get("commit_sha")
        raw_source_url = message.payload.get("source_url")

        # Short TX 1: inspect/lock run, transition QUEUED -> INDEXING, resolve source URL.
        skip_already_processed = False
        installation_id: int | None = None
        async with session_factory() as session:
            run = await session.scalar(
                select(Run)
                .where(Run.id == run_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if run is None:
                raise RunNotFoundError(run_id=run_id)

            current_state = RunState(run.state)
            if current_state in _ALREADY_PAST_INDEXING_STATES or is_terminal(current_state):
                skip_already_processed = True
                repository_id = run.repository_id
                commit_sha = run.commit_sha
                source_url_or_path = ""
            elif current_state in (RunState.QUEUED, RunState.INDEXING):
                repository_id = (
                    payload_repo_id if payload_repo_id is not None else run.repository_id
                )
                commit_sha = validate_commit_sha(
                    str(raw_commit_sha) if raw_commit_sha is not None else run.commit_sha
                )
                repo = await session.get(Repository, repository_id)
                if isinstance(raw_source_url, str) and raw_source_url.strip():
                    source_url_or_path = raw_source_url.strip()
                else:
                    if repo is None:
                        raise ValueError(f"Repository {repository_id} not found for run {run_id}")
                    source_url_or_path = f"https://github.com/{repo.owner}/{repo.name}.git"
                if repo is not None:
                    installation_id = repo.installation_id

                if current_state is RunState.QUEUED:
                    await transition_run_state(
                        session,
                        run_id=run.id,
                        to_state=RunState.INDEXING,
                        reason="indexing_started",
                        metadata={"consumer": consumer, "stream_message_id": message.message_id},
                    )
                await commit_and_publish_run_events(session, redis_client)
            else:
                raise ValueError(
                    f"Unexpected run state {current_state.value} for indexing job {run_id}"
                )

        if skip_already_processed:
            await ack_message(
                redis_client,
                stream=raw_message.stream,
                group=spec.group,
                message_id=raw_message.message_id,
            )
            logger.info(
                "worker.indexing_skipped_already_processed",
                worker=spec.worker_name,
                consumer=consumer,
                run_id=run_id_log,
                stream_message_id=raw_message.message_id,
            )
            return True

        # Outside DB TX: mint installation token (HTTPS GitHub only), materialize & index snapshot.
        auth_token: str | None = None
        if (
            github_client is not None
            and installation_id is not None
            and source_url_or_path.lower().startswith("https://github.com/")
        ):
            tok = await github_client.get_installation_token(installation_id)
            auth_token = tok.token

        result = await index_snapshot(
            session_factory=session_factory,
            repository_id=repository_id,
            commit_sha=commit_sha,
            source_url_or_path=source_url_or_path,
            cache_root=cache_root,
            embedding_provider=embedding_provider,
            timeout_seconds=timeout_seconds,
            auth_token=auth_token,
        )

        # Short TX 2: link snapshot, INDEXING -> RETRIEVING, event, outbox to repomedic.runs.
        async with session_factory() as session:
            locked_run = await session.scalar(
                select(Run)
                .where(Run.id == run_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if locked_run is None:
                raise RunNotFoundError(run_id=run_id)

            locked_run.repo_snapshot_id = result.snapshot_id
            run_state_now = RunState(locked_run.state)
            if run_state_now is RunState.INDEXING:
                await transition_run_state(
                    session,
                    run_id=locked_run.id,
                    to_state=RunState.RETRIEVING,
                    reason="indexing_completed",
                    metadata={
                        "snapshot_id": str(result.snapshot_id),
                        "commit_sha": result.commit_sha,
                        "chunks_count": result.chunks_count,
                        "symbols_count": result.symbols_count,
                        "reused_existing": result.reused_existing,
                    },
                )
                await append_run_event(
                    session,
                    run_id=locked_run.id,
                    event_type="worker.indexing_completed",
                    payload={
                        "snapshot_id": str(result.snapshot_id),
                        "commit_sha": result.commit_sha,
                        "chunks_count": result.chunks_count,
                        "symbols_count": result.symbols_count,
                        "reused_existing": result.reused_existing,
                        "embedding_model": result.embedding_model,
                        "outbox_id": message.outbox_id,
                        "stream_message_id": message.message_id,
                        "worker": spec.worker_name,
                        "consumer": consumer,
                    },
                    lock_run=False,
                )
                await enqueue_outbox_event(
                    session,
                    topic=TOPIC_RUNS,
                    aggregate_type="run",
                    aggregate_id=str(locked_run.id),
                    payload={
                        "run_id": str(locked_run.id),
                        "repository_id": str(repository_id),
                        "snapshot_id": str(result.snapshot_id),
                        "commit_sha": result.commit_sha,
                    },
                )
            await commit_and_publish_run_events(session, redis_client)

        # XACK strictly after DB commit succeeds.
        await ack_message(
            redis_client,
            stream=raw_message.stream,
            group=spec.group,
            message_id=raw_message.message_id,
        )
        logger.info(
            "worker.indexing_message_processed",
            worker=spec.worker_name,
            consumer=consumer,
            run_id=run_id_log,
            snapshot_id=str(result.snapshot_id),
            commit_sha=result.commit_sha,
            reused_existing=result.reused_existing,
            stream_message_id=raw_message.message_id,
            outbox_id=outbox_id_log,
            topic=topic_log,
        )
        return True
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        deliveries = await get_delivery_count(
            redis_client,
            stream=raw_message.stream,
            group=spec.group,
            message_id=raw_message.message_id,
        )
        if deliveries >= spec.max_deliveries:
            if run_uuid is not None:
                try:
                    async with session_factory() as fail_session:
                        run_row = await fail_session.scalar(
                            select(Run)
                            .where(Run.id == run_uuid)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                        if run_row is not None and RunState(run_row.state) in (
                            RunState.QUEUED,
                            RunState.INDEXING,
                        ):
                            await transition_run_state(
                                fail_session,
                                run_id=run_row.id,
                                to_state=RunState.FAILED,
                                reason="indexing_dead_lettered",
                                error_message=error_text[:2000],
                            )
                            await commit_and_publish_run_events(fail_session, redis_client)
                except Exception as db_exc:  # noqa: BLE001 - DLQ must still complete
                    logger.warning(
                        "worker.dead_letter_state_update_failed",
                        worker=spec.worker_name,
                        consumer=consumer,
                        run_id=run_id_log,
                        error=f"{type(db_exc).__name__}: {db_exc}",
                    )
            dlq_id = await send_to_dlq(
                redis_client,
                stream=raw_message.stream,
                group=spec.group,
                message=raw_message,
                error=error_text,
                deliveries=deliveries,
            )
            logger.error(
                "worker.message_dead_lettered",
                worker=spec.worker_name,
                consumer=consumer,
                stream_message_id=raw_message.message_id,
                dlq_message_id=dlq_id,
                outbox_id=outbox_id_log,
                topic=topic_log,
                run_id=run_id_log,
                attempts=deliveries,
                error=error_text,
            )
            await emit_alert(
                alert_dispatcher,
                alert_type="worker.job_dead_lettered",
                severity="critical",
                service=f"repomedic-{spec.worker_name}-worker",
                summary=f"Indexing job dead-lettered after {deliveries} deliveries",
                run_id=run_id_log,
                details={
                    "worker": spec.worker_name,
                    "consumer": consumer,
                    "stream": raw_message.stream,
                    "stream_message_id": raw_message.message_id,
                    "dlq_message_id": dlq_id,
                    "outbox_id": outbox_id_log,
                    "attempts": deliveries,
                    "error_type": type(exc).__name__,
                },
            )
        else:
            logger.warning(
                "worker.message_failed",
                worker=spec.worker_name,
                consumer=consumer,
                stream_message_id=raw_message.message_id,
                outbox_id=outbox_id_log,
                topic=topic_log,
                run_id=run_id_log,
                attempts=deliveries,
                error=error_text,
            )
        return False
