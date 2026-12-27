"""Live Docker sandbox verification tests for Phase 8.1 curated benchmark cases."""

from __future__ import annotations

import uuid
from pathlib import Path

import docker
import pytest

from repomedic.core.config import SandboxSettings
from repomedic.modules.agent.patching import RunWorkspaceState, apply_unified_diff
from repomedic.modules.evals import (
    BenchmarkCase,
    load_benchmark_dataset,
    materialize_curated_case_repo,
)
from repomedic.modules.sandbox import DockerSandboxAdapter, TwoStageVerifier

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
CURATED_MANIFEST = REPO_ROOT / "evals" / "datasets" / "curated_python_36.json"

REPRESENTATIVE_CASE_IDS: tuple[str, ...] = (
    "ledgerflow-discount-divisor",
    "cronpulse-step-range-exclusive",
    "textkit-csv-inner-quote-escape",
    "pathguard-reject-parent-escape",
    "cartengine-tier-selects-lowest",
    "statdesk-histogram-max-index-error",
)


def _assert_no_leaked_sandbox_containers() -> None:
    client = docker.from_env()
    try:
        remaining = client.containers.list(all=True, filters={"label": "repomedic.sandbox=true"})
        assert remaining == [], f"Leaked sandbox containers: {[c.id for c in remaining]}"
    finally:
        client.close()


def _load_cases_by_id() -> dict[str, BenchmarkCase]:
    dataset = load_benchmark_dataset(CURATED_MANIFEST)
    return {case.case_id: case for case in dataset.cases}


@pytest.mark.parametrize("case_id", REPRESENTATIVE_CASE_IDS)
async def test_representative_curated_case_passes_two_stage_docker_verification(
    case_id: str,
    tmp_path: Path,
) -> None:
    cases = _load_cases_by_id()
    case = cases[case_id]
    assert case.repro_test_patch is not None
    assert case.gold_patch is not None

    repo_dir, commit_sha = materialize_curated_case_repo(case_id, tmp_path)
    assert commit_sha == case.commit_sha

    ws = RunWorkspaceState()
    repro_file = case.fail_to_pass_tests[0].partition("::")[0]
    assert apply_unified_diff(
        snapshot_root=repo_dir,
        workspace_state=ws,
        unified_diff=case.repro_test_patch,
        target_files=[repro_file],
    ).applied
    assert apply_unified_diff(
        snapshot_root=repo_dir,
        workspace_state=ws,
        unified_diff=case.gold_patch,
        target_files=case.ground_truth_files,
    ).applied

    adapter = DockerSandboxAdapter(settings=SandboxSettings(timeout_seconds=30))
    verifier = TwoStageVerifier(adapter, default_timeout_seconds=30)
    try:
        report = await verifier.verify(
            run_id=uuid.uuid4(),
            commit_sha=commit_sha,
            snapshot_root=repo_dir,
            workspace_state=ws,
        )
    finally:
        adapter.close()

    assert report.static_validation.valid is True, report.static_validation.errors
    assert report.repro_base.exit_code == 1, report.repro_base.verdict_reason
    assert report.repro_base.passed_stage is True, report.repro_base.verdict_reason
    assert report.repro_patched.exit_code == 0, report.repro_patched.verdict_reason
    assert report.repro_patched.passed_stage is True, report.repro_patched.verdict_reason
    assert report.fail_to_pass_passed is True
    assert report.pass_to_pass_passed is True, report.regression.verdict_reason
    assert report.overall_passed is True, report.summary_reasons
    _assert_no_leaked_sandbox_containers()


async def test_repro_test_without_gold_patch_fails_docker_verification(tmp_path: Path) -> None:
    case_id = REPRESENTATIVE_CASE_IDS[0]
    case = _load_cases_by_id()[case_id]
    assert case.repro_test_patch is not None

    repo_dir, commit_sha = materialize_curated_case_repo(case_id, tmp_path)
    ws = RunWorkspaceState()
    repro_file = case.fail_to_pass_tests[0].partition("::")[0]
    assert apply_unified_diff(
        snapshot_root=repo_dir,
        workspace_state=ws,
        unified_diff=case.repro_test_patch,
        target_files=[repro_file],
    ).applied

    adapter = DockerSandboxAdapter(settings=SandboxSettings(timeout_seconds=30))
    verifier = TwoStageVerifier(adapter, default_timeout_seconds=30)
    try:
        report = await verifier.verify(
            run_id=uuid.uuid4(),
            commit_sha=commit_sha,
            snapshot_root=repo_dir,
            workspace_state=ws,
        )
    finally:
        adapter.close()

    assert report.repro_patched.passed_stage is False
    assert report.overall_passed is False
    _assert_no_leaked_sandbox_containers()
