"""Two-stage verification engine (Fail-to-Pass & Pass-to-Pass) and static diff pre-flight."""

from __future__ import annotations

import html
import re
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from repomedic.modules.agent.framing import truncate_text, wrap_untrusted_data
from repomedic.modules.agent.patching import (
    MAX_PATCH_BYTES,
    MAX_PATCH_FILES,
    RunWorkspaceState,
    compute_diff_sha256,
    inspect_workspace_diff,
    is_protected_path,
)
from repomedic.modules.agent.sandbox_adapter import SandboxAdapter, SandboxTestResult
from repomedic.modules.agent.schemas import MAX_OUTPUT_TAIL_CHARS, TestStage
from repomedic.modules.indexing.snapshot_store import (
    PathEscapeError,
    resolve_safe_path,
    validate_commit_sha,
)
from repomedic.modules.repos.models import DEFAULT_PROTECTED_PATHS

_UNTRUSTED_CLOSE_TAG = "</untrusted_data>"
_UNTRUSTED_TAG_RE: re.Pattern[str] = re.compile(
    r"<\s*/?\s*untrusted_data",
    re.IGNORECASE,
)


def _sanitize_source_label(source: str) -> str:
    collapsed = source.replace("\r", " ").replace("\n", " ").strip()
    return html.escape(collapsed or "unknown", quote=True)


class StaticDiffValidationReport(BaseModel):
    """Static pre-flight validation summary computed strictly before container execution."""

    model_config = ConfigDict(frozen=True)

    valid: bool
    files_changed: list[str]
    additions: int
    deletions: int
    diff_bytes: int
    protected_violations: list[str]
    errors: list[str]
    diff_sha256: str


class StageVerificationArtifact(BaseModel):
    """Bounded, framed verification result for one stage."""

    model_config = ConfigDict(frozen=True)

    stage: TestStage
    executed: bool
    exit_code: int | None = None
    passed: int = 0
    failed: int = 0
    errors: int = 0
    duration_ms: int = 0
    timed_out: bool = False
    test_paths: list[str] = Field(default_factory=list)
    stdout_tail: str = ""
    stderr_tail: str = ""
    passed_stage: bool
    verdict_reason: str


class VerificationReport(BaseModel):
    """Structured two-stage verification report persisted in `Patch.verification_logs`."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    commit_sha: str
    static_validation: StaticDiffValidationReport
    repro_base: StageVerificationArtifact
    repro_patched: StageVerificationArtifact
    regression: StageVerificationArtifact
    fail_to_pass_passed: bool
    pass_to_pass_passed: bool
    overall_passed: bool
    summary_reasons: list[str]

    def to_verification_logs_payload(self) -> dict[str, object]:
        """Serialize the report to a JSONB-safe dict."""
        return self.model_dump(mode="json")


def _normalize_rel_path(relative_path: str) -> str | None:
    if not relative_path or "\x00" in relative_path:
        return None
    normalized = PurePosixPath(relative_path.replace("\\", "/")).as_posix()
    if not normalized or normalized == "." or normalized.startswith("/"):
        return None
    parts = PurePosixPath(normalized).parts
    if ".." in parts:
        return None
    return normalized


def is_pytest_test_path(relative_path: str) -> bool:
    """Return True for standard Pytest file/directory paths.

    Matches `tests/**`, `test/**`, `**/tests/**`, `**/test_*.py`, `**/*_test.py`, and
    `**/conftest.py` (case-insensitive).
    """
    normalized = _normalize_rel_path(relative_path)
    if normalized is None:
        return False
    parts_lower = tuple(part.lower() for part in PurePosixPath(normalized).parts)
    name_lower = parts_lower[-1]
    parent_parts = parts_lower[:-1]

    if parent_parts and (parent_parts[0] in ("tests", "test") or "tests" in parent_parts):
        return True
    if name_lower.startswith("test_") and name_lower.endswith(".py"):
        return True
    if name_lower.endswith("_test.py"):
        return True
    return name_lower == "conftest.py"


def _is_runnable_pytest_file(relative_path: str) -> bool:
    normalized = _normalize_rel_path(relative_path)
    if normalized is None:
        return False
    name_lower = PurePosixPath(normalized).name.lower()
    return (name_lower.startswith("test_") and name_lower.endswith(".py")) or name_lower.endswith(
        "_test.py"
    )


def extract_test_only_workspace(
    workspace_state: RunWorkspaceState,
) -> tuple[RunWorkspaceState, list[str]]:
    """Extract only test-file additions/edits (no source edits, no deletions).

    Returns `(test_only_state, runnable_test_paths)` where `runnable_test_paths` lists sorted
    `test_*.py` / `*_test.py` files present in the filtered overlay.
    """
    test_files: dict[str, str] = {}
    runnable_paths: list[str] = []

    for raw_path in sorted(workspace_state.files):
        if not is_pytest_test_path(raw_path):
            continue
        normalized = _normalize_rel_path(raw_path)
        if normalized is None:
            continue
        test_files[raw_path] = workspace_state.files[raw_path]
        if _is_runnable_pytest_file(normalized):
            runnable_paths.append(normalized)

    test_only = RunWorkspaceState(
        files=test_files,
        deleted_files=set(),
        applied_diff_hashes=list(workspace_state.applied_diff_hashes),
    )
    return test_only, sorted(set(runnable_paths))


def _is_already_framed(text: str, *, expected_source: str) -> bool:
    open_tag = f'<untrusted_data source="{_sanitize_source_label(expected_source)}">'
    if not (text.startswith(open_tag) and text.endswith(_UNTRUSTED_CLOSE_TAG)):
        return False
    inner = text[len(open_tag) : -len(_UNTRUSTED_CLOSE_TAG)]
    if len(inner) > MAX_OUTPUT_TAIL_CHARS:
        return False
    return _UNTRUSTED_TAG_RE.search(inner) is None


def ensure_bounded_framed(
    text: str,
    *,
    source: str,
    allow_preframed: bool = True,
) -> str:
    """Ensure untrusted log text is bounded and wrapped once in `<untrusted_data>`."""
    if allow_preframed and _is_already_framed(text, expected_source=source):
        return text
    bounded, _ = truncate_text(text, max_chars=MAX_OUTPUT_TAIL_CHARS, mode="tail")
    wrapped = wrap_untrusted_data(bounded, source=source)
    open_tag = f'<untrusted_data source="{_sanitize_source_label(source)}">'
    inner = wrapped[len(open_tag) : -len(_UNTRUSTED_CLOSE_TAG)]
    if len(inner) > MAX_OUTPUT_TAIL_CHARS:
        # Escaping `<` -> `&lt;` can add chars; trim head so inner stays <= MAX_OUTPUT_TAIL_CHARS.
        return f"{open_tag}{inner[-MAX_OUTPUT_TAIL_CHARS:]}{_UNTRUSTED_CLOSE_TAG}"
    return wrapped


def _extract_test_metrics(
    result: SandboxTestResult | Mapping[str, Any],
) -> tuple[int, int, int, int, bool]:
    if isinstance(result, SandboxTestResult):
        return (
            result.exit_code,
            result.passed,
            result.failed,
            result.errors,
            result.timed_out,
        )
    exit_code = int(result.get("exit_code", -1))
    passed = int(result.get("passed", 0))
    failed = int(result.get("failed", 0))
    errors = int(result.get("errors", 0))
    timed_out = bool(result.get("timed_out", False))
    return exit_code, passed, failed, errors, timed_out


def validate_workspace_for_verification(
    *,
    snapshot_root: Path,
    workspace_state: RunWorkspaceState,
    protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
) -> StaticDiffValidationReport:
    """Re-validate workspace overlay statically before running any sandbox container."""
    root_resolved = snapshot_root.resolve()
    errors: list[str] = []
    protected_violations: set[str] = set()

    # Check raw overlay keys directly before diff computation (defense in depth).
    raw_paths = sorted(set(workspace_state.files) | set(workspace_state.deleted_files))
    for raw_path in raw_paths:
        normalized = _normalize_rel_path(raw_path)
        if normalized is None:
            errors.append(f"Unsafe overlay path rejected: {raw_path!r}")
            continue
        if is_protected_path(normalized, protected_paths):
            protected_violations.add(normalized)
        try:
            resolved = resolve_safe_path(root_resolved, raw_path)
            canonical = resolved.relative_to(root_resolved).as_posix()
            if canonical in ("", "."):
                errors.append(f"Overlay path must not target snapshot root: {raw_path!r}")
            elif is_protected_path(canonical, protected_paths):
                protected_violations.add(canonical)
        except PathEscapeError as exc:
            errors.append(f"Unsafe overlay path {raw_path!r}: {exc}")

    if protected_violations or errors:
        if protected_violations:
            errors.append(
                f"Protected path modification blocked: {sorted(protected_violations)}"
            )
        return StaticDiffValidationReport(
            valid=False,
            files_changed=sorted(raw_paths),
            additions=0,
            deletions=0,
            diff_bytes=0,
            protected_violations=sorted(protected_violations),
            errors=errors,
            diff_sha256=compute_diff_sha256(""),
        )

    summary = inspect_workspace_diff(
        snapshot_root=root_resolved,
        workspace_state=workspace_state,
        protected_paths=protected_paths,
    )
    diff_bytes = len(summary.diff.encode("utf-8"))
    diff_sha256 = compute_diff_sha256(summary.diff)
    protected_violations.update(summary.protected_violations)

    if protected_violations:
        errors.append(f"Protected path modification blocked: {sorted(protected_violations)}")
    if not summary.files_changed:
        errors.append("No patch changes are staged for verification")
    if diff_bytes > MAX_PATCH_BYTES:
        errors.append(
            f"Staged diff size ({diff_bytes} bytes) exceeds limit of {MAX_PATCH_BYTES} bytes"
        )
    if len(summary.files_changed) > MAX_PATCH_FILES:
        errors.append(
            f"Staged diff touches {len(summary.files_changed)} files, "
            f"exceeding limit of {MAX_PATCH_FILES}"
        )

    return StaticDiffValidationReport(
        valid=not errors,
        files_changed=summary.files_changed,
        additions=summary.additions,
        deletions=summary.deletions,
        diff_bytes=diff_bytes,
        protected_violations=sorted(protected_violations),
        errors=errors,
        diff_sha256=diff_sha256,
    )


def evaluate_repro_base(
    result: SandboxTestResult | Mapping[str, Any],
) -> tuple[bool, str]:
    """Require a clean failure on unpatched base (`exit_code == 1, failed > 0, errors == 0`)."""
    exit_code, _passed, failed, errors, timed_out = _extract_test_metrics(result)
    if timed_out:
        return False, "repro_base timed out"
    if exit_code == 0:
        return False, "repro_base passed on unpatched base (exit_code=0); bug was not reproduced"
    if exit_code == 5:
        return False, "repro_base collected no tests (exit_code=5)"
    if exit_code == 2:
        return False, "repro_base failed during collection or syntax check (exit_code=2)"
    if exit_code == 137:
        return False, "repro_base was OOM-killed (exit_code=137)"
    if exit_code != 1:
        return False, f"repro_base exited with unexpected status {exit_code} (expected 1)"
    if errors > 0:
        return False, f"repro_base encountered {errors} test/collection error(s)"
    if failed <= 0:
        return False, "repro_base reported 0 failed tests"
    return True, f"repro_base reproduced failure ({failed} failed, 0 errors)"


def evaluate_test_pass(
    result: SandboxTestResult | Mapping[str, Any],
    *,
    stage_label: str,
) -> tuple[bool, str]:
    """Require a clean passing run (`exit_code == 0, passed > 0, failed == 0, errors == 0`)."""
    exit_code, passed, failed, errors, timed_out = _extract_test_metrics(result)
    if timed_out:
        return False, f"{stage_label} timed out"
    if exit_code == 5:
        return False, f"{stage_label} collected no tests (exit_code=5)"
    if exit_code != 0:
        return False, f"{stage_label} failed with exit_code={exit_code}"
    if errors > 0:
        return False, f"{stage_label} encountered {errors} error(s)"
    if failed > 0:
        return False, f"{stage_label} had {failed} failed test(s)"
    if passed <= 0:
        return False, f"{stage_label} reported 0 passed tests"
    return True, f"{stage_label} passed ({passed} passed, 0 failed, 0 errors)"


def build_stage_artifact(
    *,
    stage: TestStage,
    result: SandboxTestResult | Mapping[str, Any],
    test_paths: Sequence[str],
) -> StageVerificationArtifact:
    """Build a bounded, framed `StageVerificationArtifact` with deterministic verdict."""
    exit_code, passed, failed, errors, timed_out = _extract_test_metrics(result)
    if isinstance(result, SandboxTestResult):
        duration_ms = result.duration_ms
        raw_stdout = result.stdout
        raw_stderr = result.stderr
        allow_preframed = False
    else:
        duration_ms = int(result.get("duration_ms", 0))
        raw_stdout = str(result.get("stdout_tail", result.get("stdout", "")))
        raw_stderr = str(result.get("stderr_tail", result.get("stderr", "")))
        allow_preframed = True

    if stage == "repro_base":
        passed_stage, reason = evaluate_repro_base(result)
    else:
        passed_stage, reason = evaluate_test_pass(result, stage_label=stage)

    return StageVerificationArtifact(
        stage=stage,
        executed=True,
        exit_code=exit_code,
        passed=passed,
        failed=failed,
        errors=errors,
        duration_ms=duration_ms,
        timed_out=timed_out,
        test_paths=list(test_paths),
        stdout_tail=ensure_bounded_framed(
            raw_stdout,
            source=f"run_tests:{stage}:stdout",
            allow_preframed=allow_preframed,
        ),
        stderr_tail=ensure_bounded_framed(
            raw_stderr,
            source=f"run_tests:{stage}:stderr",
            allow_preframed=allow_preframed,
        ),
        passed_stage=passed_stage,
        verdict_reason=reason,
    )


def _skipped_stage_artifact(
    stage: TestStage,
    *,
    reason: str,
    test_paths: Sequence[str] = (),
) -> StageVerificationArtifact:
    return StageVerificationArtifact(
        stage=stage,
        executed=False,
        test_paths=list(test_paths),
        passed_stage=False,
        verdict_reason=reason,
    )


def evaluate_two_stage_verification(
    *,
    commit_sha: str,
    static_validation: StaticDiffValidationReport,
    repro_base: StageVerificationArtifact,
    repro_patched: StageVerificationArtifact,
    regression: StageVerificationArtifact,
) -> VerificationReport:
    """Combine static pre-flight and 3-stage artifacts into a final `VerificationReport`."""
    normalized_sha = validate_commit_sha(commit_sha)
    fail_to_pass_passed = (
        static_validation.valid
        and repro_base.executed
        and repro_base.passed_stage
        and repro_patched.executed
        and repro_patched.passed_stage
    )
    pass_to_pass_passed = (
        static_validation.valid and regression.executed and regression.passed_stage
    )
    overall_passed = fail_to_pass_passed and pass_to_pass_passed

    summary_reasons: list[str] = []
    if not static_validation.valid:
        summary_reasons.extend(static_validation.errors)
    if not repro_base.passed_stage:
        summary_reasons.append(repro_base.verdict_reason)
    if not repro_patched.passed_stage:
        summary_reasons.append(repro_patched.verdict_reason)
    if not regression.passed_stage:
        summary_reasons.append(regression.verdict_reason)
    if overall_passed:
        summary_reasons = ["Two-stage verification passed"]

    return VerificationReport(
        commit_sha=normalized_sha,
        static_validation=static_validation,
        repro_base=repro_base,
        repro_patched=repro_patched,
        regression=regression,
        fail_to_pass_passed=fail_to_pass_passed,
        pass_to_pass_passed=pass_to_pass_passed,
        overall_passed=overall_passed,
        summary_reasons=summary_reasons,
    )


def build_static_failure_report(
    *,
    commit_sha: str,
    static_validation: StaticDiffValidationReport,
) -> VerificationReport:
    """Build a short-circuited `VerificationReport` when static pre-flight fails."""
    skip_reason = "skipped: static diff validation failed"
    return evaluate_two_stage_verification(
        commit_sha=commit_sha,
        static_validation=static_validation,
        repro_base=_skipped_stage_artifact("repro_base", reason=skip_reason),
        repro_patched=_skipped_stage_artifact("repro_patched", reason=skip_reason),
        regression=_skipped_stage_artifact("regression", reason=skip_reason),
    )


class TwoStageVerifier:
    """Programmatic Fail-to-Pass & Pass-to-Pass verifier backed by any `SandboxAdapter`."""

    def __init__(
        self,
        sandbox_adapter: SandboxAdapter,
        *,
        protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
        default_timeout_seconds: int = 120,
        pytest_args: Sequence[str] = ("-q",),
    ) -> None:
        self._sandbox_adapter = sandbox_adapter
        self._protected_paths = tuple(protected_paths)
        self._default_timeout_seconds = default_timeout_seconds
        self._pytest_args = tuple(pytest_args)

    async def verify(
        self,
        *,
        run_id: uuid.UUID,
        commit_sha: str,
        snapshot_root: Path,
        workspace_state: RunWorkspaceState,
        timeout_seconds: int | None = None,
        repro_test_paths: Sequence[str] | None = None,
    ) -> VerificationReport:
        """Run static diff pre-flight followed by `repro_base`, `repro_patched`, `regression`."""
        normalized_sha = validate_commit_sha(commit_sha)
        static_report = validate_workspace_for_verification(
            snapshot_root=snapshot_root,
            workspace_state=workspace_state,
            protected_paths=self._protected_paths,
        )
        if not static_report.valid:
            return build_static_failure_report(
                commit_sha=normalized_sha,
                static_validation=static_report,
            )

        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else self._default_timeout_seconds
        )
        if repro_test_paths is not None:
            effective_repro_paths = list(repro_test_paths)
        else:
            _, effective_repro_paths = extract_test_only_workspace(workspace_state)

        stage_plan: tuple[tuple[TestStage, list[str]], ...] = (
            ("repro_base", effective_repro_paths),
            ("repro_patched", effective_repro_paths),
            ("regression", []),
        )
        artifacts: dict[TestStage, StageVerificationArtifact] = {}
        for stage, target_paths in stage_plan:
            result = await self._sandbox_adapter.run_tests(
                run_id=run_id,
                commit_sha=normalized_sha,
                stage=stage,
                test_paths=target_paths,
                pytest_args=self._pytest_args,
                timeout_seconds=effective_timeout,
                snapshot_root=snapshot_root,
                workspace_state=workspace_state,
            )
            artifacts[stage] = build_stage_artifact(
                stage=stage,
                result=result,
                test_paths=target_paths,
            )

        return evaluate_two_stage_verification(
            commit_sha=normalized_sha,
            static_validation=static_report,
            repro_base=artifacts["repro_base"],
            repro_patched=artifacts["repro_patched"],
            regression=artifacts["regression"],
        )
