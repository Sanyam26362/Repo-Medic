"""End-to-end Phase 5 integration tests: QUEUED -> indexer -> agent + Docker -> PR_CREATED."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import docker
import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repomedic.core.config import get_settings
from repomedic.core.redis import create_redis_client
from repomedic.core.streams import (
    TOPIC_INDEXING,
    TOPIC_RUNS,
    dlq_stream_name,
    ensure_consumer_group,
    read_group_messages,
)
from repomedic.modules.agent import (
    ConfidenceGateDecision,
    EvidenceRef,
    FakeLLMProvider,
    LLMResponse,
    LLMToolCall,
    LLMUsage,
    MockSandboxAdapter,
    RootCauseAssessment,
    ToolRegistry,
    compute_diff_sha256,
)
from repomedic.modules.agent.framing import wrap_untrusted_data
from repomedic.modules.github import (
    FakeGitHubClient,
    GitHubBranchRef,
    GitHubCheckRun,
    GitHubCommit,
    GitHubPullRequest,
    GitHubTreeEntry,
    InstallationToken,
    build_branch_name,
)
from repomedic.modules.github.models import PullRequest, PullRequestStatus
from repomedic.modules.indexing import HashEmbeddingProvider
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import OutboxEvent, Patch, Run, RunState
from repomedic.modules.runs.outbox import OutboxRelay, enqueue_outbox_event
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec
from repomedic.modules.sandbox import SANDBOX_RUN_ID_LABEL
from repomedic.modules.sandbox.verifier import (
    StageVerificationArtifact,
    StaticDiffValidationReport,
    VerificationReport,
)

pytestmark = pytest.mark.integration

_GOOD_PATCH_DIFF = (
    "--- a/pkg/calc.py\n"
    "+++ b/pkg/calc.py\n"
    "@@ -4,2 +4,2 @@\n"
    " def add(a: int, b: int) -> int:\n"
    "-    return a - b\n"
    "+    return a + b\n"
    "--- /dev/null\n"
    "+++ b/tests/test_repro_add.py\n"
    "@@ -0,0 +1,5 @@\n"
    "+from pkg.calc import add\n"
    "+\n"
    "+\n"
    "+def test_repro_add() -> None:\n"
    "+    assert add(2, 3) == 5\n"
)


def _load_worker_module(filename: str) -> Any:
    worker_path = Path(__file__).resolve().parents[2] / "workers" / filename
    mod_name = f"repomedic_p5e2e_{filename[:-3]}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(mod_name, worker_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
    return module


def _git(repo_dir: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _create_fixture_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "--quiet")
    _git(repo_dir, "config", "user.name", "RepoMedic Test")
    _git(repo_dir, "config", "user.email", "test@repomedic.local")
    _git(repo_dir, "config", "core.autocrlf", "false")

    (repo_dir / "pkg").mkdir()
    (repo_dir / "tests").mkdir()
    (repo_dir / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo_dir / "tests" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo_dir / "pkg" / "calc.py").write_text(
        '"""Arithmetic helpers."""\n\n\n'
        "def add(a: int, b: int) -> int:\n"
        "    return a - b\n\n\n"
        "def multiply(a: int, b: int) -> int:\n"
        "    return a * b\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo_dir / "tests" / "test_existing.py").write_text(
        "from pkg.calc import multiply\n\n\n"
        "def test_multiply() -> None:\n"
        "    assert multiply(3, 4) == 12\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "initial buggy commit")
    return _git(repo_dir, "rev-parse", "HEAD")


def _llm_resp(
    *,
    content: str = "",
    tool_calls: tuple[LLMToolCall, ...] = (),
) -> LLMResponse:
    return LLMResponse(
        provider="fake",
        model="fake-llm-v1",
        content=content,
        tool_calls=tool_calls,
        usage=LLMUsage(
            input_tokens=100,
            output_tokens=25,
            total_tokens=125,
            cost_usd=Decimal("0.0010"),
        ),
        finish_reason="tool_calls" if tool_calls else "stop",
        latency_ms=5,
    )


def _assessment_json() -> str:
    return json.dumps(
        {
            "root_cause": "add subtracts b from a instead of adding a and b.",
            "evidence_refs": [
                {
                    "file_path": "pkg/calc.py",
                    "start_line": 4,
                    "end_line": 5,
                    "symbol_name": "add",
                    "rationale": "Line 5 uses subtraction instead of addition.",
                }
            ],
            "affected_files": ["pkg/calc.py"],
            "confidence_score": 0.92,
            "reproduction_plan": "Add tests/test_repro_add.py asserting add(2, 3) == 5.",
        }
    )


def _list_run_containers(run_id: uuid.UUID) -> list[str]:
    client = docker.from_env()
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": f"{SANDBOX_RUN_ID_LABEL}={run_id}"},
        )
        return [c.id or "" for c in containers]
    finally:
        client.close()


class _SpyGitHubClient:
    def __init__(self, inner: FakeGitHubClient) -> None:
        self._inner = inner
        self.calls: list[str] = []

    async def get_installation_token(self, installation_id: int) -> InstallationToken:
        self.calls.append("get_installation_token")
        return await self._inner.get_installation_token(installation_id)

    async def get_branch_head_sha(
        self, *, installation_id: int, owner: str, repo: str, branch: str
    ) -> str:
        self.calls.append("get_branch_head_sha")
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


@pytest.fixture
async def db_engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(get_settings().app.database_url, pool_pre_ping=True, future=True)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def redis_client() -> AsyncIterator[Redis]:
    client = create_redis_client(get_settings().app.redis_url)
    try:
        yield client
    finally:
        await client.aclose()


async def _cleanup(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    repo_ids: Sequence[uuid.UUID],
    outbox_ids: Sequence[int],
    run_ids: Sequence[uuid.UUID],
    streams: Sequence[str],
) -> None:
    async with session_factory() as session:
        if outbox_ids:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.id.in_(list(outbox_ids))))
        if run_ids:
            await session.execute(
                delete(OutboxEvent).where(
                    OutboxEvent.aggregate_type == "run",
                    OutboxEvent.aggregate_id.in_([str(rid) for rid in run_ids]),
                )
            )
        if repo_ids:
            await session.execute(delete(Repository).where(Repository.id.in_(list(repo_ids))))
        await session.commit()
    for stream in streams:
        await redis_client.delete(stream, dlq_stream_name(stream))


async def test_full_queued_to_pr_created_e2e_with_real_docker(
    db_engine: AsyncEngine,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    indexer_mod = _load_worker_module("indexer_worker.py")
    agent_mod = _load_worker_module("agent_worker.py")
    session_factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    repo_dir = tmp_path / f"repo-{uuid.uuid4().hex[:6]}"
    cache_root = tmp_path / f"cache-{uuid.uuid4().hex[:6]}"
    commit_sha = _create_fixture_repo(repo_dir)
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-p5e2e"
    repo_name = f"repo-{suffix}"

    idx_stream = f"{TOPIC_INDEXING}.p5-{suffix}"
    idx_group = f"idx-p5-{suffix}"
    idx_spec = WorkerStreamSpec(
        worker_name="indexer",
        stream=idx_stream,
        group=idx_group,
        event_type="worker.indexing_completed",
        max_deliveries=1,
    )
    agent_stream = TOPIC_RUNS
    agent_group = f"agent-p5-{suffix}"
    agent_spec = WorkerStreamSpec(
        worker_name="agent",
        stream=agent_stream,
        group=agent_group,
        event_type="worker.agent_job_received",
        max_deliveries=1,
    )
    outbox_ids: list[int] = []
    repo_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None

    fake_github = FakeGitHubClient()
    fake_github.seed_branch(owner=owner, repo=repo_name, branch="main", commit_sha=commit_sha)
    spy_github = _SpyGitHubClient(fake_github)

    try:
        async with session_factory() as session:
            repo = Repository(
                owner=owner,
                name=repo_name,
                default_branch="main",
                installation_id=4242,
            )
            session.add(repo)
            await session.flush()

            issue = Issue(
                repository_id=repo.id,
                issue_number=21,
                title="add returns wrong value",
                body="add(2, 3) returns -1 instead of 5.",
                url=f"https://github.com/{owner}/{repo_name}/issues/21",
            )
            session.add(issue)
            await session.flush()

            run = Run(
                repository_id=repo.id,
                issue_id=issue.id,
                commit_sha=commit_sha,
                state=RunState.QUEUED.value,
                max_steps=30,
                max_tokens=120_000,
                max_cost_usd=Decimal("1.0000"),
            )
            session.add(run)
            await session.flush()

            ev = await enqueue_outbox_event(
                session,
                topic=idx_stream,
                aggregate_type="run",
                aggregate_id=str(run.id),
                payload={
                    "run_id": str(run.id),
                    "repository_id": str(repo.id),
                    "commit_sha": commit_sha,
                    "source_url": str(repo_dir),
                },
            )
            await session.commit()
            repo_id = repo.id
            run_id = run.id
            outbox_ids.append(ev.id)

        relay = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            batch_size=10,
        )
        assert (await relay.relay_once()).published >= 1

        # Step 1: indexer worker consumes indexing job & enqueues agent outbox job.
        await ensure_consumer_group(redis_client, idx_stream, idx_group)
        idx_msgs = await read_group_messages(
            redis_client,
            stream=idx_stream,
            group=idx_group,
            consumer="idx-e2e-1",
            count=5,
            block_ms=100,
        )
        assert len(idx_msgs) == 1
        assert await indexer_mod.process_message(
            session_factory,
            redis_client,
            idx_msgs[0],
            consumer="idx-e2e-1",
            spec=idx_spec,
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            github_client=spy_github,
        )
        assert int((await redis_client.xpending(idx_stream, idx_group))["pending"]) == 0
        # Local source_url must NOT mint an installation token during indexing.
        assert spy_github.calls == []

        async with session_factory() as session:
            indexed_run = await session.get(Run, run_id)
            assert indexed_run is not None
            assert indexed_run.state == RunState.RETRIEVING.value
            assert indexed_run.repo_snapshot_id is not None
            snap_id = indexed_run.repo_snapshot_id

        # Step 2: relay enqueued repomedic.runs event and run agent_worker with real Docker.
        assert (await relay.relay_once()).published >= 1
        await ensure_consumer_group(redis_client, agent_stream, agent_group)
        agent_msgs = await read_group_messages(
            redis_client,
            stream=agent_stream,
            group=agent_group,
            consumer="agt-e2e-1",
            count=5,
            block_ms=100,
        )
        assert len(agent_msgs) == 1

        llm = FakeLLMProvider(
            [
                _llm_resp(
                    tool_calls=(
                        LLMToolCall(
                            id="g1",
                            name="get_file",
                            arguments={
                                "snapshot_id": str(snap_id),
                                "commit_sha": commit_sha,
                                "file_path": "pkg/calc.py",
                                "start_line": 1,
                                "end_line": 20,
                            },
                        ),
                    )
                ),
                _llm_resp(content=_assessment_json()),
                _llm_resp(
                    tool_calls=(
                        LLMToolCall(
                            id="p1",
                            name="apply_patch",
                            arguments={
                                "run_id": str(run_id),
                                "commit_sha": commit_sha,
                                "unified_diff": _GOOD_PATCH_DIFF,
                                "target_files": ["pkg/calc.py", "tests/test_repro_add.py"],
                                "rationale": "Fix add and add reproduction test.",
                            },
                        ),
                    )
                ),
                _llm_resp(content="Patch applied."),
            ]
        )

        snapshot_root = cache_root / str(repo_id) / commit_sha
        original_calc = (snapshot_root / "pkg" / "calc.py").read_text(encoding="utf-8")

        assert await agent_mod.process_message(
            session_factory,
            redis_client,
            agent_msgs[0],
            consumer="agt-e2e-1",
            spec=agent_spec,
            llm_provider=llm,
            tool_registry=ToolRegistry(),
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            github_client=spy_github,
        )
        assert int((await redis_client.xpending(agent_stream, agent_group))["pending"]) == 0
        assert _list_run_containers(run_id) == []
        assert (snapshot_root / "pkg" / "calc.py").read_text(encoding="utf-8") == original_calc
        assert not (snapshot_root / "tests" / "test_repro_add.py").exists()

        expected_branch = build_branch_name(21, run_id)
        async with session_factory() as session:
            final_run = await session.get(Run, run_id)
            assert final_run is not None
            assert final_run.state == RunState.PR_CREATED.value

            pr_row = await session.scalar(select(PullRequest).where(PullRequest.run_id == run_id))
            assert pr_row is not None
            assert pr_row.pr_number == 1
            assert pr_row.commit_sha == commit_sha
            assert pr_row.branch_name == expected_branch
            assert pr_row.status == PullRequestStatus.OPEN.value

        head_sha = fake_github.refs[(owner, repo_name, f"refs/heads/{expected_branch}")]
        assert fake_github.commits[(owner, repo_name, head_sha)].parents == (commit_sha,)
        pr_body = fake_github.pr_bodies[(owner, repo_name, 1)]
        assert "add subtracts b from a instead of adding a and b." in pr_body
        assert "Line 5 uses subtraction instead of addition." in pr_body
        assert "repro_base (Fail-to-Pass)" in pr_body
        assert "repro_patched (Fail-to-Pass)" in pr_body
        assert "regression (Pass-to-Pass)" in pr_body
        assert "Cost (USD)" in pr_body
        assert "$0.0040" in pr_body
    finally:
        await _cleanup(
            session_factory,
            redis_client,
            [repo_id] if repo_id is not None else [],
            outbox_ids,
            [run_id] if run_id is not None else [],
            [idx_stream, agent_stream],
        )


async def test_crash_recovery_verifying_resume_and_redelivery_idempotency(
    db_engine: AsyncEngine,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    agent_mod = _load_worker_module("agent_worker.py")
    session_factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    repo_dir = tmp_path / f"repo-{uuid.uuid4().hex[:6]}"
    cache_root = tmp_path / f"cache-{uuid.uuid4().hex[:6]}"
    commit_sha = _create_fixture_repo(repo_dir)
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-p5resume"
    repo_name = f"repo-{suffix}"

    stream = f"{TOPIC_RUNS}.p5resume-{suffix}"
    group = f"agent-p5resume-{suffix}"
    spec = WorkerStreamSpec(
        worker_name="agent",
        stream=stream,
        group=group,
        event_type="worker.agent_job_received",
        max_deliveries=1,
    )
    outbox_ids: list[int] = []
    repo_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None

    try:
        async with session_factory() as session:
            repo = Repository(
                owner=owner,
                name=repo_name,
                default_branch="main",
                installation_id=9001,
            )
            session.add(repo)
            await session.flush()

            issue = Issue(
                repository_id=repo.id,
                issue_number=33,
                title="add bug resume",
                body="Repro body",
                url=f"https://github.com/{owner}/{repo_name}/issues/33",
            )
            session.add(issue)
            await session.flush()

            decision = ConfidenceGateDecision(
                passed=True,
                target_state=RunState.PATCHING,
                assessment=RootCauseAssessment(
                    root_cause="Subtraction instead of addition",
                    evidence_refs=[
                        EvidenceRef(
                            file_path="pkg/calc.py",
                            start_line=4,
                            end_line=5,
                            symbol_name="add",
                            rationale="Wrong operator on line 5",
                        )
                    ],
                    affected_files=["pkg/calc.py"],
                    confidence_score=0.95,
                    reproduction_plan="Run tests/test_repro_add.py",
                ),
                rejection_reasons=(),
            )
            run = Run(
                repository_id=repo.id,
                issue_id=issue.id,
                commit_sha=commit_sha,
                state=RunState.VERIFYING.value,
                steps_used=4,
                tokens_used=500,
                cost_usd=Decimal("0.0040"),
                confidence_payload=decision.to_run_confidence_payload(),
            )
            session.add(run)
            await session.flush()

            diff_sha = compute_diff_sha256(_GOOD_PATCH_DIFF)
            report = VerificationReport(
                commit_sha=commit_sha,
                static_validation=StaticDiffValidationReport(
                    valid=True,
                    files_changed=["pkg/calc.py", "tests/test_repro_add.py"],
                    additions=6,
                    deletions=1,
                    diff_bytes=len(_GOOD_PATCH_DIFF.encode("utf-8")),
                    protected_violations=[],
                    errors=[],
                    diff_sha256=diff_sha,
                ),
                repro_base=StageVerificationArtifact(
                    stage="repro_base",
                    executed=True,
                    exit_code=1,
                    failed=1,
                    duration_ms=50,
                    test_paths=["tests/test_repro_add.py"],
                    stdout_tail=wrap_untrusted_data(
                        "1 failed",
                        source="run_tests:repro_base:stdout",
                    ),
                    stderr_tail=wrap_untrusted_data("", source="run_tests:repro_base:stderr"),
                    passed_stage=True,
                    verdict_reason="repro_base reproduced failure (1 failed, 0 errors)",
                ),
                repro_patched=StageVerificationArtifact(
                    stage="repro_patched",
                    executed=True,
                    exit_code=0,
                    passed=1,
                    duration_ms=50,
                    test_paths=["tests/test_repro_add.py"],
                    stdout_tail=wrap_untrusted_data(
                        "1 passed",
                        source="run_tests:repro_patched:stdout",
                    ),
                    stderr_tail=wrap_untrusted_data("", source="run_tests:repro_patched:stderr"),
                    passed_stage=True,
                    verdict_reason="repro_patched passed (1 passed, 0 failed, 0 errors)",
                ),
                regression=StageVerificationArtifact(
                    stage="regression",
                    executed=True,
                    exit_code=0,
                    passed=2,
                    duration_ms=80,
                    test_paths=[],
                    stdout_tail=wrap_untrusted_data(
                        "2 passed",
                        source="run_tests:regression:stdout",
                    ),
                    stderr_tail=wrap_untrusted_data("", source="run_tests:regression:stderr"),
                    passed_stage=True,
                    verdict_reason="regression passed (2 passed, 0 failed, 0 errors)",
                ),
                fail_to_pass_passed=True,
                pass_to_pass_passed=True,
                overall_passed=True,
                summary_reasons=["Two-stage verification passed"],
            )
            session.add(
                Patch(
                    run_id=run.id,
                    commit_sha=commit_sha,
                    unified_diff=_GOOD_PATCH_DIFF,
                    diff_sha256=diff_sha,
                    files_changed=["pkg/calc.py", "tests/test_repro_add.py"],
                    static_valid=True,
                    fail_to_pass_passed=True,
                    pass_to_pass_passed=True,
                    verification_logs=report.to_verification_logs_payload(),
                )
            )
            ev = await enqueue_outbox_event(
                session,
                topic=stream,
                aggregate_type="run",
                aggregate_id=str(run.id),
                payload={"run_id": str(run.id), "commit_sha": commit_sha},
            )
            await session.commit()
            repo_id = repo.id
            run_id = run.id
            outbox_ids.append(ev.id)

        # Populate read-only snapshot dir matching cache_root / repo_id / commit_sha.
        snap_dir = cache_root / str(repo_id) / commit_sha
        (snap_dir / "pkg").mkdir(parents=True, exist_ok=True)
        (snap_dir / "pkg" / "calc.py").write_text(
            (repo_dir / "pkg" / "calc.py").read_text(encoding="utf-8"),
            encoding="utf-8",
            newline="\n",
        )

        relay = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            batch_size=10,
        )
        assert (await relay.relay_once()).published >= 1
        await ensure_consumer_group(redis_client, stream, group)
        msgs = await read_group_messages(
            redis_client, stream=stream, group=group, consumer="c1", count=5, block_ms=100
        )
        assert len(msgs) == 1

        llm_spy = FakeLLMProvider([])
        sandbox_spy = MockSandboxAdapter()
        fake_gh = FakeGitHubClient()
        fake_gh.seed_branch(owner=owner, repo=repo_name, branch="main", commit_sha=commit_sha)
        gh_spy = _SpyGitHubClient(fake_gh)

        assert await agent_mod.process_message(
            session_factory,
            redis_client,
            msgs[0],
            consumer="c1",
            spec=spec,
            llm_provider=llm_spy,
            tool_registry=ToolRegistry(),
            sandbox_adapter=sandbox_spy,
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            github_client=gh_spy,
        )
        assert len(llm_spy.requests) == 0
        assert len(sandbox_spy.test_calls) == 0
        assert len(sandbox_spy.command_calls) == 0
        assert int((await redis_client.xpending(stream, group))["pending"]) == 0

        async with session_factory() as session:
            run_row = await session.get(Run, run_id)
            assert run_row is not None
            assert run_row.state == RunState.PR_CREATED.value

        # Redelivery after PR_CREATED must make 0 GitHub API calls and XACK cleanly.
        gh_spy.calls.clear()
        assert await agent_mod.process_message(
            session_factory,
            redis_client,
            msgs[0],
            consumer="c1",
            spec=spec,
            llm_provider=llm_spy,
            tool_registry=ToolRegistry(),
            sandbox_adapter=sandbox_spy,
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            github_client=gh_spy,
        )
        assert gh_spy.calls == []
        assert len(llm_spy.requests) == 0
    finally:
        await _cleanup(
            session_factory,
            redis_client,
            [repo_id] if repo_id is not None else [],
            outbox_ids,
            [run_id] if run_id is not None else [],
            [stream],
        )


async def test_missing_installation_id_stays_in_verifying_with_zero_github_calls(
    db_engine: AsyncEngine,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    agent_mod = _load_worker_module("agent_worker.py")
    session_factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    repo_dir = tmp_path / f"repo-{uuid.uuid4().hex[:6]}"
    cache_root = tmp_path / f"cache-{uuid.uuid4().hex[:6]}"
    commit_sha = _create_fixture_repo(repo_dir)
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-p5noinstall"
    repo_name = f"repo-{suffix}"

    stream = f"{TOPIC_RUNS}.p5noinst-{suffix}"
    group = f"agent-p5noinst-{suffix}"
    spec = WorkerStreamSpec(
        worker_name="agent",
        stream=stream,
        group=group,
        event_type="worker.agent_job_received",
        max_deliveries=1,
    )
    outbox_ids: list[int] = []
    repo_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None

    try:
        async with session_factory() as session:
            repo = Repository(
                owner=owner,
                name=repo_name,
                default_branch="main",
                installation_id=None,
            )
            session.add(repo)
            await session.flush()
            issue = Issue(
                repository_id=repo.id,
                issue_number=44,
                title="no install id",
                body="body",
                url=f"https://github.com/{owner}/{repo_name}/issues/44",
            )
            session.add(issue)
            await session.flush()
            run = Run(
                repository_id=repo.id,
                issue_id=issue.id,
                commit_sha=commit_sha,
                state=RunState.VERIFYING.value,
            )
            session.add(run)
            await session.flush()
            session.add(
                Patch(
                    run_id=run.id,
                    commit_sha=commit_sha,
                    unified_diff=_GOOD_PATCH_DIFF,
                    diff_sha256=compute_diff_sha256(_GOOD_PATCH_DIFF),
                    files_changed=["pkg/calc.py", "tests/test_repro_add.py"],
                    static_valid=True,
                    fail_to_pass_passed=True,
                    pass_to_pass_passed=True,
                    verification_logs={"overall_passed": True},
                )
            )
            ev = await enqueue_outbox_event(
                session,
                topic=stream,
                aggregate_type="run",
                aggregate_id=str(run.id),
                payload={"run_id": str(run.id), "commit_sha": commit_sha},
            )
            await session.commit()
            repo_id = repo.id
            run_id = run.id
            outbox_ids.append(ev.id)

        relay = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            batch_size=10,
        )
        assert (await relay.relay_once()).published >= 1
        await ensure_consumer_group(redis_client, stream, group)
        msgs = await read_group_messages(
            redis_client, stream=stream, group=group, consumer="c1", count=5, block_ms=100
        )
        assert len(msgs) == 1

        gh_spy = _SpyGitHubClient(FakeGitHubClient())
        assert await agent_mod.process_message(
            session_factory,
            redis_client,
            msgs[0],
            consumer="c1",
            spec=spec,
            llm_provider=FakeLLMProvider([]),
            tool_registry=ToolRegistry(),
            sandbox_adapter=MockSandboxAdapter(),
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            github_client=gh_spy,
        )
        assert gh_spy.calls == []
        assert int((await redis_client.xpending(stream, group))["pending"]) == 0

        async with session_factory() as session:
            run_row = await session.get(Run, run_id)
            assert run_row is not None
            assert run_row.state == RunState.VERIFYING.value
            pr_row = await session.scalar(select(PullRequest).where(PullRequest.run_id == run_id))
            assert pr_row is None
    finally:
        await _cleanup(
            session_factory,
            redis_client,
            [repo_id] if repo_id is not None else [],
            outbox_ids,
            [run_id] if run_id is not None else [],
            [stream],
        )
