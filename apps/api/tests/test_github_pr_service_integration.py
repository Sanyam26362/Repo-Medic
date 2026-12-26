"""Live PostgreSQL 16 integration tests for idempotent evidence-backed PR creation."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repomedic.core.config import get_settings
from repomedic.modules.agent.confidence import (
    ConfidenceGateDecision,
    EvidenceRef,
    RootCauseAssessment,
)
from repomedic.modules.agent.framing import wrap_untrusted_data
from repomedic.modules.agent.patching import compute_diff_sha256
from repomedic.modules.github import (
    FakeGitHubClient,
    GitHubBranchRef,
    GitHubCheckRun,
    GitHubCommit,
    GitHubPullRequest,
    GitHubTreeEntry,
    InstallationToken,
    PRPreconditionError,
    build_branch_name,
    create_pr_for_verified_run,
    prepare_patch_changes,
    publish_patch_branch,
)
from repomedic.modules.github.models import PullRequest, PullRequestStatus
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository
from repomedic.modules.runs.models import Patch, Run, RunEvent, RunState
from repomedic.modules.runs.service import transition_run_state
from repomedic.modules.sandbox.verifier import (
    StageVerificationArtifact,
    StaticDiffValidationReport,
    VerificationReport,
)

pytestmark = pytest.mark.integration

_BASE_SHA = "c" * 40
_OTHER_SHA = "d" * 40

_VALID_DIFF = (
    "--- a/calc/math_ops.py\n"
    "+++ b/calc/math_ops.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def add(a: int, b: int) -> int:\n"
    "-    return a - b\n"
    "+    return a + b\n"
    "--- /dev/null\n"
    "+++ b/tests/test_math_ops.py\n"
    "@@ -0,0 +1,4 @@\n"
    "+from calc.math_ops import add\n"
    "+\n"
    "+def test_add() -> None:\n"
    "+    assert add(2, 3) == 5\n"
)


class _SpyGitHubClient:
    """Wrapper counting every GitHubClient call while delegating to FakeGitHubClient."""

    def __init__(
        self,
        inner: FakeGitHubClient,
        *,
        on_create_pull_request: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._inner = inner
        self._on_create_pull_request = on_create_pull_request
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
        if self._on_create_pull_request is not None:
            await self._on_create_pull_request()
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


def _write_snapshot(snap: Path) -> None:
    (snap / "calc").mkdir(parents=True, exist_ok=True)
    (snap / "calc" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
        newline="\n",
    )


def _make_verified_report(
    *,
    commit_sha: str = _BASE_SHA,
    diff_sha256: str,
    files_changed: list[str] | None = None,
    overall_passed: bool = True,
) -> dict[str, object]:
    files = files_changed or ["calc/math_ops.py", "tests/test_math_ops.py"]
    report = VerificationReport(
        commit_sha=commit_sha,
        static_validation=StaticDiffValidationReport(
            valid=True,
            files_changed=files,
            additions=5,
            deletions=1,
            diff_bytes=len(_VALID_DIFF.encode("utf-8")),
            protected_violations=[],
            errors=[],
            diff_sha256=diff_sha256,
        ),
        repro_base=StageVerificationArtifact(
            stage="repro_base",
            executed=True,
            exit_code=1,
            passed=0,
            failed=1,
            errors=0,
            duration_ms=100,
            test_paths=["tests/test_math_ops.py"],
            stdout_tail=wrap_untrusted_data("1 failed", source="run_tests:repro_base:stdout"),
            stderr_tail=wrap_untrusted_data("", source="run_tests:repro_base:stderr"),
            passed_stage=True,
            verdict_reason="repro_base reproduced failure (1 failed, 0 errors)",
        ),
        repro_patched=StageVerificationArtifact(
            stage="repro_patched",
            executed=True,
            exit_code=0,
            passed=1,
            failed=0,
            errors=0,
            duration_ms=90,
            test_paths=["tests/test_math_ops.py"],
            stdout_tail=wrap_untrusted_data("1 passed", source="run_tests:repro_patched:stdout"),
            stderr_tail=wrap_untrusted_data("", source="run_tests:repro_patched:stderr"),
            passed_stage=True,
            verdict_reason="repro_patched passed (1 passed, 0 failed, 0 errors)",
        ),
        regression=StageVerificationArtifact(
            stage="regression",
            executed=True,
            exit_code=0,
            passed=8,
            failed=0,
            errors=0,
            duration_ms=250,
            test_paths=[],
            stdout_tail=wrap_untrusted_data("8 passed", source="run_tests:regression:stdout"),
            stderr_tail=wrap_untrusted_data("", source="run_tests:regression:stderr"),
            passed_stage=True,
            verdict_reason="regression passed (8 passed, 0 failed, 0 errors)",
        ),
        fail_to_pass_passed=overall_passed,
        pass_to_pass_passed=overall_passed,
        overall_passed=overall_passed,
        summary_reasons=["Two-stage verification passed" if overall_passed else "failed"],
    )
    return report.to_verification_logs_payload()


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = create_async_engine(
        get_settings().app.database_url,
        pool_pre_ping=True,
        future=True,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed_verified_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    installation_id: int | None = 12345,
    run_state: RunState = RunState.VERIFYING,
    static_valid: bool = True,
    fail_to_pass_passed: bool | None = True,
    pass_to_pass_passed: bool | None = True,
    unified_diff: str = _VALID_DIFF,
    files_changed: list[str] | None = None,
    report_commit_sha: str = _BASE_SHA,
    report_overall_passed: bool = True,
) -> tuple[uuid.UUID, str, uuid.UUID, uuid.UUID]:
    suffix = uuid.uuid4().hex[:8]
    owner = "repomedic-pr"
    repo_name = f"repo-{suffix}"
    diff_sha = compute_diff_sha256(unified_diff)
    effective_files = files_changed or ["calc/math_ops.py", "tests/test_math_ops.py"]

    async with factory() as session:
        repo = Repository(
            owner=owner,
            name=repo_name,
            default_branch="main",
            installation_id=installation_id,
        )
        session.add(repo)
        await session.flush()

        issue = Issue(
            repository_id=repo.id,
            issue_number=17,
            title="add() subtracts instead of adding",
            body="Repro: add(2, 3) returns -1 instead of 5",
            url=f"https://github.com/{owner}/{repo_name}/issues/17",
        )
        session.add(issue)
        await session.flush()

        decision = ConfidenceGateDecision(
            passed=True,
            target_state=RunState.PATCHING,
            assessment=RootCauseAssessment(
                root_cause="Wrong operator in add()",
                evidence_refs=[
                    EvidenceRef(
                        file_path="calc/math_ops.py",
                        start_line=1,
                        end_line=2,
                        symbol_name="add",
                        rationale="returns a - b instead of a + b",
                    )
                ],
                affected_files=["calc/math_ops.py"],
                confidence_score=0.91,
                reproduction_plan="Run pytest tests/test_math_ops.py",
            ),
            rejection_reasons=(),
        )
        run = Run(
            repository_id=repo.id,
            issue_id=issue.id,
            commit_sha=_BASE_SHA,
            state=run_state.value,
            steps_used=5,
            tokens_used=8400,
            cost_usd=Decimal("0.0210"),
            confidence_payload=decision.to_run_confidence_payload(),
        )
        session.add(run)
        await session.flush()

        patch = Patch(
            run_id=run.id,
            commit_sha=_BASE_SHA,
            unified_diff=unified_diff,
            diff_sha256=diff_sha,
            files_changed=effective_files,
            static_valid=static_valid,
            fail_to_pass_passed=fail_to_pass_passed,
            pass_to_pass_passed=pass_to_pass_passed,
            verification_logs=_make_verified_report(
                commit_sha=report_commit_sha,
                diff_sha256=diff_sha,
                files_changed=effective_files,
                overall_passed=report_overall_passed,
            ),
        )
        session.add(patch)
        await session.commit()
        return repo.id, repo_name, run.id, patch.id


async def _cleanup_repo(factory: async_sessionmaker[AsyncSession], repo_id: uuid.UUID) -> None:
    async with factory() as session:
        await session.execute(delete(Repository).where(Repository.id == repo_id))
        await session.commit()


async def test_happy_path_and_idempotent_rerun(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    snap = tmp_path / "snapshot"
    _write_snapshot(snap)
    before_src = (snap / "calc" / "math_ops.py").read_text(encoding="utf-8")

    repo_id, repo_name, run_id, patch_id = await _seed_verified_run(session_factory)
    fake = FakeGitHubClient()
    fake.seed_branch(owner="repomedic-pr", repo=repo_name, branch="main", commit_sha=_BASE_SHA)
    spy = _SpyGitHubClient(fake)

    try:
        result = await create_pr_for_verified_run(
            session_factory=session_factory,
            github_client=spy,
            run_id=run_id,
            snapshot_root=snap,
        )
        assert result.dry_run is False
        assert result.reused_existing is False
        assert result.patch_id == patch_id
        assert result.pr_number == 1
        assert result.pr_url == f"https://github.com/repomedic-pr/{repo_name}/pull/1"
        assert result.branch_name == build_branch_name(17, run_id)
        assert result.commit_sha == _BASE_SHA
        assert result.head_sha is not None
        assert "Fixes #17" in result.pr_body
        assert _BASE_SHA in result.pr_body
        assert "`0.91`" in result.pr_body
        assert "Wrong operator in add()" in result.pr_body
        assert "returns a - b instead of a + b" in result.pr_body
        assert "calc/math_ops.py" in result.pr_body
        assert "Run pytest tests/test_math_ops.py" in result.pr_body
        assert (snap / "calc" / "math_ops.py").read_text(encoding="utf-8") == before_src
        assert not (snap / "tests" / "test_math_ops.py").exists()

        async with session_factory() as session:
            run = await session.scalar(select(Run).where(Run.id == run_id))
            assert run is not None
            assert run.state == RunState.PR_CREATED.value
            assert run.completed_at is not None

            pr_row = await session.scalar(select(PullRequest).where(PullRequest.run_id == run_id))
            assert pr_row is not None
            assert pr_row.status == PullRequestStatus.OPEN.value
            assert pr_row.commit_sha == _BASE_SHA
            assert pr_row.branch_name == result.branch_name
            assert pr_row.pr_number == 1
            assert pr_row.pr_url == result.pr_url

            events = list(
                (
                    await session.scalars(
                        select(RunEvent)
                        .where(RunEvent.run_id == run_id)
                        .order_by(RunEvent.seq)
                    )
                ).all()
            )
            event_types = [ev.event_type for ev in events]
            assert "run.state_changed" in event_types
            assert "github.pr_created" in event_types

        # Idempotent re-run must make ZERO GitHub API calls.
        spy.calls.clear()
        rerun = await create_pr_for_verified_run(
            session_factory=session_factory,
            github_client=spy,
            run_id=run_id,
            snapshot_root=snap,
        )
        assert rerun.reused_existing is True
        assert rerun.pr_number == 1
        assert spy.calls == []
    finally:
        await _cleanup_repo(session_factory, repo_id)


async def test_crash_recovery_adopts_existing_branch_and_open_pr(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    snap = tmp_path / "snapshot"
    _write_snapshot(snap)
    repo_id, repo_name, run_id, _patch_id = await _seed_verified_run(session_factory)
    fake = FakeGitHubClient()
    fake.seed_branch(owner="repomedic-pr", repo=repo_name, branch="main", commit_sha=_BASE_SHA)
    branch_name = build_branch_name(17, run_id)

    # Simulate crash after GitHub API succeeded but before TX 2 committed.
    prepared = prepare_patch_changes(
        snapshot_root=snap,
        unified_diff=_VALID_DIFF,
        expected_diff_sha256=compute_diff_sha256(_VALID_DIFF),
        files_changed=["calc/math_ops.py", "tests/test_math_ops.py"],
        protected_paths=[],
    )
    await publish_patch_branch(
        github_client=fake,
        installation_id=12345,
        owner="repomedic-pr",
        repo=repo_name,
        commit_sha=_BASE_SHA,
        default_branch="main",
        branch_name=branch_name,
        commit_message="fix(#17): prior attempt",
        changes=prepared,
    )
    existing_pr = await fake.create_pull_request(
        installation_id=12345,
        owner="repomedic-pr",
        repo=repo_name,
        title="Existing PR",
        body="Existing body",
        head=branch_name,
        base="main",
    )

    try:
        result = await create_pr_for_verified_run(
            session_factory=session_factory,
            github_client=fake,
            run_id=run_id,
            snapshot_root=snap,
        )
        assert result.reused_existing is True
        assert result.pr_number == existing_pr.number
        assert result.pr_url == existing_pr.html_url
        assert len(fake.pull_requests) == 1

        async with session_factory() as session:
            run = await session.scalar(select(Run).where(Run.id == run_id))
            assert run is not None
            assert run.state == RunState.PR_CREATED.value
            prs = list(
                (await session.scalars(select(PullRequest).where(PullRequest.run_id == run_id)))
                .all()
            )
            assert len(prs) == 1
            assert prs[0].pr_number == existing_pr.number
    finally:
        await _cleanup_repo(session_factory, repo_id)


async def test_dry_run_has_zero_side_effects(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    snap = tmp_path / "snapshot"
    _write_snapshot(snap)
    repo_id, repo_name, run_id, _patch_id = await _seed_verified_run(session_factory)
    fake = FakeGitHubClient()
    fake.seed_branch(owner="repomedic-pr", repo=repo_name, branch="main", commit_sha=_BASE_SHA)
    spy = _SpyGitHubClient(fake)

    try:
        result = await create_pr_for_verified_run(
            session_factory=session_factory,
            github_client=spy,
            run_id=run_id,
            snapshot_root=snap,
            dry_run=True,
        )
        assert result.dry_run is True
        assert result.reused_existing is False
        assert result.pull_request_id is None
        assert result.pr_number is None
        assert result.pr_url is None
        assert result.head_sha is None
        assert "Fixes #17" in result.pr_body
        assert spy.calls == []

        async with session_factory() as session:
            run = await session.scalar(select(Run).where(Run.id == run_id))
            assert run is not None
            assert run.state == RunState.VERIFYING.value
            pr_row = await session.scalar(select(PullRequest).where(PullRequest.run_id == run_id))
            assert pr_row is None
    finally:
        await _cleanup_repo(session_factory, repo_id)


@pytest.mark.parametrize(
    "case_name",
    [
        "diagnosing_state",
        "failed_state",
        "f2p_false",
        "p2p_false",
        "commit_sha_mismatch",
        "missing_installation_id",
        "protected_path_patch",
    ],
)
async def test_negative_preconditions_abort_before_github_calls(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    case_name: str,
) -> None:
    snap = tmp_path / "snapshot"
    _write_snapshot(snap)

    installation_id: int | None = 12345
    run_state = RunState.VERIFYING
    fail_to_pass_passed: bool | None = True
    pass_to_pass_passed: bool | None = True
    unified_diff = _VALID_DIFF
    files_changed: list[str] | None = None
    report_commit_sha = _BASE_SHA

    if case_name == "diagnosing_state":
        run_state = RunState.DIAGNOSING
    elif case_name == "failed_state":
        run_state = RunState.FAILED
    elif case_name == "f2p_false":
        fail_to_pass_passed = False
    elif case_name == "p2p_false":
        pass_to_pass_passed = False
    elif case_name == "commit_sha_mismatch":
        report_commit_sha = _OTHER_SHA
    elif case_name == "missing_installation_id":
        installation_id = None
    elif case_name == "protected_path_patch":
        unified_diff = (
            "--- /dev/null\n"
            "+++ b/.github/workflows/ci.yml\n"
            "@@ -0,0 +1,1 @@\n"
            "+name: evil\n"
        )
        files_changed = [".github/workflows/ci.yml"]

    repo_id, repo_name, run_id, _patch_id = await _seed_verified_run(
        session_factory,
        installation_id=installation_id,
        run_state=run_state,
        fail_to_pass_passed=fail_to_pass_passed,
        pass_to_pass_passed=pass_to_pass_passed,
        unified_diff=unified_diff,
        files_changed=files_changed,
        report_commit_sha=report_commit_sha,
    )
    fake = FakeGitHubClient()
    fake.seed_branch(owner="repomedic-pr", repo=repo_name, branch="main", commit_sha=_BASE_SHA)
    spy = _SpyGitHubClient(fake)

    try:
        with pytest.raises(PRPreconditionError):
            await create_pr_for_verified_run(
                session_factory=session_factory,
                github_client=spy,
                run_id=run_id,
                snapshot_root=snap,
            )
        assert spy.calls == []

        async with session_factory() as session:
            pr_row = await session.scalar(select(PullRequest).where(PullRequest.run_id == run_id))
            assert pr_row is None
    finally:
        await _cleanup_repo(session_factory, repo_id)


async def test_concurrent_failure_before_tx2_aborts_without_persisting_pr(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    snap = tmp_path / "snapshot"
    _write_snapshot(snap)
    repo_id, repo_name, run_id, _patch_id = await _seed_verified_run(session_factory)
    fake = FakeGitHubClient()
    fake.seed_branch(owner="repomedic-pr", repo=repo_name, branch="main", commit_sha=_BASE_SHA)

    async def _fail_run_concurrently() -> None:
        async with session_factory() as session:
            await transition_run_state(
                session,
                run_id=run_id,
                to_state=RunState.FAILED,
                reason="concurrent_failure",
                error_message="Simulated failure between TX 1 and TX 2",
            )
            await session.commit()

    spy = _SpyGitHubClient(fake, on_create_pull_request=_fail_run_concurrently)

    try:
        with pytest.raises(PRPreconditionError, match="FAILED"):
            await create_pr_for_verified_run(
                session_factory=session_factory,
                github_client=spy,
                run_id=run_id,
                snapshot_root=snap,
            )

        async with session_factory() as session:
            run = await session.scalar(select(Run).where(Run.id == run_id))
            assert run is not None
            assert run.state == RunState.FAILED.value
            pr_row = await session.scalar(select(PullRequest).where(PullRequest.run_id == run_id))
            assert pr_row is None
    finally:
        await _cleanup_repo(session_factory, repo_id)
