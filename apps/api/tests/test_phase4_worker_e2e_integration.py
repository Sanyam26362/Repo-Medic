"""End-to-end Phase 4 integration tests: Outbox -> Redis -> agent_worker -> real Docker sandbox."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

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
    TOPIC_RUNS,
    dlq_stream_name,
    ensure_consumer_group,
    read_group_messages,
)
from repomedic.modules.agent import (
    FakeLLMProvider,
    LLMResponse,
    LLMToolCall,
    LLMUsage,
    ToolRegistry,
)
from repomedic.modules.indexing import HashEmbeddingProvider, index_snapshot
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import OutboxEvent, Patch, Run, RunState
from repomedic.modules.runs.outbox import OutboxRelay, enqueue_outbox_event
from repomedic.modules.runs.worker_consumer import WorkerStreamSpec
from repomedic.modules.sandbox import SANDBOX_RUN_ID_LABEL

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

_REGRESSING_PATCH_DIFF = (
    "--- a/pkg/calc.py\n"
    "+++ b/pkg/calc.py\n"
    "@@ -4,6 +4,6 @@\n"
    " def add(a: int, b: int) -> int:\n"
    "-    return a - b\n"
    "+    return a + b\n"
    " \n"
    " \n"
    " def multiply(a: int, b: int) -> int:\n"
    "-    return a * b\n"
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

_FIX_MULTIPLY_DIFF = (
    "--- a/pkg/calc.py\n"
    "+++ b/pkg/calc.py\n"
    "@@ -8,2 +8,2 @@\n"
    " def multiply(a: int, b: int) -> int:\n"
    "-    return a + b\n"
    "+    return a * b\n"
)


def _load_agent_worker_module() -> Any:
    worker_path = Path(__file__).resolve().parents[2] / "workers" / "agent_worker.py"
    mod_name = f"repomedic_agent_worker_e2e_{uuid.uuid4().hex[:8]}"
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
                    "rationale": "Uses subtraction instead of addition.",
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


async def _seed_indexed_run(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str, Path]:
    repo_dir = tmp_path / f"repo-{uuid.uuid4().hex[:6]}"
    cache_root = tmp_path / f"cache-{uuid.uuid4().hex[:6]}"
    commit_sha = _create_fixture_repo(repo_dir)
    suffix = uuid.uuid4().hex[:8]

    async with session_factory() as session:
        repo = Repository(owner="repomedic-p4e2e", name=f"repo-{suffix}")
        session.add(repo)
        await session.flush()

        issue = Issue(
            repository_id=repo.id,
            issue_number=1,
            title="add returns wrong value",
            body="add(2, 3) returns -1 instead of 5.",
            url=f"https://github.com/repomedic-p4e2e/repo-{suffix}/issues/1",
        )
        session.add(issue)
        await session.commit()
        repo_id = repo.id
        issue_id = issue.id

    indexed = await index_snapshot(
        session_factory=session_factory,
        repository_id=repo_id,
        commit_sha=commit_sha,
        source_url_or_path=str(repo_dir),
        cache_root=cache_root,
        embedding_provider=HashEmbeddingProvider(),
    )

    async with session_factory() as session:
        run = Run(
            repository_id=repo_id,
            issue_id=issue_id,
            repo_snapshot_id=indexed.snapshot_id,
            commit_sha=commit_sha,
            state=RunState.RETRIEVING.value,
            max_steps=30,
            max_tokens=120_000,
            max_cost_usd=Decimal("1.0000"),
        )
        session.add(run)
        await session.commit()
        run_id = run.id

    return repo_id, run_id, indexed.snapshot_id, commit_sha, cache_root


async def _cleanup(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
    repo_ids: Sequence[uuid.UUID],
    outbox_ids: Sequence[int],
    stream: str,
) -> None:
    async with session_factory() as session:
        if outbox_ids:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.id.in_(list(outbox_ids))))
        if repo_ids:
            await session.execute(delete(Repository).where(Repository.id.in_(list(repo_ids))))
        await session.commit()
    await redis_client.delete(stream, dlq_stream_name(stream))


async def test_e2e_outbox_redis_worker_docker_happy_path_and_idempotency(
    db_engine: AsyncEngine,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    worker_mod = _load_agent_worker_module()
    session_factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    repo_id, run_id, snap_id, commit_sha, cache_root = await _seed_indexed_run(
        session_factory,
        tmp_path,
    )
    snapshot_root = cache_root / str(repo_id) / commit_sha
    original_calc = (snapshot_root / "pkg" / "calc.py").read_text(encoding="utf-8")

    stream = f"{TOPIC_RUNS}.p4e2e-{uuid.uuid4().hex[:8]}"
    group = f"agent-p4e2e-{uuid.uuid4().hex[:8]}"
    spec = WorkerStreamSpec(
        worker_name="agent",
        stream=stream,
        group=group,
        event_type="worker.agent_job_received",
        max_deliveries=1,
    )
    outbox_ids: list[int] = []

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

    try:
        async with session_factory() as session:
            ev = await enqueue_outbox_event(
                session,
                topic=stream,
                aggregate_type="run",
                aggregate_id=str(run_id),
                payload={
                    "run_id": str(run_id),
                    "repository_id": str(repo_id),
                    "snapshot_id": str(snap_id),
                    "commit_sha": commit_sha,
                },
            )
            await session.commit()
            outbox_ids.append(ev.id)

        relay = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            batch_size=10,
        )
        assert (await relay.relay_once()).published >= 1

        await ensure_consumer_group(redis_client, stream, group)
        msgs = await read_group_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="c-e2e-1",
            count=5,
            block_ms=100,
        )
        assert len(msgs) == 1

        # sandbox_adapter intentionally omitted so agent_worker uses real DockerSandboxAdapter!
        processed = await worker_mod.process_message(
            session_factory,
            redis_client,
            msgs[0],
            consumer="c-e2e-1",
            spec=spec,
            llm_provider=llm,
            tool_registry=ToolRegistry(),
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
        )
        assert processed is True

        pending = await redis_client.xpending(stream, group)
        assert int(pending["pending"]) == 0

        async with session_factory() as session:
            run_row = await session.get(Run, run_id)
            assert run_row is not None
            assert run_row.state == RunState.VERIFYING.value

            patches = list(
                (
                    await session.scalars(
                        select(Patch)
                        .where(Patch.run_id == run_id)
                        .order_by(Patch.created_at.asc())
                    )
                ).all()
            )
            assert len(patches) == 1
            patch = patches[0]
            assert patch.static_valid is True
            assert patch.fail_to_pass_passed is True
            assert patch.pass_to_pass_passed is True
            assert patch.verification_logs is not None
            assert patch.verification_logs["schema_version"] == 1
            assert patch.verification_logs["overall_passed"] is True
            repro_base = patch.verification_logs["repro_base"]
            repro_patched = patch.verification_logs["repro_patched"]
            regression = patch.verification_logs["regression"]
            assert isinstance(repro_base, dict) and repro_base["failed"] == 1
            assert isinstance(repro_patched, dict) and repro_patched["passed"] == 1
            assert isinstance(regression, dict) and regression["passed"] == 2

        # Snapshot root remains strictly unmutated.
        assert (snapshot_root / "pkg" / "calc.py").read_text(encoding="utf-8") == original_calc
        assert not (snapshot_root / "tests" / "test_repro_add.py").exists()

        # Redelivery is idempotent and makes zero extra LLM calls.
        calls_before = len(llm.requests)
        assert await worker_mod.process_message(
            session_factory,
            redis_client,
            msgs[0],
            consumer="c-e2e-1",
            spec=spec,
            llm_provider=llm,
            tool_registry=ToolRegistry(),
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
        )
        assert len(llm.requests) == calls_before
        assert _list_run_containers(run_id) == []
    finally:
        await _cleanup(session_factory, redis_client, [repo_id], outbox_ids, stream)


async def test_e2e_real_docker_regression_retry_self_corrects(
    db_engine: AsyncEngine,
    redis_client: Redis,
    tmp_path: Path,
) -> None:
    worker_mod = _load_agent_worker_module()
    session_factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    repo_id, run_id, snap_id, commit_sha, cache_root = await _seed_indexed_run(
        session_factory,
        tmp_path,
    )

    stream = f"{TOPIC_RUNS}.p4retry-{uuid.uuid4().hex[:8]}"
    group = f"agent-p4retry-{uuid.uuid4().hex[:8]}"
    spec = WorkerStreamSpec(
        worker_name="agent",
        stream=stream,
        group=group,
        event_type="worker.agent_job_received",
        max_deliveries=1,
    )
    outbox_ids: list[int] = []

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
            # Attempt 1: fixes add + adds repro test, but breaks multiply (regression).
            _llm_resp(
                tool_calls=(
                    LLMToolCall(
                        id="p1",
                        name="apply_patch",
                        arguments={
                            "run_id": str(run_id),
                            "commit_sha": commit_sha,
                            "unified_diff": _REGRESSING_PATCH_DIFF,
                            "target_files": ["pkg/calc.py", "tests/test_repro_add.py"],
                            "rationale": "Attempt 1 patch (accidentally breaks multiply).",
                        },
                    ),
                )
            ),
            _llm_resp(content="Attempt 1 applied."),
            # Attempt 2 after real Docker regression feedback: re-diagnose & fix multiply.
            _llm_resp(content=_assessment_json()),
            _llm_resp(
                tool_calls=(
                    LLMToolCall(
                        id="p2",
                        name="apply_patch",
                        arguments={
                            "run_id": str(run_id),
                            "commit_sha": commit_sha,
                            "unified_diff": _FIX_MULTIPLY_DIFF,
                            "target_files": ["pkg/calc.py"],
                            "rationale": "Restore multiply implementation to fix regression.",
                        },
                    ),
                )
            ),
            _llm_resp(content="Attempt 2 applied."),
        ]
    )

    try:
        async with session_factory() as session:
            ev = await enqueue_outbox_event(
                session,
                topic=stream,
                aggregate_type="run",
                aggregate_id=str(run_id),
                payload={
                    "run_id": str(run_id),
                    "repository_id": str(repo_id),
                    "snapshot_id": str(snap_id),
                    "commit_sha": commit_sha,
                },
            )
            await session.commit()
            outbox_ids.append(ev.id)

        relay = OutboxRelay(
            session_factory=session_factory,
            redis_client=redis_client,
            batch_size=10,
        )
        assert (await relay.relay_once()).published >= 1

        await ensure_consumer_group(redis_client, stream, group)
        msgs = await read_group_messages(
            redis_client,
            stream=stream,
            group=group,
            consumer="c-retry-1",
            count=5,
            block_ms=100,
        )
        assert len(msgs) == 1

        processed = await worker_mod.process_message(
            session_factory,
            redis_client,
            msgs[0],
            consumer="c-retry-1",
            spec=spec,
            llm_provider=llm,
            tool_registry=ToolRegistry(),
            cache_root=cache_root,
            embedding_provider=HashEmbeddingProvider(),
        )
        assert processed is True

        # Ensure verification feedback was delivered wrapped in <untrusted_data>.
        retry_prompt_messages = [
            msg
            for req in llm.requests
            for msg in req.messages
            if '<untrusted_data source="verification_feedback">' in msg.content
        ]
        assert len(retry_prompt_messages) >= 1

        async with session_factory() as session:
            run_row = await session.get(Run, run_id)
            assert run_row is not None
            assert run_row.state == RunState.VERIFYING.value

            patches = list(
                (
                    await session.scalars(
                        select(Patch)
                        .where(Patch.run_id == run_id)
                        .order_by(Patch.created_at.asc())
                    )
                ).all()
            )
            assert len(patches) == 2
            assert patches[0].fail_to_pass_passed is True
            assert patches[0].pass_to_pass_passed is False
            assert patches[1].fail_to_pass_passed is True
            assert patches[1].pass_to_pass_passed is True
            assert patches[1].verification_logs is not None
            assert patches[1].verification_logs["overall_passed"] is True

        assert _list_run_containers(run_id) == []
    finally:
        await _cleanup(session_factory, redis_client, [repo_id], outbox_ids, stream)
