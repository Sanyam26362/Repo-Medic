"""Live PostgreSQL + Redis integration tests for Phase 1.4 REST & webhook routes."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from repomedic.core.config import AppSettings, Settings, get_settings
from repomedic.core.streams import TOPIC_INDEXING, dlq_stream_name
from repomedic.main import create_app
from repomedic.modules.github.models import WebhookDelivery
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs import (
    OutboxEvent,
    OutboxRelay,
    Run,
    RunEvent,
    RunState,
    WorkerStreamSpec,
    consume_once,
)

pytestmark = pytest.mark.integration

TEST_SECRET = "integration-webhook-secret"
SAMPLE_SHA = "f" * 40


def _sign(body: bytes, secret: str = TEST_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _make_integration_settings() -> Settings:
    base = get_settings()
    return Settings(
        app=AppSettings(
            app_env="test",
            service_name="repomedic-api",
            database_url=base.app.database_url,
            redis_url=base.app.redis_url,
            otel_enabled=False,
            github_webhook_secret=TEST_SECRET,
        )
    )


def _issue_opened_payload(
    *,
    owner: str,
    name: str,
    issue_number: int = 12,
    commit_sha: str | None = SAMPLE_SHA,
) -> dict[str, object]:
    body: dict[str, object] = {
        "action": "opened",
        "repository": {
            "full_name": f"{owner}/{name}",
            "name": name,
            "owner": {"login": owner},
        },
        "issue": {
            "id": 987654321,
            "number": issue_number,
            "title": "Crash on empty payload",
            "body": "Reproduces with pytest -k empty",
            "html_url": f"https://github.com/{owner}/{name}/issues/{issue_number}",
            "user": {"login": "octocat"},
            "labels": [{"name": "bug"}],
        },
    }
    if commit_sha is not None:
        body["commit_sha"] = commit_sha
    return body


async def _cleanup(
    app_state: object,
    *,
    repo_ids: list[uuid.UUID],
    delivery_ids: list[str],
    outbox_ids: list[int],
    redis_keys: list[str],
) -> None:
    session_factory = getattr(app_state, "session_factory", None)
    if session_factory is not None:
        async with session_factory() as session:
            if outbox_ids:
                await session.execute(delete(OutboxEvent).where(OutboxEvent.id.in_(outbox_ids)))
            if delivery_ids:
                await session.execute(
                    delete(WebhookDelivery).where(
                        WebhookDelivery.delivery_id.in_(delivery_ids)
                    )
                )
            if repo_ids:
                await session.execute(delete(Repository).where(Repository.id.in_(repo_ids)))
            await session.commit()

    redis_client = getattr(app_state, "redis_client", None)
    if redis_client is not None and redis_keys:
        await redis_client.delete(*redis_keys)


async def test_repos_crud_conflict_and_not_found() -> None:
    app = create_app(_make_integration_settings())
    repo_ids: list[uuid.UUID] = []
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-api-test"
    name = f"repo-{suffix}"

    async with app.router.lifespan_context(app):
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                create_resp = await client.post(
                    "/api/repos",
                    json={"owner": owner, "name": name, "installation_id": 99},
                )
                assert create_resp.status_code == 201
                created = create_resp.json()
                repo_id = uuid.UUID(created["id"])
                repo_ids.append(repo_id)
                assert created["owner"] == owner
                assert created["name"] == name
                assert created["is_active"] is True

                dup_resp = await client.post("/api/repos", json={"owner": owner, "name": name})
                assert dup_resp.status_code == 409

                list_resp = await client.get("/api/repos")
                assert list_resp.status_code == 200
                assert any(item["id"] == str(repo_id) for item in list_resp.json())

                get_resp = await client.get(f"/api/repos/{repo_id}")
                assert get_resp.status_code == 200
                assert get_resp.json()["id"] == str(repo_id)

                missing_resp = await client.get(f"/api/repos/{uuid.uuid4()}")
                assert missing_resp.status_code == 404
        finally:
            await _cleanup(
                app.state,
                repo_ids=repo_ids,
                delivery_ids=[],
                outbox_ids=[],
                redis_keys=[],
            )


async def test_webhook_accepts_deduplicates_rejects_bad_sig_and_ignores() -> None:
    app = create_app(_make_integration_settings())
    repo_ids: list[uuid.UUID] = []
    delivery_ids: list[str] = []
    outbox_ids: list[int] = []
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-wh-test"
    name = f"repo-{suffix}"

    async with app.router.lifespan_context(app):
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                repo_resp = await client.post("/api/repos", json={"owner": owner, "name": name})
                assert repo_resp.status_code == 201
                repo_id = uuid.UUID(repo_resp.json()["id"])
                repo_ids.append(repo_id)

                # Invalid HMAC signature must return 401 and insert zero rows.
                bad_delivery_id = f"bad-sig-{uuid.uuid4().hex}"
                raw_payload = json.dumps(
                    _issue_opened_payload(owner=owner, name=name)
                ).encode("utf-8")
                bad_resp = await client.post(
                    "/webhooks/github",
                    content=raw_payload,
                    headers={
                        "X-GitHub-Delivery": bad_delivery_id,
                        "X-GitHub-Event": "issues",
                        "X-Hub-Signature-256": _sign(raw_payload, secret="wrong-secret"),
                    },
                )
                assert bad_resp.status_code == 401
                async with app.state.session_factory() as session:
                    assert (
                        await session.scalar(
                            select(WebhookDelivery).where(
                                WebhookDelivery.delivery_id == bad_delivery_id
                            )
                        )
                        is None
                    )

                # Valid issues.opened webhook returns 202 and persists run, event, outbox.
                valid_delivery_id = f"ok-{uuid.uuid4().hex}"
                delivery_ids.append(valid_delivery_id)
                ok_resp = await client.post(
                    "/webhooks/github",
                    content=raw_payload,
                    headers={
                        "X-GitHub-Delivery": valid_delivery_id,
                        "X-GitHub-Event": "issues",
                        "X-Hub-Signature-256": _sign(raw_payload),
                    },
                )
                assert ok_resp.status_code == 202
                ok_body = ok_resp.json()
                assert ok_body["status"] == "accepted"
                run_id = uuid.UUID(ok_body["run_id"])
                outbox_event_id = int(ok_body["outbox_event_id"])
                outbox_ids.append(outbox_event_id)

                runs_resp = await client.get(
                    "/api/runs",
                    params={"repository_id": str(repo_id), "state": RunState.QUEUED.value},
                )
                assert runs_resp.status_code == 200
                assert [item["id"] for item in runs_resp.json()] == [str(run_id)]

                run_resp = await client.get(f"/api/runs/{run_id}")
                assert run_resp.status_code == 200
                assert run_resp.json()["state"] == RunState.QUEUED.value
                assert run_resp.json()["commit_sha"] == SAMPLE_SHA

                events_resp = await client.get(f"/api/runs/{run_id}/events")
                assert events_resp.status_code == 200
                events = events_resp.json()
                assert len(events) == 1
                assert events[0]["seq"] == 1
                assert events[0]["event_type"] == "run.queued"

                async with app.state.session_factory() as session:
                    ob = await session.get(OutboxEvent, outbox_event_id)
                    assert ob is not None
                    assert ob.topic == TOPIC_INDEXING

                # Duplicate delivery_id returns 200 duplicate with zero extra writes.
                dup_resp = await client.post(
                    "/webhooks/github",
                    content=raw_payload,
                    headers={
                        "X-GitHub-Delivery": valid_delivery_id,
                        "X-GitHub-Event": "issues",
                        "X-Hub-Signature-256": _sign(raw_payload),
                    },
                )
                assert dup_resp.status_code == 200
                assert dup_resp.json() == {
                    "status": "duplicate",
                    "delivery_id": valid_delivery_id,
                    "run_id": None,
                    "outbox_event_id": None,
                    "reason": None,
                }
                async with app.state.session_factory() as session:
                    run_rows = list(
                        (
                            await session.scalars(
                                select(Run).where(Run.repository_id == repo_id)
                            )
                        ).all()
                    )
                    issue_rows = list(
                        (
                            await session.scalars(
                                select(Issue).where(Issue.repository_id == repo_id)
                            )
                        ).all()
                    )
                    event_rows = list(
                        (await session.scalars(select(RunEvent).where(RunEvent.run_id == run_id)))
                        .all()
                    )
                    assert len(run_rows) == 1
                    assert len(issue_rows) == 1
                    assert len(event_rows) == 1

                # Unsupported event type (ping) is ignored and logged in webhook_deliveries.
                ping_delivery_id = f"ping-{uuid.uuid4().hex}"
                delivery_ids.append(ping_delivery_id)
                ping_body = b'{"zen":"Keep it logically awesome."}'
                ping_resp = await client.post(
                    "/webhooks/github",
                    content=ping_body,
                    headers={
                        "X-GitHub-Delivery": ping_delivery_id,
                        "X-GitHub-Event": "ping",
                        "X-Hub-Signature-256": _sign(ping_body),
                    },
                )
                assert ping_resp.status_code == 200
                assert ping_resp.json()["status"] == "ignored"
                async with app.state.session_factory() as session:
                    ping_row = await session.scalar(
                        select(WebhookDelivery).where(
                            WebhookDelivery.delivery_id == ping_delivery_id
                        )
                    )
                    assert ping_row is not None
                    assert ping_row.status == "IGNORED"

                # Unregistered repository is ignored cleanly.
                unreg_delivery_id = f"unreg-{uuid.uuid4().hex}"
                delivery_ids.append(unreg_delivery_id)
                unreg_body = json.dumps(
                    _issue_opened_payload(owner="unknown-org", name="missing-repo")
                ).encode("utf-8")
                unreg_resp = await client.post(
                    "/webhooks/github",
                    content=unreg_body,
                    headers={
                        "X-GitHub-Delivery": unreg_delivery_id,
                        "X-GitHub-Event": "issues",
                        "X-Hub-Signature-256": _sign(unreg_body),
                    },
                )
                assert unreg_resp.status_code == 200
                assert unreg_resp.json()["status"] == "ignored"
                assert unreg_resp.json()["reason"] == "repository_not_registered"

                # Unknown run_id returns 404 on both detail and events endpoints.
                missing_run_id = uuid.uuid4()
                assert (await client.get(f"/api/runs/{missing_run_id}")).status_code == 404
                assert (
                    await client.get(f"/api/runs/{missing_run_id}/events")
                ).status_code == 404
        finally:
            await _cleanup(
                app.state,
                repo_ids=repo_ids,
                delivery_ids=delivery_ids,
                outbox_ids=outbox_ids,
                redis_keys=[],
            )


async def test_end_to_end_webhook_relay_stream_worker_smoke() -> None:
    app = create_app(_make_integration_settings())
    repo_ids: list[uuid.UUID] = []
    delivery_ids: list[str] = []
    outbox_ids: list[int] = []
    redis_keys: list[str] = [TOPIC_INDEXING, dlq_stream_name(TOPIC_INDEXING)]
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-e2e-test"
    name = f"repo-{suffix}"
    test_group = f"test-indexer-e2e-{suffix}"

    async with app.router.lifespan_context(app):
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                repo_resp = await client.post("/api/repos", json={"owner": owner, "name": name})
                assert repo_resp.status_code == 201
                repo_ids.append(uuid.UUID(repo_resp.json()["id"]))

                delivery_id = f"e2e-{uuid.uuid4().hex}"
                delivery_ids.append(delivery_id)
                raw_payload = json.dumps(
                    _issue_opened_payload(owner=owner, name=name)
                ).encode("utf-8")
                wh_resp = await client.post(
                    "/webhooks/github",
                    content=raw_payload,
                    headers={
                        "X-GitHub-Delivery": delivery_id,
                        "X-GitHub-Event": "issues",
                        "X-Hub-Signature-256": _sign(raw_payload),
                    },
                )
                assert wh_resp.status_code == 202
                run_id = uuid.UUID(wh_resp.json()["run_id"])
                outbox_ids.append(int(wh_resp.json()["outbox_event_id"]))

                relay = OutboxRelay(
                    session_factory=app.state.session_factory,
                    redis_client=app.state.redis_client,
                )
                relay_result = await relay.relay_once()
                assert relay_result.published >= 1

                spec = WorkerStreamSpec(
                    worker_name="indexer",
                    stream=TOPIC_INDEXING,
                    group=test_group,
                    event_type="worker.indexing_job_received",
                )
                processed = await consume_once(
                    session_factory=app.state.session_factory,
                    redis_client=app.state.redis_client,
                    spec=spec,
                    consumer="e2e-consumer",
                    count=10,
                    block_ms=100,
                    reclaim_stale=False,
                )
                assert processed >= 1

                events_resp = await client.get(f"/api/runs/{run_id}/events")
                assert events_resp.status_code == 200
                events = events_resp.json()
                assert [(e["seq"], e["event_type"]) for e in events] == [
                    (1, "run.queued"),
                    (2, "worker.indexing_job_received"),
                ]

                tail_resp = await client.get(f"/api/runs/{run_id}/events", params={"after_seq": 1})
                assert tail_resp.status_code == 200
                assert [e["seq"] for e in tail_resp.json()] == [2]
        finally:
            await _cleanup(
                app.state,
                repo_ids=repo_ids,
                delivery_ids=delivery_ids,
                outbox_ids=outbox_ids,
                redis_keys=redis_keys,
            )
