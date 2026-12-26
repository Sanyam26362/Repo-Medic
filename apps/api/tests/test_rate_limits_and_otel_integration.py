"""Live Redis 7 rate-limit, SSE concurrency cap, and E2E OTel span integration tests."""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repomedic.core.config import AppSettings, SandboxSettings, Settings, get_settings
from repomedic.core.rate_limit import FixedWindowRateLimiter, SSEConnectionLimiter
from repomedic.core.redis import create_redis_client
from repomedic.main import create_app
from repomedic.modules.agent import (
    AgentOrchestrator,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMUsage,
    ToolDefinition,
    ToolRegistry,
)
from repomedic.modules.github import FakeGitHubClient, create_pr_for_verified_run
from repomedic.modules.indexing import HashEmbeddingProvider, index_snapshot
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs import OutboxEvent, Run, RunState
from repomedic.modules.sandbox import DockerSandboxAdapter

pytestmark = pytest.mark.integration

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
    _git(repo_dir, "config", "user.name", "RepoMedic OTel")
    _git(repo_dir, "config", "user.email", "otel@repomedic.local")
    _git(repo_dir, "config", "core.autocrlf", "false")

    pkg = repo_dir / "calc"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (pkg / "math_ops.py").write_text(_BUGGY_SOURCE, encoding="utf-8", newline="\n")
    tests_dir = repo_dir / "tests"
    tests_dir.mkdir()
    (tests_dir / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (tests_dir / "test_smoke.py").write_text(_EXISTING_TEST, encoding="utf-8", newline="\n")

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
        model="fake-otel-v1",
        content=content,
        tool_calls=tool_calls,
        usage=LLMUsage(
            input_tokens=100,
            output_tokens=20,
            total_tokens=120,
            cost_usd=Decimal("0.0010"),
        ),
        latency_ms=5,
        finish_reason="tool_calls" if tool_calls else "stop",
    )


class _ScriptedLLM:
    provider_name = "fake"
    model_name = "fake-otel-v1"

    def __init__(self, responses: Sequence[LLMResponse]) -> None:
        self._responses = list(responses)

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
        return self._responses.pop(0)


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


async def test_live_redis_lua_fixed_window_rate_limiter_and_ttl(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
) -> None:
    _sf, redis_client = live_clients
    prefix = f"ratelimit_test_{uuid.uuid4().hex[:8]}"
    bucket = "webhook:127.0.0.1"
    full_key = f"{prefix}:{bucket}"
    limiter = FixedWindowRateLimiter(redis_client=redis_client, key_prefix=prefix)
    try:
        d1 = await limiter.check(bucket, limit=2, window_seconds=30)
        d2 = await limiter.check(bucket, limit=2, window_seconds=30)
        d3 = await limiter.check(bucket, limit=2, window_seconds=30)
        assert d1.allowed is True and d1.remaining == 1
        assert d2.allowed is True and d2.remaining == 0
        assert d3.allowed is False and 1 <= d3.retry_after_seconds <= 30

        pttl = await redis_client.pttl(full_key)
        assert pttl > 0
    finally:
        await redis_client.delete(full_key)


async def test_live_sse_concurrency_cap_and_slot_release(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
) -> None:
    session_factory, redis_client = live_clients
    repo_id = uuid.uuid4()
    issue_id = uuid.uuid4()
    run_id = uuid.uuid4()
    commit_sha = "e" * 40
    async with session_factory() as session:
        session.add(
            Repository(
                id=repo_id,
                owner="sse-cap-org",
                name=f"repo-{uuid.uuid4().hex[:8]}",
                default_branch="main",
            )
        )
        await session.flush()
        session.add(
            Issue(
                id=issue_id,
                repository_id=repo_id,
                issue_number=1,
                title="SSE cap test",
                body="body",
                state="OPEN",
                url="https://github.com/sse-cap-org/repo/issues/1",
            )
        )
        await session.flush()
        session.add(
            Run(
                id=run_id,
                repository_id=repo_id,
                issue_id=issue_id,
                commit_sha=commit_sha,
                state=RunState.PR_CREATED.value,
            )
        )
        await session.commit()

    sse_limiter = SSEConnectionLimiter(max_per_run=1, max_total=10)
    settings = Settings(app=AppSettings(app_env="test", max_sse_connections_per_run=1))
    app = create_app(settings, sse_limiter=sse_limiter)
    app.state.session_factory = session_factory
    app.state.redis_client = redis_client

    try:
        transport = ASGITransport(app=app)
        assert await sse_limiter.acquire(run_id) is True
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp_429 = await client.get(f"/api/runs/{run_id}/events/stream")
        assert resp_429.status_code == 429

        await sse_limiter.release(run_id)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp_ok = await client.get(
                f"/api/runs/{run_id}/events/stream",
                params={"close_on_terminal": "true"},
            )
        assert resp_ok.status_code == 200
        assert sse_limiter.active_total == 0
        assert sse_limiter.active_for_run(run_id) == 0
    finally:
        async with session_factory() as session:
            await session.execute(delete(Repository).where(Repository.id == repo_id))
            await session.commit()


async def test_live_e2e_otel_spans_across_index_agent_sandbox_and_pr(
    live_clients: tuple[async_sessionmaker[AsyncSession], Redis],
    tmp_path: Path,
) -> None:
    session_factory, redis_client = live_clients
    repo_dir = tmp_path / "repo_otel"
    cache_root = tmp_path / "cache_otel"
    commit_sha = _create_fixture_repo(repo_dir)
    repo_name = f"otel-{uuid.uuid4().hex[:8]}"
    repo_id = uuid.uuid4()
    issue_id = uuid.uuid4()
    run_id = uuid.uuid4()

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    async with session_factory() as session:
        session.add(
            Repository(
                id=repo_id,
                owner="otel-org",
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
                body="add_numbers(2, 3) returns -1 instead of 5.",
                state="OPEN",
                url=f"https://github.com/otel-org/{repo_name}/issues/1",
            )
        )
        await session.commit()

    sandbox = DockerSandboxAdapter(settings=SandboxSettings(timeout_seconds=30))
    github = FakeGitHubClient()
    github.seed_branch(owner="otel-org", repo=repo_name, branch="main", commit_sha=commit_sha)
    try:
        with (
            patch(
                "repomedic.modules.indexing.indexer.tracer",
                new=provider.get_tracer("repomedic.indexing"),
            ),
            patch(
                "repomedic.modules.agent.orchestrator.tracer",
                new=provider.get_tracer("repomedic.agent.orchestrator"),
            ),
            patch(
                "repomedic.modules.sandbox.docker_runner._tracer",
                new=provider.get_tracer("repomedic.sandbox"),
            ),
            patch(
                "repomedic.modules.github.pr_service.tracer",
                new=provider.get_tracer("repomedic.github.pr_service"),
            ),
        ):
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
                    )
                )
                await session.commit()

            assessment = json.dumps(
                {
                    "root_cause": "add_numbers subtracts instead of adding",
                    "evidence_refs": [
                        {
                            "file_path": "calc/math_ops.py",
                            "start_line": 4,
                            "end_line": 6,
                            "symbol_name": "add_numbers",
                            "rationale": "returns a - b",
                        }
                    ],
                    "affected_files": ["calc/math_ops.py"],
                    "confidence_score": 0.92,
                    "reproduction_plan": "Assert add_numbers(2, 3) == 5",
                }
            )
            llm = _ScriptedLLM(
                [
                    _llm_resp(content=assessment),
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
                    _llm_resp(content="ready"),
                ]
            )
            orchestrator = AgentOrchestrator(
                session_factory=session_factory,
                llm_provider=llm,
                tool_registry=ToolRegistry(),
                sandbox_adapter=sandbox,
                cache_root=cache_root,
                embedding_provider=HashEmbeddingProvider(),
                redis_client=redis_client,
            )
            orch_res = await orchestrator.run(run_id)
            assert orch_res.ready_for_pr is True

            pr_res = await create_pr_for_verified_run(
                session_factory=session_factory,
                github_client=github,
                run_id=run_id,
                snapshot_root=cache_root / str(repo_id) / commit_sha,
                redis_client=redis_client,
            )
            assert pr_res.pr_number == 1

        spans = exporter.get_finished_spans()
        names = {s.name for s in spans}
        assert {
            "indexing.index_snapshot",
            "agent.orchestrator.run",
            "agent.tool.execute",
            "sandbox.docker.execute",
            "github.create_pr",
        }.issubset(names)

        for span in spans:
            attrs = span.attributes or {}
            if span.name in (
                "agent.orchestrator.run",
                "sandbox.docker.execute",
                "github.create_pr",
            ):
                assert attrs.get("run_id") == str(run_id)
            for key in attrs:
                lowered = key.lower()
                assert "secret" not in lowered
                assert lowered == "tokens_used" or "token" not in lowered
                assert "api_key" not in lowered
                assert "password" not in lowered
    finally:
        sandbox.close()
        provider.shutdown()
        async with session_factory() as session:
            await session.execute(
                delete(OutboxEvent).where(OutboxEvent.aggregate_id == str(run_id))
            )
            await session.execute(delete(Repository).where(Repository.id == repo_id))
            await session.commit()
