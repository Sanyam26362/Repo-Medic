"""Live PostgreSQL 16 + pgvector + Redis 7 worker crash-recovery drills (Phase 7 Slice 7.3).

Verifies Redis Streams `XAUTOCLAIM` reclamation, real OS subprocess hard-kill (`proc.kill()`),
idempotent state-machine resumption, contiguous `RunStep` numbering with cumulative rollups,
zero duplicate GitHub PRs across crash boundaries, and `OutboxRelay` lease/post-`XADD` recovery.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repomedic.core.config import get_settings
from repomedic.core.redis import create_redis_client
from repomedic.core.streams import (
    TOPIC_RUNS,
    ack_message,
    dlq_stream_name,
    ensure_consumer_group,
    publish_stream_message,
)
from repomedic.modules.agent import (
    ConfidenceGateConfig,
    GuardrailConfig,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMUsage,
    MockSandboxAdapter,
    RecordedTestCall,
    RunWorkspaceState,
    SandboxTestResult,
    ToolDefinition,
    ToolRegistry,
)
from repomedic.modules.github import (
    FakeGitHubClient,
    GitHubPullRequest,
)
from repomedic.modules.github.models import PullRequest
from repomedic.modules.indexing import (
    EMBEDDING_DIMENSIONS,
    EmbeddingTaskType,
    HashEmbeddingProvider,
    index_snapshot,
)
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository, RepoSnapshot
from repomedic.modules.runs import (
    OutboxEvent,
    OutboxRelay,
    Patch,
    Run,
    RunState,
    RunStep,
    WorkerStreamSpec,
    enqueue_outbox_event,
)

pytestmark = pytest.mark.integration

_CLAIM_IDLE_MS = 50
_WAIT_PAST_IDLE_SECONDS = 0.15

_BUGGY_SOURCE = '''"""Arithmetic helpers."""


def add_numbers(a: int, b: int) -> int:
    """Return sum of two integers."""
    return a - b
'''
_EXISTING_TEST = '''from calc.math_ops import add_numbers


def test_add_smoke() -> None:
    assert add_numbers(2, 0) == 2
'''
_FIX_DIFF = (
    "--- a/calc/math_ops.py\n"
    "+++ b/calc/math_ops.py\n"
    "@@ -4,3 +4,3 @@\n"
    " def add_numbers(a: int, b: int) -> int:\n"
    '     """Return sum of two integers."""\n'
    "-    return a - b\n"
    "+    return a + b\n"
)
_REPRO_TEST_DIFF = (
    "--- /dev/null\n"
    "+++ b/tests/test_repro_add.py\n"
    "@@ -0,0 +1,5 @@\n"
    "+from calc.math_ops import add_numbers\n"
    "+\n"
    "+\n"
    "+def test_add_positive() -> None:\n"
    "+    assert add_numbers(2, 3) == 5\n"
)


class _SimulatedCrashError(BaseException):
    """Subclasses BaseException (like SIGKILL/CancelledError) to bypass retry/DLQ handlers."""


def _load_worker_module(filename: str) -> Any:
    worker_path = Path(__file__).resolve().parents[2] / "workers" / filename
    mod_name = f"repomedic_crash_drill_{worker_path.stem}_{uuid.uuid4().hex[:8]}"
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
        ["git", *args],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _create_fixture_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "--quiet")
    _git(repo_dir, "config", "user.name", "RepoMedic Drill")
    _git(repo_dir, "config", "user.email", "drill@repomedic.local")
    _git(repo_dir, "config", "core.autocrlf", "false")

    pkg = repo_dir / "calc"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (pkg / "math_ops.py").write_text(_BUGGY_SOURCE, encoding="utf-8", newline="\n")
    tests_dir = repo_dir / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_smoke.py").write_text(_EXISTING_TEST, encoding="utf-8", newline="\n")

    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "initial buggy commit")
    return _git(repo_dir, "rev-parse", "HEAD")


def _unique_spec(*, worker_name: str, prefix: str, event_type: str) -> WorkerStreamSpec:
    token = uuid.uuid4().hex[:10]
    return WorkerStreamSpec(
        worker_name=worker_name,
        stream=f"repomedic.test.{prefix}.{token}",
        group=f"{prefix}-group-{token}",
        event_type=event_type,
        max_deliveries=3,
        claim_idle_ms=_CLAIM_IDLE_MS,
    )


async def _pending_info(redis_client: Redis, stream: str, group: str) -> tuple[int, list[str]]:
    summary = await redis_client.xpending(stream, group)
    count = int(summary["pending"])
    consumers = [str(c["name"]) for c in summary.get("consumers", [])]
    return count, consumers


def _llm_resp(
    *,
    content: str = "",
    tool_calls: tuple[LLMToolCall, ...] = (),
    input_tokens: int = 100,
    output_tokens: int = 25,
    cost_usd: str = "0.0010",
) -> LLMResponse:
    return LLMResponse(
        provider="fake",
        model="fake-drill-v1",
        content=content,
        tool_calls=tool_calls,
        usage=LLMUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost_usd=Decimal(cost_usd),
        ),
        latency_ms=5,
        finish_reason="tool_calls" if tool_calls else "stop",
    )


class _ScriptedLLM:
    provider_name = "fake"
    model_name = "fake-drill-v1"

    def __init__(self, steps: Sequence[LLMResponse | BaseException]) -> None:
        self._steps = list(steps)
        self.call_count = 0

    async def complete(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition] = (),
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int = 4096,
    ) -> LLMResponse:
        _ = (messages, tools, response_schema, temperature, max_output_tokens)
        self.call_count += 1
        if not self._steps:
            raise AssertionError("ScriptedLLM ran out of responses")
        item = self._steps.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _CrashingEmbeddingProvider:
    model_name = "crash-embed-v1"
    dimensions = EMBEDDING_DIMENSIONS

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: EmbeddingTaskType = EmbeddingTaskType.RETRIEVAL_DOCUMENT,
    ) -> list[list[float]]:
        _ = (texts, task_type)
        raise _SimulatedCrashError("Simulated SIGKILL mid-embedding")


class _CrashAfterCreatePRGitHubClient:
    """Delegates all calls to FakeGitHubClient, crashing right after create_pull_request."""

    def __init__(self, inner: FakeGitHubClient) -> None:
        self._inner = inner

    async def create_pull_request(self, **kwargs: Any) -> GitHubPullRequest:
        pr = await self._inner.create_pull_request(**kwargs)
        raise _SimulatedCrashError(f"Simulated SIGKILL after creating PR #{pr.number}")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _valid_assessment_json() -> str:
    return json.dumps(
        {
            "root_cause": "add_numbers subtracts instead of adding",
            "evidence_refs": [
                {
                    "file_path": "calc/math_ops.py",
                    "start_line": 4,
                    "end_line": 6,
                    "symbol_name": "add_numbers",
                    "rationale": "returns a - b instead of a + b",
                }
            ],
            "affected_files": ["calc/math_ops.py"],
            "confidence_score": 0.92,
            "reproduction_plan": "Assert add_numbers(2, 3) == 5",
        }
    )


def _passing_two_stage_sandbox() -> MockSandboxAdapter:
    def _on_run_tests(call: RecordedTestCall, _ws: RunWorkspaceState) -> SandboxTestResult:
        if call.stage == "repro_base":
            return SandboxTestResult(
                exit_code=1,
                passed=0,
                failed=1,
                errors=0,
                duration_ms=15,
                stdout="1 failed in 0.01s\n",
                stderr="",
                timed_out=False,
            )
        return SandboxTestResult(
            exit_code=0,
            passed=2,
            failed=0,
            errors=0,
            duration_ms=15,
            stdout="2 passed in 0.01s\n",
            stderr="",
            timed_out=False,
        )

    return MockSandboxAdapter(on_run_tests=_on_run_tests)


async def _seed_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    owner: str,
    repo_name: str,
    commit_sha: str,
    initial_state: RunState,
    snapshot_id: uuid.UUID | None = None,
    installation_id: int | None = 42,
    enqueue_stream: str | None = None,
    source_url: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, int | None]:
    repo_id = uuid.uuid4()
    issue_id = uuid.uuid4()
    run_id = uuid.uuid4()
    outbox_id: int | None = None
    async with session_factory() as session:
        session.add(
            Repository(
                id=repo_id,
                owner=owner,
                name=repo_name,
                default_branch="main",
                installation_id=installation_id,
                protected_paths=[".github/workflows/", "Dockerfile", ".env"],
            )
        )
        await session.flush()
        session.add(
            Issue(
                id=issue_id,
                repository_id=repo_id,
                issue_number=1,
                title="add_numbers subtracts instead of adds",
                body="add_numbers(2, 3) returns -1 instead of 5.",
                state="OPEN",
                url=f"https://github.com/{owner}/{repo_name}/issues/1",
            )
        )
        await session.flush()
        session.add(
            Run(
                id=run_id,
                repository_id=repo_id,
                issue_id=issue_id,
                repo_snapshot_id=snapshot_id,
                commit_sha=commit_sha,
                state=initial_state.value,
                max_steps=20,
                max_tokens=120_000,
                max_cost_usd=Decimal("1.0000"),
            )
        )
        await session.flush()
        if enqueue_stream is not None:
            payload: dict[str, object] = {
                "run_id": str(run_id),
                "repository_id": str(repo_id),
                "commit_sha": commit_sha,
            }
            if source_url is not None:
                payload["source_url"] = source_url
            if snapshot_id is not None:
                payload["snapshot_id"] = str(snapshot_id)
            ev = await enqueue_outbox_event(
                session,
                topic=enqueue_stream,
                aggregate_type="run",
                aggregate_id=str(run_id),
                payload=payload,
            )
            outbox_id = ev.id
        await session.commit()
    return repo_id, issue_id, run_id, outbox_id


async def _cleanup(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    *,
    repo_ids: Sequence[uuid.UUID],
    run_ids: Sequence[uuid.UUID],
    streams: Sequence[str],
) -> None:
    async with session_factory() as session:
        if run_ids:
            await session.execute(
                delete(OutboxEvent).where(
                    OutboxEvent.aggregate_id.in_([str(rid) for rid in run_ids])
                )
            )
        for repo_id in repo_ids:
            await session.execute(delete(Repository).where(Repository.id == repo_id))
        await session.commit()
    keys_to_delete: list[str] = []
    for stream in streams:
        keys_to_delete.append(stream)
        keys_to_delete.append(dlq_stream_name(stream))
    if keys_to_delete:
        await redis_client.delete(*keys_to_delete)


@pytest.fixture
async def live_clients() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], Redis]]:
    settings = get_settings()
    engine: AsyncEngine = create_async_engine(settings.app.database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis_client = create_redis_client(settings.app.redis_url)
    try:
        yield factory, redis_client
    finally:
        await redis_client.aclose()
        await engine.dispose()


# ---------------------------------------------------------------------------
# Drill 1: Indexer mid-job crash & XAUTOCLAIM recovery
# ---------------------------------------------------------------------------


async def test_drill_1_indexer_mid_job_crash_and_xautoclaim_recovery(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
    tmp_path: Path,
) -> None:
    session_factory, redis_client = live_clients
    indexer_worker = _load_worker_module("indexer_worker.py")
    spec = _unique_spec(
        worker_name="indexer",
        prefix="drill1_idx",
        event_type="worker.indexing_completed",
    )
    repo_dir = tmp_path / "repo_d1"
    cache_root = tmp_path / "cache_d1"
    commit_sha = _create_fixture_repo(repo_dir)
    repo_id, _issue_id, run_id, _outbox_id = await _seed_run(
        session_factory,
        owner="drill-org",
        repo_name=f"d1-{uuid.uuid4().hex[:8]}",
        commit_sha=commit_sha,
        initial_state=RunState.QUEUED,
        enqueue_stream=spec.stream,
        source_url=str(repo_dir),
    )
    try:
        await ensure_consumer_group(redis_client, spec.stream, spec.group)
        relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        relayed = await relay.relay_once()
        assert relayed.published == 1

        with pytest.raises(_SimulatedCrashError):
            await indexer_worker.consume_indexing_once(
                session_factory=session_factory,
                redis_client=redis_client,
                spec=spec,
                consumer="indexer-dead-1",
                cache_root=cache_root,
                embedding_provider=_CrashingEmbeddingProvider(),
                block_ms=100,
                reclaim_stale=False,
            )

        async with session_factory() as session:
            run_mid = await session.get(Run, run_id)
            assert run_mid is not None and RunState(run_mid.state) is RunState.INDEXING
            runs_outbox_mid = list(
                await session.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.topic == TOPIC_RUNS,
                        OutboxEvent.aggregate_id == str(run_id),
                    )
                )
            )
            assert runs_outbox_mid == []
        pending_count, consumers = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_count == 1
        assert "indexer-dead-1" in consumers

        await asyncio.sleep(_WAIT_PAST_IDLE_SECONDS)
        processed = await indexer_worker.consume_indexing_once(
            session_factory=session_factory,
            redis_client=redis_client,
            spec=spec,
            consumer="indexer-alive-2",
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            block_ms=100,
            reclaim_stale=True,
        )
        assert processed == 1

        async with session_factory() as session:
            run_after = await session.get(Run, run_id)
            assert run_after is not None
            assert RunState(run_after.state) is RunState.RETRIEVING
            assert run_after.repo_snapshot_id is not None
            runs_outbox = list(
                await session.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.topic == TOPIC_RUNS,
                        OutboxEvent.aggregate_id == str(run_id),
                    )
                )
            )
            assert len(runs_outbox) == 1
        pending_after, _ = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_after == 0
    finally:
        await _cleanup(
            session_factory,
            redis_client,
            repo_ids=[repo_id],
            run_ids=[run_id],
            streams=[spec.stream],
        )


# ---------------------------------------------------------------------------
# Drill 2: Real OS subprocess hard-kill (proc.kill()) & XAUTOCLAIM recovery
# ---------------------------------------------------------------------------


def _write_child_indexer_script(
    *,
    child_script: Path,
    ready_marker: Path,
    cache_root: Path,
    stream: str,
    group: str,
) -> None:
    worker_file = Path(__file__).resolve().parents[2] / "workers" / "indexer_worker.py"
    child_script.write_text(
        f"""import asyncio
import importlib.util
from pathlib import Path
from repomedic.core.config import get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.core.redis import create_redis_client
from repomedic.modules.indexing import EMBEDDING_DIMENSIONS, EmbeddingTaskType
from repomedic.modules.runs import WorkerStreamSpec

class _BlockingEmbedder:
    model_name = "block-embed-v1"
    dimensions = EMBEDDING_DIMENSIONS

    async def embed_texts(self, texts, *, task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT):
        _ = (texts, task_type)
        Path({str(ready_marker)!r}).write_text("READY", encoding="utf-8")
        await asyncio.sleep(60)
        return []

async def main() -> None:
    s = get_settings()
    engine = create_db_engine(s.app.database_url)
    redis_client = create_redis_client(s.app.redis_url)
    mod_spec = importlib.util.spec_from_file_location("idx_w_child", {str(worker_file)!r})
    assert mod_spec is not None and mod_spec.loader is not None
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    ws_spec = WorkerStreamSpec(
        worker_name="indexer",
        stream={stream!r},
        group={group!r},
        event_type="worker.indexing_completed",
        max_deliveries=3,
        claim_idle_ms={_CLAIM_IDLE_MS},
    )
    try:
        await mod.consume_indexing_once(
            session_factory=create_session_factory(engine),
            redis_client=redis_client,
            spec=ws_spec,
            consumer="indexer-subprocess-dead",
            cache_root=Path({str(cache_root)!r}),
            embedding_provider=_BlockingEmbedder(),
            block_ms=500,
            reclaim_stale=False,
        )
    finally:
        await redis_client.aclose()
        await engine.dispose()

asyncio.run(main())
""",
        encoding="utf-8",
        newline="\n",
    )


def _spawn_child_indexer(child_script: Path, env: dict[str, str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, str(child_script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


async def test_drill_2_real_subprocess_kill_and_xautoclaim_recovery(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
    tmp_path: Path,
) -> None:
    session_factory, redis_client = live_clients
    indexer_worker = _load_worker_module("indexer_worker.py")
    spec = _unique_spec(
        worker_name="indexer",
        prefix="drill2_subproc",
        event_type="worker.indexing_completed",
    )
    repo_dir = tmp_path / "repo_d2"
    cache_root = tmp_path / "cache_d2"
    ready_marker = tmp_path / "child_ready.marker"
    child_script = tmp_path / "child_indexer_crash.py"
    commit_sha = _create_fixture_repo(repo_dir)
    repo_id, _issue_id, run_id, _outbox_id = await _seed_run(
        session_factory,
        owner="drill-org",
        repo_name=f"d2-{uuid.uuid4().hex[:8]}",
        commit_sha=commit_sha,
        initial_state=RunState.QUEUED,
        enqueue_stream=spec.stream,
        source_url=str(repo_dir),
    )

    _write_child_indexer_script(
        child_script=child_script,
        ready_marker=ready_marker,
        cache_root=cache_root,
        stream=spec.stream,
        group=spec.group,
    )

    proc: subprocess.Popen[bytes] | None = None
    try:
        await ensure_consumer_group(redis_client, spec.stream, spec.group)
        relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        assert (await relay.relay_once()).published == 1

        settings = get_settings()
        child_env = dict(os.environ)
        child_env["DATABASE_URL"] = settings.app.database_url
        child_env["REDIS_URL"] = settings.app.redis_url
        proc = _spawn_child_indexer(child_script, child_env)

        deadline = time.monotonic() + 15.0
        while not ready_marker.exists():
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                raise AssertionError(
                    f"Child exited early ({proc.returncode}): "
                    f"stdout={out.decode(errors='replace')} stderr={err.decode(errors='replace')}"
                )
            if time.monotonic() >= deadline:
                raise AssertionError("Timed out waiting for child worker ready marker")
            await asyncio.sleep(0.05)

        proc.kill()
        exit_code = proc.wait(timeout=10)
        assert exit_code != 0

        async with session_factory() as session:
            run_mid = await session.get(Run, run_id)
            assert run_mid is not None and RunState(run_mid.state) is RunState.INDEXING
        pending_mid, consumers = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_mid == 1
        assert "indexer-subprocess-dead" in consumers

        await asyncio.sleep(_WAIT_PAST_IDLE_SECONDS)
        processed = await indexer_worker.consume_indexing_once(
            session_factory=session_factory,
            redis_client=redis_client,
            spec=spec,
            consumer="indexer-restart-2",
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            block_ms=100,
            reclaim_stale=True,
        )
        assert processed == 1

        async with session_factory() as session:
            run_after = await session.get(Run, run_id)
            assert run_after is not None
            assert RunState(run_after.state) is RunState.RETRIEVING
            assert run_after.repo_snapshot_id is not None
        pending_after, _ = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_after == 0
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        await _cleanup(
            session_factory,
            redis_client,
            repo_ids=[repo_id],
            run_ids=[run_id],
            streams=[spec.stream],
        )


# ---------------------------------------------------------------------------
# Drill 3: Agent mid-DIAGNOSING crash & XAUTOCLAIM recovery with cumulative rollups
# ---------------------------------------------------------------------------


async def test_drill_3_agent_mid_diagnosing_crash_and_cumulative_recovery(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
    tmp_path: Path,
) -> None:
    session_factory, redis_client = live_clients
    agent_worker = _load_worker_module("agent_worker.py")
    spec = _unique_spec(
        worker_name="agent",
        prefix="drill3_agent",
        event_type="worker.agent_job_received",
    )
    repo_dir = tmp_path / "repo_d3"
    cache_root = tmp_path / "cache_d3"
    commit_sha = _create_fixture_repo(repo_dir)
    repo_name = f"d3-{uuid.uuid4().hex[:8]}"
    repo_id = uuid.uuid4()
    issue_id = uuid.uuid4()
    run_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            Repository(
                id=repo_id,
                owner="drill-org",
                name=repo_name,
                default_branch="main",
                installation_id=42,
                protected_paths=[".github/workflows/", "Dockerfile", ".env"],
            )
        )
        await session.flush()
        session.add(
            Issue(
                id=issue_id,
                repository_id=repo_id,
                issue_number=1,
                title="add_numbers subtracts instead of adds",
                body="Fix add_numbers(2, 3) == 5",
                state="OPEN",
                url=f"https://github.com/drill-org/{repo_name}/issues/1",
            )
        )
        await session.commit()

    idx = await index_snapshot(
        session_factory=session_factory,
        repository_id=repo_id,
        commit_sha=commit_sha,
        source_url_or_path=str(repo_dir),
        cache_root=cache_root,
        embedding_provider=HashEmbeddingProvider(),
    )
    async with session_factory() as session:
        session.add(
            Run(
                id=run_id,
                repository_id=repo_id,
                issue_id=issue_id,
                repo_snapshot_id=idx.snapshot_id,
                commit_sha=commit_sha,
                state=RunState.RETRIEVING.value,
                max_steps=20,
                max_tokens=120_000,
                max_cost_usd=Decimal("1.0000"),
            )
        )
        await session.flush()
        await enqueue_outbox_event(
            session,
            topic=spec.stream,
            aggregate_type="run",
            aggregate_id=str(run_id),
            payload={
                "run_id": str(run_id),
                "repository_id": str(repo_id),
                "snapshot_id": str(idx.snapshot_id),
                "commit_sha": commit_sha,
            },
        )
        await session.commit()

    github = FakeGitHubClient()
    github.seed_branch(owner="drill-org", repo=repo_name, branch="main", commit_sha=commit_sha)
    sandbox = _passing_two_stage_sandbox()
    try:
        await ensure_consumer_group(redis_client, spec.stream, spec.group)
        relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        assert (await relay.relay_once()).published == 1

        crashing_llm = _ScriptedLLM(
            [
                _llm_resp(
                    tool_calls=(
                        LLMToolCall(
                            id="tc-read",
                            name="get_file",
                            arguments={
                                "snapshot_id": str(idx.snapshot_id),
                                "commit_sha": commit_sha,
                                "file_path": "calc/math_ops.py",
                                "start_line": 1,
                                "end_line": 20,
                            },
                        ),
                    ),
                    input_tokens=100,
                    output_tokens=20,
                    cost_usd="0.0020",
                ),
                _SimulatedCrashError("Simulated SIGKILL mid-DIAGNOSING"),
            ]
        )
        with pytest.raises(_SimulatedCrashError):
            await agent_worker.consume_agent_once(
                session_factory=session_factory,
                redis_client=redis_client,
                spec=spec,
                consumer="agent-dead-1",
                llm_provider=crashing_llm,
                tool_registry=ToolRegistry(),
                sandbox_adapter=sandbox,
                cache_root=cache_root,
                embedding_provider=HashEmbeddingProvider(),
                guardrail_config=GuardrailConfig(max_steps=20),
                confidence_config=ConfidenceGateConfig(),
                github_client=github,
                block_ms=100,
                reclaim_stale=False,
            )

        async with session_factory() as session:
            run_mid = await session.get(Run, run_id)
            assert run_mid is not None and RunState(run_mid.state) is RunState.DIAGNOSING
            steps_mid = list(
                await session.scalars(
                    select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.step_number)
                )
            )
            assert len(steps_mid) >= 2
            mid_tokens = run_mid.tokens_used
            mid_cost = run_mid.cost_usd
        pending_mid, consumers = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_mid == 1
        assert "agent-dead-1" in consumers

        await asyncio.sleep(_WAIT_PAST_IDLE_SECONDS)
        recovery_llm = _ScriptedLLM(
            [
                _llm_resp(content=_valid_assessment_json(), cost_usd="0.0030"),
                _llm_resp(
                    tool_calls=(
                        LLMToolCall(
                            id="tc-patch",
                            name="apply_patch",
                            arguments={
                                "run_id": str(run_id),
                                "commit_sha": commit_sha,
                                "unified_diff": _FIX_DIFF + _REPRO_TEST_DIFF,
                                "target_files": ["calc/math_ops.py", "tests/test_repro_add.py"],
                                "rationale": "change subtraction to addition",
                            },
                        ),
                    ),
                    cost_usd="0.0040",
                ),
                _llm_resp(content="ready to verify", cost_usd="0.0010"),
            ]
        )
        processed = await agent_worker.consume_agent_once(
            session_factory=session_factory,
            redis_client=redis_client,
            spec=spec,
            consumer="agent-alive-2",
            llm_provider=recovery_llm,
            tool_registry=ToolRegistry(),
            sandbox_adapter=sandbox,
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            guardrail_config=GuardrailConfig(max_steps=20),
            confidence_config=ConfidenceGateConfig(),
            github_client=github,
            block_ms=100,
            reclaim_stale=True,
        )
        assert processed == 1

        async with session_factory() as session:
            run_after = await session.get(Run, run_id)
            assert run_after is not None and RunState(run_after.state) is RunState.PR_CREATED
            steps_after = list(
                await session.scalars(
                    select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.step_number)
                )
            )
            prs = list(
                await session.scalars(select(PullRequest).where(PullRequest.run_id == run_id))
            )

        step_nums = [s.step_number for s in steps_after]
        assert step_nums == list(range(1, len(steps_after) + 1))
        assert run_after.steps_used == len(steps_after)
        assert run_after.tokens_used == sum(s.input_tokens + s.output_tokens for s in steps_after)
        assert run_after.cost_usd == sum((s.cost_usd for s in steps_after), Decimal("0.0000"))
        assert run_after.tokens_used > mid_tokens
        assert run_after.cost_usd > mid_cost
        assert len(prs) == 1
        assert len(github.pull_requests) == 1
        pending_after, _ = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_after == 0
    finally:
        await _cleanup(
            session_factory,
            redis_client,
            repo_ids=[repo_id],
            run_ids=[run_id],
            streams=[spec.stream],
        )


# ---------------------------------------------------------------------------
# Drill 4: Agent crash AFTER GitHub PR creation, BEFORE DB TX 2 commit
# ---------------------------------------------------------------------------


async def test_drill_4_agent_crash_after_github_pr_before_db_commit_zero_duplicates(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
    tmp_path: Path,
) -> None:
    session_factory, redis_client = live_clients
    agent_worker = _load_worker_module("agent_worker.py")
    spec = _unique_spec(
        worker_name="agent",
        prefix="drill4_pr_adopt",
        event_type="worker.agent_job_received",
    )
    repo_dir = tmp_path / "repo_d4"
    cache_root = tmp_path / "cache_d4"
    commit_sha = _create_fixture_repo(repo_dir)
    repo_name = f"d4-{uuid.uuid4().hex[:8]}"
    repo_id = uuid.uuid4()
    issue_id = uuid.uuid4()
    run_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            Repository(
                id=repo_id,
                owner="drill-org",
                name=repo_name,
                default_branch="main",
                installation_id=42,
                protected_paths=[".github/workflows/", "Dockerfile", ".env"],
            )
        )
        await session.flush()
        session.add(
            Issue(
                id=issue_id,
                repository_id=repo_id,
                issue_number=1,
                title="add_numbers bug",
                body="Fix add_numbers",
                state="OPEN",
                url=f"https://github.com/drill-org/{repo_name}/issues/1",
            )
        )
        await session.commit()

    idx = await index_snapshot(
        session_factory=session_factory,
        repository_id=repo_id,
        commit_sha=commit_sha,
        source_url_or_path=str(repo_dir),
        cache_root=cache_root,
        embedding_provider=HashEmbeddingProvider(),
    )
    async with session_factory() as session:
        session.add(
            Run(
                id=run_id,
                repository_id=repo_id,
                issue_id=issue_id,
                repo_snapshot_id=idx.snapshot_id,
                commit_sha=commit_sha,
                state=RunState.RETRIEVING.value,
                max_steps=20,
                max_tokens=120_000,
                max_cost_usd=Decimal("1.0000"),
            )
        )
        await session.flush()
        await enqueue_outbox_event(
            session,
            topic=spec.stream,
            aggregate_type="run",
            aggregate_id=str(run_id),
            payload={"run_id": str(run_id)},
        )
        await session.commit()

    fake_github = FakeGitHubClient()
    fake_github.seed_branch(owner="drill-org", repo=repo_name, branch="main", commit_sha=commit_sha)
    crashing_github: Any = _CrashAfterCreatePRGitHubClient(fake_github)
    sandbox = _passing_two_stage_sandbox()
    try:
        await ensure_consumer_group(redis_client, spec.stream, spec.group)
        relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        assert (await relay.relay_once()).published == 1

        llm = _ScriptedLLM(
            [
                _llm_resp(content=_valid_assessment_json()),
                _llm_resp(
                    tool_calls=(
                        LLMToolCall(
                            id="tc-patch",
                            name="apply_patch",
                            arguments={
                                "run_id": str(run_id),
                                "commit_sha": commit_sha,
                                "unified_diff": _FIX_DIFF + _REPRO_TEST_DIFF,
                                "target_files": ["calc/math_ops.py", "tests/test_repro_add.py"],
                                "rationale": "fix operator",
                            },
                        ),
                    )
                ),
                _llm_resp(content="done patching"),
            ]
        )
        with pytest.raises(_SimulatedCrashError):
            await agent_worker.consume_agent_once(
                session_factory=session_factory,
                redis_client=redis_client,
                spec=spec,
                consumer="agent-dead-1",
                llm_provider=llm,
                tool_registry=ToolRegistry(),
                sandbox_adapter=sandbox,
                cache_root=cache_root,
                embedding_provider=HashEmbeddingProvider(),
                guardrail_config=GuardrailConfig(max_steps=20),
                confidence_config=ConfidenceGateConfig(),
                github_client=crashing_github,
                block_ms=100,
                reclaim_stale=False,
            )

        async with session_factory() as session:
            run_mid = await session.get(Run, run_id)
            assert run_mid is not None and RunState(run_mid.state) is RunState.VERIFYING
            prs_mid = list(
                await session.scalars(select(PullRequest).where(PullRequest.run_id == run_id))
            )
            assert prs_mid == []
            patches_mid = list(await session.scalars(select(Patch).where(Patch.run_id == run_id)))
            assert len(patches_mid) == 1
        assert len(fake_github.pull_requests) == 1
        pending_mid, _ = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_mid == 1

        await asyncio.sleep(_WAIT_PAST_IDLE_SECONDS)
        spy_llm = _ScriptedLLM([])
        spy_sandbox = MockSandboxAdapter()
        processed = await agent_worker.consume_agent_once(
            session_factory=session_factory,
            redis_client=redis_client,
            spec=spec,
            consumer="agent-alive-2",
            llm_provider=spy_llm,
            tool_registry=ToolRegistry(),
            sandbox_adapter=spy_sandbox,
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            guardrail_config=GuardrailConfig(max_steps=20),
            confidence_config=ConfidenceGateConfig(),
            github_client=fake_github,
            block_ms=100,
            reclaim_stale=True,
        )
        assert processed == 1
        assert spy_llm.call_count == 0
        assert spy_sandbox.test_calls == []
        assert spy_sandbox.command_calls == []
        assert len(fake_github.pull_requests) == 1

        async with session_factory() as session:
            run_after = await session.get(Run, run_id)
            assert run_after is not None and RunState(run_after.state) is RunState.PR_CREATED
            prs_after = list(
                await session.scalars(select(PullRequest).where(PullRequest.run_id == run_id))
            )
        assert len(prs_after) == 1
        assert prs_after[0].pr_number == 1
        pending_after, _ = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_after == 0
    finally:
        await _cleanup(
            session_factory,
            redis_client,
            repo_ids=[repo_id],
            run_ids=[run_id],
            streams=[spec.stream],
        )


# ---------------------------------------------------------------------------
# Drill 5: Agent crash AFTER PR_CREATED commit, BEFORE XACK
# ---------------------------------------------------------------------------


async def test_drill_5_agent_crash_after_pr_created_commit_before_xack(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_factory, redis_client = live_clients
    agent_worker = _load_worker_module("agent_worker.py")
    spec = _unique_spec(
        worker_name="agent",
        prefix="drill5_post_commit",
        event_type="worker.agent_job_received",
    )
    repo_dir = tmp_path / "repo_d5"
    cache_root = tmp_path / "cache_d5"
    commit_sha = _create_fixture_repo(repo_dir)
    repo_name = f"d5-{uuid.uuid4().hex[:8]}"
    repo_id = uuid.uuid4()
    issue_id = uuid.uuid4()
    run_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            Repository(
                id=repo_id,
                owner="drill-org",
                name=repo_name,
                default_branch="main",
                installation_id=42,
                protected_paths=[".github/workflows/", "Dockerfile", ".env"],
            )
        )
        await session.flush()
        session.add(
            Issue(
                id=issue_id,
                repository_id=repo_id,
                issue_number=1,
                title="add_numbers bug",
                body="Fix add_numbers",
                state="OPEN",
                url=f"https://github.com/drill-org/{repo_name}/issues/1",
            )
        )
        await session.commit()

    idx = await index_snapshot(
        session_factory=session_factory,
        repository_id=repo_id,
        commit_sha=commit_sha,
        source_url_or_path=str(repo_dir),
        cache_root=cache_root,
        embedding_provider=HashEmbeddingProvider(),
    )
    async with session_factory() as session:
        session.add(
            Run(
                id=run_id,
                repository_id=repo_id,
                issue_id=issue_id,
                repo_snapshot_id=idx.snapshot_id,
                commit_sha=commit_sha,
                state=RunState.RETRIEVING.value,
                max_steps=20,
                max_tokens=120_000,
                max_cost_usd=Decimal("1.0000"),
            )
        )
        await session.flush()
        await enqueue_outbox_event(
            session,
            topic=spec.stream,
            aggregate_type="run",
            aggregate_id=str(run_id),
            payload={"run_id": str(run_id)},
        )
        await session.commit()

    fake_github = FakeGitHubClient()
    fake_github.seed_branch(owner="drill-org", repo=repo_name, branch="main", commit_sha=commit_sha)
    sandbox = _passing_two_stage_sandbox()

    async def _crash_on_ack(*args: Any, **kwargs: Any) -> int:
        _ = (args, kwargs)
        raise _SimulatedCrashError("Simulated SIGKILL before XACK")

    try:
        await ensure_consumer_group(redis_client, spec.stream, spec.group)
        relay = OutboxRelay(session_factory=session_factory, redis_client=redis_client)
        assert (await relay.relay_once()).published == 1

        import repomedic.modules.agent.worker_handler as agent_handler_mod

        monkeypatch.setattr(agent_handler_mod, "ack_message", _crash_on_ack)

        llm = _ScriptedLLM(
            [
                _llm_resp(content=_valid_assessment_json()),
                _llm_resp(
                    tool_calls=(
                        LLMToolCall(
                            id="tc-patch",
                            name="apply_patch",
                            arguments={
                                "run_id": str(run_id),
                                "commit_sha": commit_sha,
                                "unified_diff": _FIX_DIFF + _REPRO_TEST_DIFF,
                                "target_files": ["calc/math_ops.py", "tests/test_repro_add.py"],
                                "rationale": "fix operator",
                            },
                        ),
                    )
                ),
                _llm_resp(content="done"),
            ]
        )
        with pytest.raises(_SimulatedCrashError):
            await agent_worker.consume_agent_once(
                session_factory=session_factory,
                redis_client=redis_client,
                spec=spec,
                consumer="agent-dead-1",
                llm_provider=llm,
                tool_registry=ToolRegistry(),
                sandbox_adapter=sandbox,
                cache_root=cache_root,
                embedding_provider=HashEmbeddingProvider(),
                guardrail_config=GuardrailConfig(max_steps=20),
                confidence_config=ConfidenceGateConfig(),
                github_client=fake_github,
                block_ms=100,
                reclaim_stale=False,
            )

        async with session_factory() as session:
            run_mid = await session.get(Run, run_id)
            assert run_mid is not None and RunState(run_mid.state) is RunState.PR_CREATED
            version_after_commit = run_mid.version
        pending_mid, _ = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_mid == 1

        monkeypatch.setattr(agent_handler_mod, "ack_message", ack_message)
        await asyncio.sleep(_WAIT_PAST_IDLE_SECONDS)

        spy_llm = _ScriptedLLM([])
        spy_sandbox = MockSandboxAdapter()
        processed = await agent_worker.consume_agent_once(
            session_factory=session_factory,
            redis_client=redis_client,
            spec=spec,
            consumer="agent-alive-2",
            llm_provider=spy_llm,
            tool_registry=ToolRegistry(),
            sandbox_adapter=spy_sandbox,
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            guardrail_config=GuardrailConfig(max_steps=20),
            confidence_config=ConfidenceGateConfig(),
            github_client=fake_github,
            block_ms=100,
            reclaim_stale=True,
        )
        assert processed == 1
        assert spy_llm.call_count == 0
        assert spy_sandbox.test_calls == []
        assert len(fake_github.pull_requests) == 1

        async with session_factory() as session:
            run_after = await session.get(Run, run_id)
            assert run_after is not None
            assert RunState(run_after.state) is RunState.PR_CREATED
            assert run_after.version == version_after_commit
            prs_after = list(
                await session.scalars(select(PullRequest).where(PullRequest.run_id == run_id))
            )
        assert len(prs_after) == 1
        pending_after, _ = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_after == 0
    finally:
        await _cleanup(
            session_factory,
            redis_client,
            repo_ids=[repo_id],
            run_ids=[run_id],
            streams=[spec.stream],
        )


# ---------------------------------------------------------------------------
# Drill 6: OutboxRelay crash recovery (lease expiry & post-XADD duplicate)
# ---------------------------------------------------------------------------


async def test_drill_6_outbox_relay_lease_expiry_and_duplicate_xadd_idempotency(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
    tmp_path: Path,
) -> None:
    session_factory, redis_client = live_clients
    indexer_worker = _load_worker_module("indexer_worker.py")
    spec = _unique_spec(
        worker_name="indexer",
        prefix="drill6_outbox",
        event_type="worker.indexing_completed",
    )
    repo_dir = tmp_path / "repo_d6"
    cache_root = tmp_path / "cache_d6"
    commit_sha = _create_fixture_repo(repo_dir)
    repo_id, _issue_id, run_id, outbox_id = await _seed_run(
        session_factory,
        owner="drill-org",
        repo_name=f"d6-{uuid.uuid4().hex[:8]}",
        commit_sha=commit_sha,
        initial_state=RunState.QUEUED,
        enqueue_stream=spec.stream,
        source_url=str(repo_dir),
    )
    assert outbox_id is not None

    try:
        await ensure_consumer_group(redis_client, spec.stream, spec.group)

        # Part A: lease acquired, crash BEFORE XADD -> lease expires -> Relay 2 publishes.
        async def _crash_before_xadd(stream: str, fields: Any) -> str:
            _ = (stream, fields)
            raise _SimulatedCrashError("Crash before XADD")

        relay_a1 = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            publisher=_crash_before_xadd,
            lease_seconds=1,
        )
        with pytest.raises(_SimulatedCrashError):
            await relay_a1.relay_once()

        async with session_factory() as session:
            ev_mid = await session.get(OutboxEvent, outbox_id)
            assert ev_mid is not None
            assert ev_mid.published_at is None
            assert ev_mid.attempts == 1

        await asyncio.sleep(1.15)

        # Part B: Relay 2 publishes via XADD then crashes BEFORE _finalize_batch,
        # causing Relay 3 to publish a duplicate entry for the same OutboxEvent.
        async def _xadd_then_crash(stream: str, fields: Any) -> str:
            msg_id = await publish_stream_message(redis_client, stream, fields)
            assert msg_id
            raise _SimulatedCrashError("Crash after XADD before finalize")

        relay_b1 = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            publisher=_xadd_then_crash,
            lease_seconds=1,
        )
        with pytest.raises(_SimulatedCrashError):
            await relay_b1.relay_once()

        async with session_factory() as session:
            ev_after_b1 = await session.get(OutboxEvent, outbox_id)
            assert ev_after_b1 is not None
            assert ev_after_b1.published_at is None
            assert ev_after_b1.attempts == 2

        await asyncio.sleep(1.15)
        relay_b2 = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            lease_seconds=1,
        )
        res = await relay_b2.relay_once()
        assert res.published == 1
        assert await redis_client.xlen(spec.stream) == 2

        async with session_factory() as session:
            ev_final = await session.get(OutboxEvent, outbox_id)
            assert ev_final is not None
            assert ev_final.published_at is not None
            assert ev_final.attempts == 3

        # Worker consumes both duplicate messages; second skips idempotently and XACKs.
        processed = await indexer_worker.consume_indexing_once(
            session_factory=session_factory,
            redis_client=redis_client,
            spec=spec,
            consumer="indexer-dup-ok",
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
            count=10,
            block_ms=100,
            reclaim_stale=True,
        )
        assert processed == 2
        pending_after, _ = await _pending_info(redis_client, spec.stream, spec.group)
        assert pending_after == 0

        async with session_factory() as session:
            snap_count = int(
                (
                    await session.execute(
                        select(func.count(RepoSnapshot.id)).where(
                            RepoSnapshot.repository_id == repo_id,
                            RepoSnapshot.commit_sha == commit_sha,
                        )
                    )
                ).scalar_one()
            )
            runs_outbox_count = int(
                (
                    await session.execute(
                        select(func.count(OutboxEvent.id)).where(
                            OutboxEvent.topic == TOPIC_RUNS,
                            OutboxEvent.aggregate_id == str(run_id),
                        )
                    )
                ).scalar_one()
            )
            run_final = await session.get(Run, run_id)
        assert snap_count == 1
        assert runs_outbox_count == 1
        assert run_final is not None and RunState(run_final.state) is RunState.RETRIEVING
    finally:
        await _cleanup(
            session_factory,
            redis_client,
            repo_ids=[repo_id],
            run_ids=[run_id],
            streams=[spec.stream],
        )
