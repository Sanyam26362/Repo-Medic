"""Live PostgreSQL + Redis integration tests for Phase 5.4 webhooks, PR & check tracking."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Sequence
from typing import Literal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from repomedic.core.config import AppSettings, Settings, get_settings
from repomedic.main import create_app
from repomedic.modules.github import (
    FakeGitHubClient,
    GitHubAPIError,
    GitHubBranchRef,
    GitHubCheckRun,
    GitHubCommit,
    GitHubPullRequest,
    GitHubTreeEntry,
    InstallationToken,
)
from repomedic.modules.github.models import PullRequest, PullRequestStatus, WebhookDelivery
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import OutboxEvent, Run, RunEvent, RunState

pytestmark = pytest.mark.integration

_WEBHOOK_SECRET = "phase5-webhook-secret"
_HEAD_SHA = "e" * 40
_SYNC_SHA = "b" * 40


def _sign(body: bytes, secret: str = _WEBHOOK_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _make_settings() -> Settings:
    base = get_settings()
    return Settings(
        app=AppSettings(
            app_env="test",
            service_name="repomedic-api",
            database_url=base.app.database_url,
            redis_url=base.app.redis_url,
            otel_enabled=False,
            github_webhook_secret=_WEBHOOK_SECRET,
        )
    )


class _SpyGitHubClient:
    def __init__(self, inner: FakeGitHubClient) -> None:
        self._inner = inner
        self.calls: list[str] = []
        self.fail_next_branch_sha: bool = False
        self.closed: bool = False

    async def aclose(self) -> None:
        self.closed = True

    async def get_installation_token(self, installation_id: int) -> InstallationToken:
        self.calls.append("get_installation_token")
        return await self._inner.get_installation_token(installation_id)

    async def get_branch_head_sha(
        self, *, installation_id: int, owner: str, repo: str, branch: str
    ) -> str:
        self.calls.append(f"get_branch_head_sha:{owner}/{repo}:{branch}:{installation_id}")
        if self.fail_next_branch_sha:
            self.fail_next_branch_sha = False
            raise GitHubAPIError("transient upstream failure", status_code=503)
        return await self._inner.get_branch_head_sha(
            installation_id=installation_id, owner=owner, repo=repo, branch=branch
        )

    async def get_commit(
        self, *, installation_id: int, owner: str, repo: str, commit_sha: str
    ) -> GitHubCommit:
        self.calls.append("get_commit")
        return await self._inner.get_commit(
            installation_id=installation_id, owner=owner, repo=repo, commit_sha=commit_sha
        )

    async def create_blob(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        content: str,
        encoding: Literal["utf-8", "base64"] = "utf-8",
    ) -> str:
        self.calls.append("create_blob")
        return await self._inner.create_blob(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            content=content,
            encoding=encoding,
        )

    async def create_tree(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        base_tree_sha: str,
        entries: Sequence[GitHubTreeEntry],
    ) -> str:
        self.calls.append("create_tree")
        return await self._inner.create_tree(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            base_tree_sha=base_tree_sha,
            entries=entries,
        )

    async def create_commit(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        message: str,
        tree_sha: str,
        parent_shas: Sequence[str],
    ) -> GitHubCommit:
        self.calls.append("create_commit")
        return await self._inner.create_commit(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            message=message,
            tree_sha=tree_sha,
            parent_shas=parent_shas,
        )

    async def get_ref(
        self, *, installation_id: int, owner: str, repo: str, ref: str
    ) -> GitHubBranchRef | None:
        self.calls.append("get_ref")
        return await self._inner.get_ref(
            installation_id=installation_id, owner=owner, repo=repo, ref=ref
        )

    async def create_ref(
        self, *, installation_id: int, owner: str, repo: str, ref: str, sha: str
    ) -> GitHubBranchRef:
        self.calls.append("create_ref")
        return await self._inner.create_ref(
            installation_id=installation_id, owner=owner, repo=repo, ref=ref, sha=sha
        )

    async def update_ref(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        ref: str,
        sha: str,
        force: bool = False,
    ) -> GitHubBranchRef:
        self.calls.append("update_ref")
        return await self._inner.update_ref(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            ref=ref,
            sha=sha,
            force=force,
        )

    async def create_pull_request(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        title: str,
        body: str,
        head: str,
        base: str,
        draft: bool = False,
    ) -> GitHubPullRequest:
        self.calls.append("create_pull_request")
        return await self._inner.create_pull_request(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            title=title,
            body=body,
            head=head,
            base=base,
            draft=draft,
        )

    async def list_open_pull_requests_for_head(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        head: str,
        base: str | None = None,
    ) -> list[GitHubPullRequest]:
        self.calls.append("list_open_pull_requests_for_head")
        return await self._inner.list_open_pull_requests_for_head(
            installation_id=installation_id,
            owner=owner,
            repo=repo,
            head=head,
            base=base,
        )

    async def get_pull_request(
        self, *, installation_id: int, owner: str, repo: str, pr_number: int
    ) -> GitHubPullRequest:
        self.calls.append("get_pull_request")
        return await self._inner.get_pull_request(
            installation_id=installation_id, owner=owner, repo=repo, pr_number=pr_number
        )

    async def list_check_runs_for_ref(
        self, *, installation_id: int, owner: str, repo: str, ref: str
    ) -> list[GitHubCheckRun]:
        self.calls.append("list_check_runs_for_ref")
        return await self._inner.list_check_runs_for_ref(
            installation_id=installation_id, owner=owner, repo=repo, ref=ref
        )


async def _cleanup(
    app_state: object,
    *,
    repo_ids: list[uuid.UUID],
    delivery_ids: list[str],
    outbox_ids: list[int],
) -> None:
    session_factory = getattr(app_state, "session_factory", None)
    if session_factory is None:
        return
    async with session_factory() as session:
        if outbox_ids:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.id.in_(outbox_ids)))
        if delivery_ids:
            await session.execute(
                delete(WebhookDelivery).where(WebhookDelivery.delivery_id.in_(delivery_ids))
            )
        if repo_ids:
            await session.execute(delete(Repository).where(Repository.id.in_(repo_ids)))
        await session.commit()


async def _post_webhook(
    client: AsyncClient,
    *,
    event_type: str,
    delivery_id: str,
    payload: dict[str, object],
    secret: str = _WEBHOOK_SECRET,
) -> tuple[int, dict[str, object]]:
    raw = json.dumps(payload).encode("utf-8")
    resp = await client.post(
        "/webhooks/github",
        content=raw,
        headers={
            "X-GitHub-Delivery": delivery_id,
            "X-GitHub-Event": event_type,
            "X-Hub-Signature-256": _sign(raw, secret=secret),
        },
    )
    return resp.status_code, resp.json()


async def test_issues_opened_resolves_sha_backfills_installation_retries_502_and_dedupes() -> None:
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-p5wh"
    repo_name = f"repo-{suffix}"
    fake_gh = FakeGitHubClient()
    fake_gh.seed_branch(owner=owner, repo=repo_name, branch="main", commit_sha=_HEAD_SHA)
    spy_gh = _SpyGitHubClient(fake_gh)

    app = create_app(_make_settings(), github_client=spy_gh)
    repo_ids: list[uuid.UUID] = []
    delivery_ids: list[str] = []
    outbox_ids: list[int] = []

    async with app.router.lifespan_context(app):
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # Register repo WITHOUT installation_id to verify automatic backfill.
                repo_resp = await client.post(
                    "/api/repos",
                    json={"owner": owner, "name": repo_name, "default_branch": "main"},
                )
                assert repo_resp.status_code == 201
                repo_id = uuid.UUID(repo_resp.json()["id"])
                repo_ids.append(repo_id)

                issue_payload: dict[str, object] = {
                    "action": "opened",
                    "installation": {"id": 555},
                    "repository": {
                        "full_name": f"{owner}/{repo_name}",
                        "name": repo_name,
                        "owner": {"login": owner},
                        "default_branch": "main",
                    },
                    "issue": {
                        "id": 1001,
                        "number": 7,
                        "title": "Bug without commit_sha",
                        "body": "Real GitHub issues webhook shape",
                        "html_url": f"https://github.com/{owner}/{repo_name}/issues/7",
                        "user": {"login": "octocat"},
                        "labels": [{"name": "bug"}],
                    },
                }

                # Invalid HMAC returns 401 with zero DB rows and zero GitHub calls.
                bad_deliv = f"bad-hmac-{suffix}"
                status_401, _ = await _post_webhook(
                    client,
                    event_type="issues",
                    delivery_id=bad_deliv,
                    payload=issue_payload,
                    secret="wrong-secret",
                )
                assert status_401 == 401
                assert spy_gh.calls == []

                # Transient GitHub error returns 502 and leaves zero delivery rows so retry works.
                retry_deliv = f"issues-retry-{suffix}"
                spy_gh.fail_next_branch_sha = True
                status_502, _ = await _post_webhook(
                    client,
                    event_type="issues",
                    delivery_id=retry_deliv,
                    payload=issue_payload,
                )
                assert status_502 == 502
                async with app.state.session_factory() as session:
                    assert (
                        await session.scalar(
                            select(WebhookDelivery).where(
                                WebhookDelivery.delivery_id == retry_deliv
                            )
                        )
                        is None
                    )

                # Retry with same delivery_id succeeds, resolves HEAD SHA, backfills installation.
                delivery_ids.append(retry_deliv)
                spy_gh.calls.clear()
                status_202, body = await _post_webhook(
                    client,
                    event_type="issues",
                    delivery_id=retry_deliv,
                    payload=issue_payload,
                )
                assert status_202 == 202
                assert body["status"] == "accepted"
                run_id = uuid.UUID(str(body["run_id"]))
                outbox_ids.append(int(str(body["outbox_event_id"])))
                assert spy_gh.calls == [f"get_branch_head_sha:{owner}/{repo_name}:main:555"]

                async with app.state.session_factory() as session:
                    repo_row = await session.get(Repository, repo_id)
                    assert repo_row is not None
                    assert repo_row.installation_id == 555

                    run_row = await session.get(Run, run_id)
                    assert run_row is not None
                    assert run_row.state == RunState.QUEUED.value
                    assert run_row.commit_sha == _HEAD_SHA

                # Duplicate delivery skips GitHub lookup completely and writes nothing new.
                spy_gh.calls.clear()
                status_dup, dup_body = await _post_webhook(
                    client,
                    event_type="issues",
                    delivery_id=retry_deliv,
                    payload=issue_payload,
                )
                assert status_dup == 200
                assert dup_body["status"] == "duplicate"
                assert spy_gh.calls == []

                # GET /api/runs/{run_id}/pull-request returns 404 before any PR exists.
                assert (await client.get(f"/api/runs/{run_id}/pull-request")).status_code == 404
                assert (
                    await client.get(f"/api/runs/{uuid.uuid4()}/pull-request")
                ).status_code == 404
        finally:
            await _cleanup(
                app.state,
                repo_ids=repo_ids,
                delivery_ids=delivery_ids,
                outbox_ids=outbox_ids,
            )

    # Caller-injected github_client must NOT be closed by FastAPI lifespan shutdown.
    assert spy_gh.closed is False


async def test_pull_request_and_check_webhook_tracking_and_dedupe() -> None:
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-p5track"
    repo_name = f"repo-{suffix}"
    branch_name = f"repomedic/issue-10-{suffix}"
    spy_gh = _SpyGitHubClient(FakeGitHubClient())

    app = create_app(_make_settings(), github_client=spy_gh)
    repo_ids: list[uuid.UUID] = []
    delivery_ids: list[str] = []

    async with app.router.lifespan_context(app):
        try:
            async with app.state.session_factory() as session:
                repo = Repository(owner=owner, name=repo_name, installation_id=888)
                session.add(repo)
                await session.flush()
                issue = Issue(
                    repository_id=repo.id,
                    issue_number=10,
                    title="Tracked PR issue",
                    url=f"https://github.com/{owner}/{repo_name}/issues/10",
                )
                session.add(issue)
                await session.flush()
                run = Run(
                    repository_id=repo.id,
                    issue_id=issue.id,
                    commit_sha=_HEAD_SHA,
                    state=RunState.PR_CREATED.value,
                )
                session.add(run)
                await session.flush()
                pr_row = PullRequest(
                    run_id=run.id,
                    repository_id=repo.id,
                    commit_sha=_HEAD_SHA,
                    branch_name=branch_name,
                    pr_number=42,
                    pr_url=f"https://github.com/{owner}/{repo_name}/pull/42",
                    status=PullRequestStatus.OPEN.value,
                )
                session.add(pr_row)
                await session.commit()
                repo_id = repo.id
                run_id = run.id
                repo_ids.append(repo_id)

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                repo_payload: dict[str, object] = {
                    "full_name": f"{owner}/{repo_name}",
                    "name": repo_name,
                    "owner": {"login": owner},
                }

                # Bad HMAC on pull_request and check_run -> 401 with zero DB rows.
                for ev_type in ("pull_request", "check_run"):
                    sc, _ = await _post_webhook(
                        client,
                        event_type=ev_type,
                        delivery_id=f"bad-{ev_type}-{suffix}",
                        payload={"action": "closed", "repository": repo_payload},
                        secret="wrong-secret",
                    )
                    assert sc == 401

                # Untracked PR number -> 200 ignored.
                untracked_deliv = f"untracked-pr-{suffix}"
                delivery_ids.append(untracked_deliv)
                sc, body = await _post_webhook(
                    client,
                    event_type="pull_request",
                    delivery_id=untracked_deliv,
                    payload={
                        "action": "closed",
                        "repository": repo_payload,
                        "pull_request": {"number": 999, "merged": False},
                    },
                )
                assert sc == 200
                assert body["status"] == "ignored"
                assert body["reason"] == "pull_request_not_tracked"

                # synchronize -> github.pr_synchronized
                sync_deliv = f"pr-sync-{suffix}"
                delivery_ids.append(sync_deliv)
                sc, body = await _post_webhook(
                    client,
                    event_type="pull_request",
                    delivery_id=sync_deliv,
                    payload={
                        "action": "synchronize",
                        "repository": repo_payload,
                        "pull_request": {"number": 42, "head": {"sha": _SYNC_SHA}},
                    },
                )
                assert sc == 202
                assert body["reason"] == "pr_synchronized"

                # closed (not merged) -> CLOSED + github.pr_closed
                close_deliv = f"pr-close-{suffix}"
                delivery_ids.append(close_deliv)
                sc, body = await _post_webhook(
                    client,
                    event_type="pull_request",
                    delivery_id=close_deliv,
                    payload={
                        "action": "closed",
                        "repository": repo_payload,
                        "pull_request": {"number": 42, "merged": False},
                    },
                )
                assert sc == 202
                assert body["reason"] == "pr_closed"
                assert (await client.get(f"/api/runs/{run_id}/pull-request")).json()[
                    "status"
                ] == "CLOSED"

                # reopened -> OPEN + github.pr_reopened
                reopen_deliv = f"pr-reopen-{suffix}"
                delivery_ids.append(reopen_deliv)
                sc, body = await _post_webhook(
                    client,
                    event_type="pull_request",
                    delivery_id=reopen_deliv,
                    payload={
                        "action": "reopened",
                        "repository": repo_payload,
                        "pull_request": {"number": 42},
                    },
                )
                assert sc == 202
                assert body["reason"] == "pr_reopened"
                assert (await client.get(f"/api/runs/{run_id}/pull-request")).json()[
                    "status"
                ] == "OPEN"

                # closed (merged=true) -> MERGED + github.pr_merged
                merge_deliv = f"pr-merge-{suffix}"
                delivery_ids.append(merge_deliv)
                sc, body = await _post_webhook(
                    client,
                    event_type="pull_request",
                    delivery_id=merge_deliv,
                    payload={
                        "action": "closed",
                        "repository": repo_payload,
                        "pull_request": {"number": 42, "merged": True},
                    },
                )
                assert sc == 202
                assert body["reason"] == "pr_merged"
                pr_api = await client.get(f"/api/runs/{run_id}/pull-request")
                assert pr_api.status_code == 200
                assert pr_api.json()["status"] == "MERGED"
                assert pr_api.json()["pr_number"] == 42

                # check_run (failure) matched by pull_requests list -> github.pr_checks_failed
                cr_deliv = f"cr-fail-{suffix}"
                delivery_ids.append(cr_deliv)
                sc, body = await _post_webhook(
                    client,
                    event_type="check_run",
                    delivery_id=cr_deliv,
                    payload={
                        "action": "completed",
                        "repository": repo_payload,
                        "check_run": {
                            "name": "pytest",
                            "conclusion": "failure",
                            "head_sha": _SYNC_SHA,
                            "pull_requests": [{"number": 42}],
                        },
                    },
                )
                assert sc == 202
                assert body["reason"] == "pr_checks_failed"

                # check_suite (success) matched by head_branch -> github.pr_checks_passed
                cs_deliv = f"cs-pass-{suffix}"
                delivery_ids.append(cs_deliv)
                sc, body = await _post_webhook(
                    client,
                    event_type="check_suite",
                    delivery_id=cs_deliv,
                    payload={
                        "action": "completed",
                        "repository": repo_payload,
                        "check_suite": {
                            "conclusion": "success",
                            "head_sha": _SYNC_SHA,
                            "head_branch": branch_name,
                            "pull_requests": [],
                        },
                    },
                )
                assert sc == 202
                assert body["reason"] == "pr_checks_passed"

                # Duplicate check_run delivery_id -> 200 duplicate, zero extra events.
                sc_dup, dup_body = await _post_webhook(
                    client,
                    event_type="check_run",
                    delivery_id=cr_deliv,
                    payload={"action": "completed", "repository": repo_payload},
                )
                assert sc_dup == 200
                assert dup_body["status"] == "duplicate"

                events_resp = await client.get(f"/api/runs/{run_id}/events")
                assert events_resp.status_code == 200
                event_types = [ev["event_type"] for ev in events_resp.json()]
                assert event_types == [
                    "github.pr_synchronized",
                    "github.pr_closed",
                    "github.pr_reopened",
                    "github.pr_merged",
                    "github.pr_checks_failed",
                    "github.pr_checks_passed",
                ]

                async with app.state.session_factory() as session:
                    ev_count = len(
                        (await session.scalars(select(RunEvent).where(RunEvent.run_id == run_id)))
                        .all()
                    )
                    assert ev_count == 6
        finally:
            await _cleanup(
                app.state,
                repo_ids=repo_ids,
                delivery_ids=delivery_ids,
                outbox_ids=[],
            )
