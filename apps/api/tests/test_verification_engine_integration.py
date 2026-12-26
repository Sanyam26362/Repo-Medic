"""Live Docker integration tests for Phase 4 Slice 4.2 TwoStageVerifier."""

from __future__ import annotations

import uuid
from pathlib import Path

import docker
import pytest

from repomedic.core.config import SandboxSettings
from repomedic.modules.agent.patching import RunWorkspaceState
from repomedic.modules.sandbox import (
    SANDBOX_RUN_ID_LABEL,
    DockerSandboxAdapter,
    TwoStageVerifier,
)

pytestmark = pytest.mark.integration

COMMIT_SHA = "d" * 40


def _make_fixture_repo(tmp_path: Path) -> Path:
    snap = tmp_path / "fixture_repo"
    (snap / "pkg").mkdir(parents=True)
    (snap / "tests").mkdir(parents=True)
    (snap / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (snap / "tests" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (snap / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a - b\n\n"
        "def multiply(a: int, b: int) -> int:\n"
        "    return a * b\n",
        encoding="utf-8",
        newline="\n",
    )
    (snap / "tests" / "test_existing.py").write_text(
        "from pkg.calc import multiply\n\n\n"
        "def test_multiply() -> None:\n"
        "    assert multiply(3, 4) == 12\n",
        encoding="utf-8",
        newline="\n",
    )
    return snap


def _list_run_containers(run_id: uuid.UUID) -> list[str]:
    client = docker.from_env()
    containers = client.containers.list(
        all=True,
        filters={"label": f"{SANDBOX_RUN_ID_LABEL}={run_id}"},
    )
    return [c.id or "" for c in containers]


def _make_verifier() -> TwoStageVerifier:
    return TwoStageVerifier(
        DockerSandboxAdapter(settings=SandboxSettings()),
        default_timeout_seconds=30,
    )


async def test_live_case1_new_repro_test_and_valid_fix_passes(tmp_path: Path) -> None:
    snap = _make_fixture_repo(tmp_path)
    orig_calc = (snap / "pkg" / "calc.py").read_text(encoding="utf-8")
    ws = RunWorkspaceState(
        files={
            "pkg/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/test_repro_bug.py": (
                "from pkg.calc import add\n\n\n"
                "def test_add_repro() -> None:\n"
                "    assert add(2, 3) == 5\n"
            ),
        }
    )
    run_id = uuid.uuid4()
    report = await _make_verifier().verify(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        snapshot_root=snap,
        workspace_state=ws,
    )

    assert report.static_validation.valid is True
    assert report.repro_base.failed == 1
    assert report.repro_base.passed_stage is True
    assert report.repro_patched.passed == 1
    assert report.repro_patched.passed_stage is True
    assert report.regression.passed == 2
    assert report.regression.passed_stage is True
    assert report.fail_to_pass_passed is True
    assert report.pass_to_pass_passed is True
    assert report.overall_passed is True
    assert (snap / "pkg" / "calc.py").read_text(encoding="utf-8") == orig_calc
    assert not (snap / "tests" / "test_repro_bug.py").exists()
    assert _list_run_containers(run_id) == []


async def test_live_case2_bad_fix_fails_fail_to_pass(tmp_path: Path) -> None:
    snap = _make_fixture_repo(tmp_path)
    ws = RunWorkspaceState(
        files={
            "pkg/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a - b + 1\n\n"
                "def multiply(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/test_repro_bug.py": (
                "from pkg.calc import add\n\n\n"
                "def test_add_repro() -> None:\n"
                "    assert add(2, 3) == 5\n"
            ),
        }
    )
    run_id = uuid.uuid4()
    report = await _make_verifier().verify(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        snapshot_root=snap,
        workspace_state=ws,
    )

    assert report.repro_base.passed_stage is True
    assert report.repro_patched.passed_stage is False
    assert report.fail_to_pass_passed is False
    assert report.overall_passed is False
    assert _list_run_containers(run_id) == []


async def test_live_case3_regressing_fix_fails_pass_to_pass(tmp_path: Path) -> None:
    snap = _make_fixture_repo(tmp_path)
    ws = RunWorkspaceState(
        files={
            "pkg/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n"
                "    return a + b\n"
            ),
            "tests/test_repro_bug.py": (
                "from pkg.calc import add\n\n\n"
                "def test_add_repro() -> None:\n"
                "    assert add(2, 3) == 5\n"
            ),
        }
    )
    run_id = uuid.uuid4()
    report = await _make_verifier().verify(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        snapshot_root=snap,
        workspace_state=ws,
    )

    assert report.fail_to_pass_passed is True
    assert report.pass_to_pass_passed is False
    assert report.regression.failed == 1
    assert report.overall_passed is False
    assert _list_run_containers(run_id) == []


async def test_live_case4_tautological_repro_test_fails_fail_to_pass(tmp_path: Path) -> None:
    snap = _make_fixture_repo(tmp_path)
    ws = RunWorkspaceState(
        files={
            "pkg/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/test_repro_bug.py": "def test_fake() -> None:\n    assert True\n",
        }
    )
    run_id = uuid.uuid4()
    report = await _make_verifier().verify(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        snapshot_root=snap,
        workspace_state=ws,
    )

    assert report.repro_base.exit_code == 0
    assert report.repro_base.passed_stage is False
    assert report.fail_to_pass_passed is False
    assert report.overall_passed is False
    assert _list_run_containers(run_id) == []


async def test_live_case5_syntax_error_repro_test_fails_fail_to_pass(tmp_path: Path) -> None:
    snap = _make_fixture_repo(tmp_path)
    ws = RunWorkspaceState(
        files={
            "pkg/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/test_repro_bug.py": "def test_broken(:\n    assert True\n",
        }
    )
    run_id = uuid.uuid4()
    report = await _make_verifier().verify(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        snapshot_root=snap,
        workspace_state=ws,
    )

    assert report.repro_base.exit_code == 2
    assert report.repro_base.errors >= 1
    assert report.repro_base.passed_stage is False
    assert report.fail_to_pass_passed is False
    assert report.overall_passed is False
    assert _list_run_containers(run_id) == []


async def test_live_case6_protected_path_rejected_before_docker(tmp_path: Path) -> None:
    snap = _make_fixture_repo(tmp_path)
    ws = RunWorkspaceState(
        files={
            ".github/workflows/ci.yml": "name: pwn\n",
        }
    )
    run_id = uuid.uuid4()
    report = await _make_verifier().verify(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        snapshot_root=snap,
        workspace_state=ws,
    )

    assert report.static_validation.valid is False
    assert report.static_validation.protected_violations == [".github/workflows/ci.yml"]
    assert report.repro_base.executed is False
    assert report.repro_patched.executed is False
    assert report.regression.executed is False
    assert report.overall_passed is False
    assert _list_run_containers(run_id) == []
