"""Live PostgreSQL 16 integration tests for Phase 6.2 read-only observability APIs."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete

from repomedic.core.config import AppSettings, Settings, get_settings
from repomedic.core.db import create_db_engine, create_session_factory
from repomedic.modules.evals.models import EvalRun, RetrievalMode
from repomedic.modules.issues.models import Issue
from repomedic.modules.repos.models import Repository, RepoSnapshot, SnapshotStatus
from repomedic.modules.runs.models import Patch, Run, RunState, RunStep, RunStepStatus

pytestmark = pytest.mark.integration

_SHA_1 = "1" * 40
_SHA_2 = "2" * 40


def _make_settings() -> Settings:
    base = get_settings()
    return Settings(
        app=AppSettings(
            app_env="test",
            service_name="repomedic-api",
            database_url=base.app.database_url,
            redis_url=base.app.redis_url,
            otel_enabled=False,
        )
    )


async def test_observability_read_apis_ordering_filters_pagination_and_404s() -> None:
    from repomedic.main import create_app

    settings = _make_settings()
    engine = create_db_engine(settings.app.database_url)
    session_factory = create_session_factory(engine)
    suffix = uuid.uuid4().hex[:8]
    repo_ids: list[uuid.UUID] = []
    eval_ids: list[uuid.UUID] = []

    base_time = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)

    try:
        async with session_factory() as session:
            repo = Repository(
                owner=f"obs-owner-{suffix}",
                name=f"obs-repo-{suffix}",
                default_branch="main",
                is_active=True,
            )
            empty_repo = Repository(
                owner=f"obs-empty-{suffix}",
                name=f"obs-empty-repo-{suffix}",
                default_branch="main",
                is_active=True,
            )
            session.add_all([repo, empty_repo])
            await session.flush()
            repo_ids.extend([repo.id, empty_repo.id])

            snap_old = RepoSnapshot(
                repository_id=repo.id,
                commit_sha=_SHA_1,
                status=SnapshotStatus.FAILED.value,
                index_version=1,
                created_at=base_time,
                updated_at=base_time,
            )
            snap_new = RepoSnapshot(
                repository_id=repo.id,
                commit_sha=_SHA_2,
                status=SnapshotStatus.READY.value,
                index_version=2,
                indexed_at=base_time + timedelta(minutes=5),
                created_at=base_time + timedelta(minutes=5),
                updated_at=base_time + timedelta(minutes=5),
            )
            session.add_all([snap_old, snap_new])
            await session.flush()

            issue = Issue(
                repository_id=repo.id,
                issue_number=42,
                title=f"Division bug {suffix}",
                body="Fix ZeroDivisionError in calc.py",
                author="octocat",
                labels=["bug", "python"],
                url=f"https://github.com/{repo.owner}/{repo.name}/issues/42",
                github_issue_id=123456,
            )
            empty_issue = Issue(
                repository_id=empty_repo.id,
                issue_number=1,
                title=f"Empty run issue {suffix}",
                body="",
                url=f"https://github.com/{empty_repo.owner}/{empty_repo.name}/issues/1",
            )
            session.add_all([issue, empty_issue])
            await session.flush()

            run = Run(
                repository_id=repo.id,
                issue_id=issue.id,
                repo_snapshot_id=snap_new.id,
                commit_sha=_SHA_2,
                state=RunState.VERIFYING.value,
            )
            empty_run = Run(
                repository_id=empty_repo.id,
                issue_id=empty_issue.id,
                commit_sha=_SHA_1,
                state=RunState.QUEUED.value,
            )
            session.add_all([run, empty_run])
            await session.flush()

            # Insert steps out of order to prove explicit step_number ASC ordering.
            step_3 = RunStep(
                run_id=run.id,
                step_number=3,
                state=RunState.PATCHING.value,
                tool_name="apply_patch",
                args_hash="c" * 64,
                input_payload={"target_files": ["calc.py"]},
                output_payload={"applied": True},
                input_tokens=200,
                output_tokens=50,
                cost_usd=Decimal("0.0025"),
                duration_ms=120,
                status=RunStepStatus.SUCCEEDED.value,
            )
            step_1 = RunStep(
                run_id=run.id,
                step_number=1,
                state=RunState.RETRIEVING.value,
                tool_name="search_code",
                args_hash="a" * 64,
                input_payload={"query": "division"},
                output_payload={"hits": 2},
                input_tokens=0,
                output_tokens=0,
                cost_usd=Decimal("0.0000"),
                duration_ms=30,
                status=RunStepStatus.SUCCEEDED.value,
            )
            step_2 = RunStep(
                run_id=run.id,
                step_number=2,
                state=RunState.DIAGNOSING.value,
                tool_name=None,
                input_tokens=500,
                output_tokens=100,
                cost_usd=Decimal("0.0050"),
                duration_ms=800,
                status=RunStepStatus.SUCCEEDED.value,
            )
            session.add_all([step_3, step_1, step_2])

            patch_old = Patch(
                run_id=run.id,
                commit_sha=_SHA_2,
                unified_diff="--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-return a/b\n+return 0\n",
                diff_sha256="1" * 64,
                files_changed=["calc.py"],
                static_valid=True,
                static_errors=[],
                fail_to_pass_passed=False,
                pass_to_pass_passed=True,
                verification_logs={"schema_version": 1, "overall_passed": False, "attempt": 1},
                created_at=base_time,
            )
            patch_new = Patch(
                run_id=run.id,
                commit_sha=_SHA_2,
                unified_diff=(
                    "--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-return a/b\n"
                    "+return a/b if b else 0\n"
                ),
                diff_sha256="2" * 64,
                files_changed=["calc.py", "tests/test_calc.py"],
                static_valid=True,
                static_errors=[],
                fail_to_pass_passed=True,
                pass_to_pass_passed=True,
                verification_logs={
                    "schema_version": 1,
                    "overall_passed": True,
                    "stages": {"repro_base": {"exit_code": 1}, "repro_patched": {"exit_code": 0}},
                },
                created_at=base_time + timedelta(minutes=2),
            )
            session.add_all([patch_old, patch_new])

            eval_vec = EvalRun(
                name=f"vec-{suffix}",
                dataset_name=f"ds-a-{suffix}",
                retrieval_mode=RetrievalMode.VECTOR.value,
                commit_sha=_SHA_1,
                metrics={"recall_at_5": 0.65},
                created_at=base_time,
            )
            eval_lex = EvalRun(
                name=f"lex-{suffix}",
                dataset_name=f"ds-a-{suffix}",
                retrieval_mode=RetrievalMode.LEXICAL.value,
                commit_sha=_SHA_1,
                metrics={"recall_at_5": 0.70},
                created_at=base_time + timedelta(minutes=1),
            )
            eval_hyb = EvalRun(
                name=f"hyb-{suffix}",
                dataset_name=f"ds-b-{suffix}",
                retrieval_mode=RetrievalMode.HYBRID.value,
                commit_sha=_SHA_2,
                metrics={"recall_at_5": 0.88, "pass_at_1": 0.55},
                created_at=base_time + timedelta(minutes=2),
            )
            session.add_all([eval_vec, eval_lex, eval_hyb])
            await session.flush()
            eval_ids.extend([eval_vec.id, eval_lex.id, eval_hyb.id])
            await session.commit()

            repo_id = repo.id
            empty_repo_id = empty_repo.id
            run_id = run.id
            empty_run_id = empty_run.id
            issue_id = issue.id
            snap_new_id = snap_new.id
            snap_old_id = snap_old.id
            patch_new_id = patch_new.id
            patch_old_id = patch_old.id
            eval_hyb_id = eval_hyb.id

        app = create_app(settings)
        app.state.db_engine = engine
        app.state.session_factory = session_factory

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Repo snapshots: ordering, status filter, pagination, empty list, 404.
            snaps_resp = await client.get(f"/api/repos/{repo_id}/snapshots")
            assert snaps_resp.status_code == 200
            assert [s["id"] for s in snaps_resp.json()] == [str(snap_new_id), str(snap_old_id)]

            snaps_ready = await client.get(
                f"/api/repos/{repo_id}/snapshots",
                params={"status": "READY"},
            )
            assert snaps_ready.status_code == 200
            assert [s["id"] for s in snaps_ready.json()] == [str(snap_new_id)]

            snaps_paged = await client.get(
                f"/api/repos/{repo_id}/snapshots",
                params={"limit": 1, "offset": 1},
            )
            assert snaps_paged.status_code == 200
            assert [s["id"] for s in snaps_paged.json()] == [str(snap_old_id)]

            empty_snaps = await client.get(f"/api/repos/{empty_repo_id}/snapshots")
            assert empty_snaps.status_code == 200
            assert empty_snaps.json() == []

            missing_repo_snaps = await client.get(f"/api/repos/{uuid.uuid4()}/snapshots")
            assert missing_repo_snaps.status_code == 404

            # 2. Run issue: full payload + 404.
            issue_resp = await client.get(f"/api/runs/{run_id}/issue")
            assert issue_resp.status_code == 200
            issue_body = issue_resp.json()
            assert issue_body["id"] == str(issue_id)
            assert issue_body["issue_number"] == 42
            assert issue_body["labels"] == ["bug", "python"]
            assert issue_body["author"] == "octocat"
            assert issue_body["github_issue_id"] == 123456

            assert (await client.get(f"/api/runs/{uuid.uuid4()}/issue")).status_code == 404

            # 3. Run steps: strict step_number ASC + pagination + empty + 404.
            steps_resp = await client.get(f"/api/runs/{run_id}/steps")
            assert steps_resp.status_code == 200
            steps_data = steps_resp.json()
            assert [s["step_number"] for s in steps_data] == [1, 2, 3]
            assert steps_data[0]["tool_name"] == "search_code"
            assert steps_data[1]["tool_name"] is None
            assert Decimal(str(steps_data[2]["cost_usd"])) == Decimal("0.0025")

            steps_paged = await client.get(
                f"/api/runs/{run_id}/steps",
                params={"limit": 1, "offset": 1},
            )
            assert steps_paged.status_code == 200
            assert [s["step_number"] for s in steps_paged.json()] == [2]

            empty_steps = await client.get(f"/api/runs/{empty_run_id}/steps")
            assert empty_steps.status_code == 200
            assert empty_steps.json() == []

            assert (await client.get(f"/api/runs/{uuid.uuid4()}/steps")).status_code == 404

            # 4. Run patches: created_at DESC + verification_logs JSONB round-trip + empty + 404.
            patches_resp = await client.get(f"/api/runs/{run_id}/patches")
            assert patches_resp.status_code == 200
            patches_data = patches_resp.json()
            assert [p["id"] for p in patches_data] == [str(patch_new_id), str(patch_old_id)]
            assert patches_data[0]["verification_logs"]["overall_passed"] is True
            assert patches_data[0]["verification_logs"]["stages"]["repro_patched"]["exit_code"] == 0
            assert patches_data[0]["fail_to_pass_passed"] is True
            assert patches_data[1]["fail_to_pass_passed"] is False

            empty_patches = await client.get(f"/api/runs/{empty_run_id}/patches")
            assert empty_patches.status_code == 200
            assert empty_patches.json() == []

            assert (await client.get(f"/api/runs/{uuid.uuid4()}/patches")).status_code == 404

            # 5. Evals list, filters, detail, and 404.
            evals_resp = await client.get("/api/evals")
            assert evals_resp.status_code == 200
            assert [e["id"] for e in evals_resp.json()] == [
                str(eval_hyb.id),
                str(eval_lex.id),
                str(eval_vec.id),
            ]

            evals_by_dataset = await client.get(
                "/api/evals",
                params={"dataset_name": f"ds-a-{suffix}"},
            )
            assert evals_by_dataset.status_code == 200
            assert [e["id"] for e in evals_by_dataset.json()] == [
                str(eval_lex.id),
                str(eval_vec.id),
            ]

            evals_by_mode = await client.get(
                "/api/evals",
                params={"retrieval_mode": "hybrid"},
            )
            assert evals_by_mode.status_code == 200
            assert [e["id"] for e in evals_by_mode.json()] == [str(eval_hyb_id)]

            eval_detail = await client.get(f"/api/evals/{eval_hyb_id}")
            assert eval_detail.status_code == 200
            assert eval_detail.json()["metrics"]["recall_at_5"] == 0.88
            assert eval_detail.json()["metrics"]["pass_at_1"] == 0.55

            assert (await client.get(f"/api/evals/{uuid.uuid4()}")).status_code == 404
    finally:
        async with session_factory() as session:
            if repo_ids:
                await session.execute(delete(Repository).where(Repository.id.in_(repo_ids)))
            if eval_ids:
                await session.execute(delete(EvalRun).where(EvalRun.id.in_(eval_ids)))
            await session.commit()
        await engine.dispose()
