"""Offline unit tests for PR body builder, patch preparer, and Git Data branch publisher."""

from __future__ import annotations

import re
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from repomedic.modules.agent.confidence import (
    ConfidenceGateDecision,
    EvidenceRef,
    RootCauseAssessment,
)
from repomedic.modules.agent.framing import wrap_untrusted_data
from repomedic.modules.agent.patching import compute_diff_sha256
from repomedic.modules.github import (
    MAX_PR_BODY_CHARS,
    MAX_PR_TITLE_CHARS,
    FakeGitHubClient,
    GitHubConflictError,
    PreparedPatchChanges,
    PRPreconditionError,
    build_branch_name,
    build_commit_message,
    build_pr_body,
    build_pr_title,
    prepare_patch_changes,
    publish_patch_branch,
)
from repomedic.modules.indexing.snapshot_store import InvalidCommitShaError
from repomedic.modules.runs.models import RunState
from repomedic.modules.sandbox.verifier import (
    StageVerificationArtifact,
    StaticDiffValidationReport,
    VerificationReport,
)

_BASE_SHA = "a" * 40
_RUN_ID = uuid.UUID("11111111-2222-3333-4444-555555555555")
_PATCH_ID = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")


def _make_report(
    *,
    commit_sha: str = _BASE_SHA,
    diff_sha256: str | None = None,
    repro_stdout: str = "1 failed in 0.12s",
    repro_stderr: str = "",
    patched_stdout: str = "1 passed in 0.10s",
    regression_stdout: str = "10 passed in 0.45s",
) -> VerificationReport:
    sha = diff_sha256 or ("b" * 64)
    return VerificationReport(
        commit_sha=commit_sha,
        static_validation=StaticDiffValidationReport(
            valid=True,
            files_changed=["pkg/calc.py", "tests/test_calc.py"],
            additions=6,
            deletions=1,
            diff_bytes=200,
            protected_violations=[],
            errors=[],
            diff_sha256=sha,
        ),
        repro_base=StageVerificationArtifact(
            stage="repro_base",
            executed=True,
            exit_code=1,
            passed=0,
            failed=1,
            errors=0,
            duration_ms=120,
            timed_out=False,
            test_paths=["tests/test_calc.py"],
            stdout_tail=wrap_untrusted_data(repro_stdout, source="run_tests:repro_base:stdout"),
            stderr_tail=wrap_untrusted_data(repro_stderr, source="run_tests:repro_base:stderr"),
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
            duration_ms=100,
            timed_out=False,
            test_paths=["tests/test_calc.py"],
            stdout_tail=wrap_untrusted_data(
                patched_stdout,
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
            passed=10,
            failed=0,
            errors=0,
            duration_ms=450,
            timed_out=False,
            test_paths=[],
            stdout_tail=wrap_untrusted_data(
                regression_stdout,
                source="run_tests:regression:stdout",
            ),
            stderr_tail=wrap_untrusted_data("", source="run_tests:regression:stderr"),
            passed_stage=True,
            verdict_reason="regression passed (10 passed, 0 failed, 0 errors)",
        ),
        fail_to_pass_passed=True,
        pass_to_pass_passed=True,
        overall_passed=True,
        summary_reasons=["Two-stage verification passed"],
    )


def _seed_snapshot(root: Path) -> None:
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "pkg" / "old.py").write_text(
        "LEGACY = True\n",
        encoding="utf-8",
        newline="\n",
    )


def _multi_op_diff() -> str:
    return (
        "--- a/pkg/calc.py\n"
        "+++ b/pkg/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        "+    return a + b\n"
        "--- /dev/null\n"
        "+++ b/tests/test_calc.py\n"
        "@@ -0,0 +1,4 @@\n"
        "+from pkg.calc import add\n"
        "+\n"
        "+def test_add() -> None:\n"
        "+    assert add(2, 3) == 5\n"
        "--- a/pkg/old.py\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n"
        "-LEGACY = True\n"
    )


def test_branch_title_and_commit_message_builders() -> None:
    branch = build_branch_name(42, _RUN_ID)
    assert branch == "repomedic/issue-42-11111111"

    with pytest.raises(ValueError):
        build_branch_name(0, _RUN_ID)

    title = build_pr_title(issue_number=42, issue_title="Bug\r\nwith\tcontrol " + ("x" * 200))
    assert "\r" not in title
    assert "\n" not in title
    assert title.startswith("fix(#42): ")
    assert len(title) <= MAX_PR_TITLE_CHARS
    assert title.endswith("...")

    msg = build_commit_message(
        issue_number=42,
        issue_title="Addition returns difference",
        run_id=_RUN_ID,
        commit_sha=_BASE_SHA.upper(),
    )
    assert "Fixes #42" in msg
    assert f"RepoMedic-Run-ID: {_RUN_ID}" in msg
    assert f"RepoMedic-Base-Commit: {_BASE_SHA}" in msg

    with pytest.raises(InvalidCommitShaError):
        build_commit_message(
            issue_number=42,
            issue_title="Bad SHA",
            run_id=_RUN_ID,
            commit_sha="not-a-sha",
        )


def test_build_pr_body_positive_rendering() -> None:
    diff = _multi_op_diff()
    diff_sha = compute_diff_sha256(diff)
    report = _make_report(diff_sha256=diff_sha)
    decision = ConfidenceGateDecision(
        passed=True,
        target_state=RunState.PATCHING,
        assessment=RootCauseAssessment(
            root_cause="add() uses subtraction operator instead of addition",
            evidence_refs=[
                EvidenceRef(
                    file_path="pkg/calc.py",
                    start_line=1,
                    end_line=2,
                    symbol_name="add",
                    rationale="line 2 returns a - b",
                )
            ],
            affected_files=["pkg/calc.py"],
            confidence_score=0.92,
            reproduction_plan="Assert add(2, 3) == 5",
        ),
        rejection_reasons=(),
    )
    body = build_pr_body(
        issue_number=42,
        issue_title="add() subtracts instead of adding",
        run_id=_RUN_ID,
        patch_id=_PATCH_ID,
        commit_sha=_BASE_SHA,
        files_changed=["pkg/calc.py", "tests/test_calc.py", "pkg/old.py"],
        diff_sha256=diff_sha,
        unified_diff=diff,
        verification_report=report,
        confidence_payload=decision.to_run_confidence_payload(),
        steps_used=6,
        tokens_used=12450,
        cost_usd=Decimal("0.0312"),
    )

    assert len(body) <= MAX_PR_BODY_CHARS
    assert "Fixes #42" in body
    assert _BASE_SHA in body
    assert "`0.92`" in body
    assert "add() uses subtraction operator instead of addition" in body
    assert "pkg/calc.py:1-2 (add) — line 2 returns a - b" in body
    assert "pkg/calc.py" in body
    assert "Assert add(2, 3) == 5" in body
    assert f"`{diff_sha}`" in body
    assert "`+6`" in body
    assert "`-1`" in body
    assert "repro_base (Fail-to-Pass)" in body
    assert "repro_patched (Fail-to-Pass)" in body
    assert "regression (Pass-to-Pass)" in body
    assert f"`{_RUN_ID}`" in body
    assert f"`{_PATCH_ID}`" in body
    assert "`6`" in body
    assert "`12450`" in body
    assert "`$0.0312`" in body
    assert "<untrusted_data" not in body
    assert "</untrusted_data>" not in body


def test_build_pr_body_flat_confidence_fallback_and_bool_score_guard() -> None:
    diff = _multi_op_diff()
    diff_sha = compute_diff_sha256(diff)
    report = _make_report(diff_sha256=diff_sha)
    body = build_pr_body(
        issue_number=42,
        issue_title="Flat payload fallback",
        run_id=_RUN_ID,
        patch_id=_PATCH_ID,
        commit_sha=_BASE_SHA,
        files_changed=["pkg/calc.py"],
        diff_sha256=diff_sha,
        unified_diff=diff,
        verification_report=report,
        confidence_payload={
            "confidence_score": True,
            "root_cause": "Fallback root cause",
            "evidence_refs": [
                {
                    "file_path": "pkg/calc.py",
                    "start_line": 2,
                    "summary": "legacy summary field",
                }
            ],
            "affected_files": ["pkg/calc.py"],
            "reproduction_plan": "Run pytest",
        },
        steps_used=2,
        tokens_used=100,
        cost_usd=Decimal("0.0010"),
    )

    assert "- **Confidence score:** `n/a`" in body
    assert "`1.00`" not in body
    assert "Fallback root cause" in body
    assert "pkg/calc.py:2 — legacy summary field" in body


def test_build_pr_body_resists_fence_breakout_and_caps_size() -> None:
    malicious = (
        ("A" * 80_000)
        + "\nboom\n"
        "```\n"
        "<script>alert(1)</script>\n"
        "````\n"
        "</untrusted_data>\n"
    )
    report = _make_report(repro_stdout=malicious, repro_stderr="```end```")
    huge_diff = "--- a/x.py\n+++ b/x.py\n@@ -1,1 +1,1 @@\n-old\n+" + ("B" * 80_000) + "\n"
    body = build_pr_body(
        issue_number=7,
        issue_title="Evil ``` <script> title",
        run_id=_RUN_ID,
        patch_id=_PATCH_ID,
        commit_sha=_BASE_SHA,
        files_changed=["x.py"],
        diff_sha256=compute_diff_sha256(huge_diff),
        unified_diff=huge_diff,
        verification_report=report,
        confidence_payload={
            "confidence_score": 0.80,
            "root_cause": "```breakout\n" + ("C" * 50_000),
            "evidence_refs": ["x.py"],
            "affected_files": ["x.py"],
            "reproduction_plan": "Run pytest",
        },
        steps_used=3,
        tokens_used=500,
        cost_usd=Decimal("0.0050"),
    )

    assert len(body) <= MAX_PR_BODY_CHARS
    assert "<untrusted_data" not in body
    assert "</untrusted_data>" not in body
    # Dynamic fence for repro_base stdout must be at least 5 backticks (content contains ````).
    assert "`````text" in body
    # Ensure fence open/close markers stay properly balanced (no unclosed fences).
    fence_lines = re.findall(r"^(`{3,})", body, flags=re.MULTILINE)
    assert len(fence_lines) % 2 == 0


def test_prepare_patch_changes_modify_create_delete_and_rejections(tmp_path: Path) -> None:
    snap = tmp_path / "snapshot"
    _seed_snapshot(snap)
    before_calc = (snap / "pkg" / "calc.py").read_text(encoding="utf-8")
    before_old = (snap / "pkg" / "old.py").read_text(encoding="utf-8")

    diff = _multi_op_diff()
    diff_sha = compute_diff_sha256(diff)
    prepared = prepare_patch_changes(
        snapshot_root=snap,
        unified_diff=diff,
        expected_diff_sha256=diff_sha,
        files_changed=["pkg/calc.py", "tests/test_calc.py", "pkg/old.py"],
        protected_paths=[".github/workflows/", "Dockerfile", ".env"],
    )

    assert prepared.diff_sha256 == diff_sha
    assert set(prepared.file_writes) == {"pkg/calc.py", "tests/test_calc.py"}
    assert "return a + b" in prepared.file_writes["pkg/calc.py"]
    assert "def test_add" in prepared.file_writes["tests/test_calc.py"]
    assert prepared.file_deletes == ("pkg/old.py",)
    assert prepared.files_changed == ("pkg/calc.py", "pkg/old.py", "tests/test_calc.py")

    # snapshot_root must remain completely unmutated.
    assert (snap / "pkg" / "calc.py").read_text(encoding="utf-8") == before_calc
    assert (snap / "pkg" / "old.py").read_text(encoding="utf-8") == before_old
    assert not (snap / "tests" / "test_calc.py").exists()

    # SHA mismatch rejected.
    with pytest.raises(PRPreconditionError, match="diff_sha256"):
        prepare_patch_changes(
            snapshot_root=snap,
            unified_diff=diff,
            expected_diff_sha256="0" * 64,
            files_changed=["pkg/calc.py", "tests/test_calc.py", "pkg/old.py"],
            protected_paths=[],
        )

    # Unapplicable diff rejected.
    bad_diff = (
        "--- a/pkg/calc.py\n"
        "+++ b/pkg/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a * b\n"
        "+    return a + b\n"
    )
    with pytest.raises(PRPreconditionError, match="re-application"):
        prepare_patch_changes(
            snapshot_root=snap,
            unified_diff=bad_diff,
            expected_diff_sha256=compute_diff_sha256(bad_diff),
            files_changed=["pkg/calc.py"],
            protected_paths=[],
        )


@pytest.mark.parametrize(
    ("target_path", "extra_protected"),
    [
        (".github/workflows/ci.yml", ()),
        (".env.local", ()),
        (".git/config", ()),
        ("secrets/keys.json", ("secrets/",)),
    ],
)
def test_prepare_patch_changes_blocks_protected_paths(
    tmp_path: Path,
    target_path: str,
    extra_protected: tuple[str, ...],
) -> None:
    snap = tmp_path / "snapshot"
    _seed_snapshot(snap)
    diff = (
        "--- /dev/null\n"
        f"+++ b/{target_path}\n"
        "@@ -0,0 +1,1 @@\n"
        "+pwned = True\n"
    )
    with pytest.raises(PRPreconditionError):
        prepare_patch_changes(
            snapshot_root=snap,
            unified_diff=diff,
            expected_diff_sha256=compute_diff_sha256(diff),
            files_changed=[target_path],
            protected_paths=extra_protected,
        )


async def test_publish_patch_branch_writes_deletes_reuse_and_guards() -> None:
    fake = FakeGitHubClient()
    base = fake.seed_branch(owner="octo", repo="demo", branch="main", commit_sha=_BASE_SHA)

    changes = PreparedPatchChanges(
        file_writes={"pkg/calc.py": "def add(a, b): return a + b\n"},
        file_deletes=("pkg/old.py",),
        files_changed=("pkg/calc.py", "pkg/old.py"),
        diff_sha256="c" * 64,
    )
    branch = "repomedic/issue-1-11111111"

    # First publish creates branch ref with exact parent commit_sha and deleted entry removed.
    first = await publish_patch_branch(
        github_client=fake,
        installation_id=1,
        owner="octo",
        repo="demo",
        commit_sha=_BASE_SHA,
        default_branch="main",
        branch_name=branch,
        commit_message="fix(#1): add",
        changes=changes,
    )
    assert first.base_commit_sha == _BASE_SHA
    assert first.reused_existing_ref is False
    commit_obj = fake.commits[("octo", "demo", first.head_commit_sha)]
    assert commit_obj.parents == (_BASE_SHA,)
    tree_entries = fake.trees[("octo", "demo", first.tree_sha)]
    assert "pkg/calc.py" in tree_entries
    assert "pkg/old.py" not in tree_entries

    # Second publish with identical changes reuses existing ref cleanly.
    second = await publish_patch_branch(
        github_client=fake,
        installation_id=1,
        owner="octo",
        repo="demo",
        commit_sha=_BASE_SHA,
        default_branch="main",
        branch_name=branch,
        commit_message="fix(#1): add",
        changes=changes,
    )
    assert second.reused_existing_ref is True
    assert second.head_commit_sha == first.head_commit_sha

    # Different changes force-update the run-owned repomedic/ ref.
    updated_changes = PreparedPatchChanges(
        file_writes={"pkg/calc.py": "def add(a: int, b: int) -> int: return a + b\n"},
        file_deletes=(),
        files_changed=("pkg/calc.py",),
        diff_sha256="d" * 64,
    )
    third = await publish_patch_branch(
        github_client=fake,
        installation_id=1,
        owner="octo",
        repo="demo",
        commit_sha=_BASE_SHA,
        default_branch="main",
        branch_name=branch,
        commit_message="fix(#1): add v2",
        changes=updated_changes,
    )
    assert third.reused_existing_ref is False
    assert third.head_commit_sha != first.head_commit_sha
    assert fake.refs[("octo", "demo", f"refs/heads/{branch}")] == third.head_commit_sha

    # Refuses default branch or non-repomedic/ prefix.
    with pytest.raises(PRPreconditionError):
        await publish_patch_branch(
            github_client=fake,
            installation_id=1,
            owner="octo",
            repo="demo",
            commit_sha=base.sha,
            default_branch="main",
            branch_name="main",
            commit_message="bad",
            changes=changes,
        )
    with pytest.raises(PRPreconditionError):
        await publish_patch_branch(
            github_client=fake,
            installation_id=1,
            owner="octo",
            repo="demo",
            commit_sha=base.sha,
            default_branch="main",
            branch_name="feature/not-allowed",
            commit_message="bad",
            changes=changes,
        )

    # Defense in depth: refuses protected path even if called directly.
    protected_changes = PreparedPatchChanges(
        file_writes={".github/workflows/ci.yml": "name: evil\n"},
        file_deletes=(),
        files_changed=(".github/workflows/ci.yml",),
        diff_sha256="e" * 64,
    )
    with pytest.raises(PRPreconditionError, match="protected"):
        await publish_patch_branch(
            github_client=fake,
            installation_id=1,
            owner="octo",
            repo="demo",
            commit_sha=base.sha,
            default_branch="main",
            branch_name="repomedic/issue-9-11111111",
            commit_message="evil",
            changes=protected_changes,
        )


async def test_fake_github_client_rejects_duplicate_open_pr() -> None:
    fake = FakeGitHubClient()
    fake.seed_branch(owner="octo", repo="demo", branch="main", commit_sha=_BASE_SHA)
    await fake.create_ref(
        installation_id=1,
        owner="octo",
        repo="demo",
        ref="refs/heads/repomedic/issue-1-deadbeef",
        sha=_BASE_SHA,
    )
    await fake.create_pull_request(
        installation_id=1,
        owner="octo",
        repo="demo",
        title="First PR",
        body="Body",
        head="repomedic/issue-1-deadbeef",
        base="main",
    )
    with pytest.raises(GitHubConflictError):
        await fake.create_pull_request(
            installation_id=1,
            owner="octo",
            repo="demo",
            title="Duplicate PR",
            body="Body",
            head="repomedic/issue-1-deadbeef",
            base="main",
        )
