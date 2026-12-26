"""Structured Root-Cause Confidence Gate and deterministic pre-patch eligibility checks."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from repomedic.modules.agent.patching import is_protected_path
from repomedic.modules.indexing.snapshot_store import PathEscapeError, resolve_safe_path
from repomedic.modules.repos.models import DEFAULT_PROTECTED_PATHS
from repomedic.modules.runs.models import RunState

_CODE_FENCE_RE: re.Pattern[str] = re.compile(
    r"^```(?:json)?\s*\n?(.*?)\n?```$",
    re.DOTALL | re.IGNORECASE,
)


class ConfidenceAssessmentParseError(ValueError):
    """Raised when raw LLM text cannot be parsed into a valid `RootCauseAssessment`."""


def _validate_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("value must not be empty or whitespace-only")
    return value


def _validate_finite_score(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError(f"confidence score must be finite, got {value!r}")
    return value


_NonBlankStr = Annotated[str, AfterValidator(_validate_non_blank)]
_FiniteScore = Annotated[float, AfterValidator(_validate_finite_score)]


class EvidenceRef(BaseModel):
    """Pinned source-code evidence supporting a diagnosed root cause."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_path: _NonBlankStr = Field(min_length=1, max_length=512)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    symbol_name: str | None = Field(default=None, max_length=256)
    rationale: _NonBlankStr = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def _validate_line_span(self) -> EvidenceRef:
        if self.end_line < self.start_line:
            raise ValueError(
                f"end_line ({self.end_line}) must be >= start_line ({self.start_line})"
            )
        return self


class RootCauseAssessment(BaseModel):
    """Structured pre-patch diagnosis required by SPEC.md §4 Root-Cause Confidence Gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    root_cause: _NonBlankStr = Field(min_length=1, max_length=4_000)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=20)
    affected_files: list[str] = Field(default_factory=list, max_length=20)
    confidence_score: _FiniteScore = Field(ge=0.0, le=1.0)
    reproduction_plan: str = Field(default="", max_length=4_000)


class ConfidenceGateConfig(BaseModel):
    """Policy thresholds controlling whether a diagnosis may advance to `PATCHING`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_confidence_score: _FiniteScore = Field(default=0.70, ge=0.0, le=1.0)
    min_evidence_refs: int = Field(default=1, ge=1)
    require_affected_files: bool = True
    require_reproduction_plan: bool = True


class ConfidenceGateDecision(BaseModel):
    """Deterministic outcome of evaluating a `RootCauseAssessment` against gate policy."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    target_state: Literal[RunState.PATCHING, RunState.LOW_CONFIDENCE]
    assessment: RootCauseAssessment
    rejection_reasons: tuple[str, ...]

    def to_run_confidence_payload(self) -> dict[str, object]:
        """Serialize decision into JSON-compatible dict for `Run.confidence_payload`."""
        return {
            "passed": self.passed,
            "target_state": self.target_state.value,
            "rejection_reasons": list(self.rejection_reasons),
            "assessment": self.assessment.model_dump(mode="json"),
        }


def parse_root_cause_assessment(raw_text: str) -> RootCauseAssessment:
    """Parse raw LLM output (optionally wrapped in markdown JSON fences) strictly."""
    cleaned = raw_text.strip()
    if not cleaned:
        raise ConfidenceAssessmentParseError("Empty root-cause assessment response")

    match = _CODE_FENCE_RE.fullmatch(cleaned)
    if match is not None:
        cleaned = match.group(1).strip()

    try:
        decoded: object = json.loads(cleaned)
    except ValueError as exc:
        raise ConfidenceAssessmentParseError(
            f"Root-cause assessment is not valid JSON: {exc}"
        ) from None

    if not isinstance(decoded, dict):
        raise ConfidenceAssessmentParseError("Root-cause assessment JSON must be an object")

    try:
        return RootCauseAssessment.model_validate(decoded)
    except ValidationError as exc:
        raise ConfidenceAssessmentParseError(
            f"Root-cause assessment failed schema validation: {exc}"
        ) from None


def _validate_rel_path_syntax(raw_path: str) -> str:
    if not raw_path or not raw_path.strip() or "\x00" in raw_path:
        raise PathEscapeError(f"Unsafe empty or NUL-containing path: {raw_path!r}")
    if (
        raw_path.startswith(("/", "\\"))
        or PurePosixPath(raw_path).is_absolute()
        or PureWindowsPath(raw_path).is_absolute()
    ):
        raise PathEscapeError(f"Absolute path is not allowed: {raw_path!r}")
    posix_parts = PurePosixPath(raw_path.replace("\\", "/")).parts
    win_parts = PureWindowsPath(raw_path).parts
    if ".." in posix_parts or ".." in win_parts:
        raise PathEscapeError(f"Path traversal ('..') is not allowed: {raw_path!r}")
    canonical = PurePosixPath(raw_path.replace("\\", "/")).as_posix()
    if canonical in ("", "."):
        raise PathEscapeError(f"Path must point to a file inside repository root: {raw_path!r}")
    return canonical


def _resolve_gate_path(raw_path: str, root_resolved: Path | None) -> tuple[str, Path | None]:
    if root_resolved is None:
        return _validate_rel_path_syntax(raw_path), None
    resolved = resolve_safe_path(root_resolved, raw_path)
    canonical = resolved.relative_to(root_resolved).as_posix()
    if canonical in ("", "."):
        raise PathEscapeError(
            f"Path must point inside snapshot root, not root itself: {raw_path!r}"
        )
    return canonical, resolved


def evaluate_confidence_gate(
    assessment: RootCauseAssessment,
    *,
    config: ConfidenceGateConfig | None = None,
    protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
    snapshot_root: Path | None = None,
) -> ConfidenceGateDecision:
    """Evaluate all deterministic Confidence Gate checks, failing closed to `LOW_CONFIDENCE`."""
    effective_config = config if config is not None else ConfidenceGateConfig()
    root_resolved = snapshot_root.resolve() if snapshot_root is not None else None
    reasons: list[str] = []

    if assessment.confidence_score < effective_config.min_confidence_score:
        reasons.append(
            f"Confidence score {assessment.confidence_score:.2f} is below minimum "
            f"{effective_config.min_confidence_score:.2f}"
        )

    if len(assessment.evidence_refs) < effective_config.min_evidence_refs:
        reasons.append(
            f"Insufficient evidence_refs: {len(assessment.evidence_refs)} < "
            f"{effective_config.min_evidence_refs}"
        )

    if effective_config.require_affected_files and not assessment.affected_files:
        reasons.append("affected_files must not be empty")

    for raw_path in assessment.affected_files:
        try:
            canonical, _ = _resolve_gate_path(raw_path, root_resolved)
        except PathEscapeError as exc:
            reasons.append(f"Unsafe affected_files entry {raw_path!r}: {exc}")
            continue
        if is_protected_path(canonical, protected_paths):
            reasons.append(f"Protected path in affected_files is not allowed: {canonical}")

    if effective_config.require_reproduction_plan and not assessment.reproduction_plan.strip():
        reasons.append("reproduction_plan must not be empty or whitespace-only")

    for ref in assessment.evidence_refs:
        try:
            canonical, resolved = _resolve_gate_path(ref.file_path, root_resolved)
        except PathEscapeError as exc:
            reasons.append(f"Unsafe evidence_ref path {ref.file_path!r}: {exc}")
            continue
        if resolved is not None and (not resolved.exists() or not resolved.is_file()):
            reasons.append(f"Evidence file does not exist in snapshot: {canonical}")

    if reasons:
        return ConfidenceGateDecision(
            passed=False,
            target_state=RunState.LOW_CONFIDENCE,
            assessment=assessment,
            rejection_reasons=tuple(reasons),
        )
    return ConfidenceGateDecision(
        passed=True,
        target_state=RunState.PATCHING,
        assessment=assessment,
        rejection_reasons=(),
    )
