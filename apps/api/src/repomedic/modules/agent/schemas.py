"""Strict Pydantic v2 input/output contracts for the 8 controlled RepoMedic tools."""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from repomedic.modules.evals.models import RetrievalMode
from repomedic.modules.indexing.snapshot_store import InvalidCommitShaError, validate_commit_sha

MAX_FILE_WINDOW_LINES: int = 250
MAX_FILE_READ_BYTES: int = 1_024 * 1_024
MAX_FILE_CONTENT_CHARS: int = 32_000
MAX_OUTPUT_TAIL_CHARS: int = 8_000

TestStage = Literal["repro_base", "repro_patched", "regression"]
AllowedCommand = Literal["pytest", "python -m py_compile", "git diff", "git status"]


def _validate_sha(value: str) -> str:
    try:
        return validate_commit_sha(value)
    except InvalidCommitShaError as exc:
        raise ValueError(str(exc)) from exc


def _validate_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("value must not be empty or whitespace-only")
    return value


CommitSha = Annotated[str, AfterValidator(_validate_sha)]
NonBlankStr = Annotated[str, AfterValidator(_validate_non_blank)]


class ToolName(StrEnum):
    """Exact 8 controlled tools defined in docs/SPEC.md §3."""

    SEARCH_CODE = "search_code"
    GET_FILE = "get_file"
    GET_SYMBOL = "get_symbol"
    GET_REFERENCES = "get_references"
    APPLY_PATCH = "apply_patch"
    INSPECT_DIFF = "inspect_diff"
    RUN_TESTS = "run_tests"
    RUN_COMMAND = "run_command"


class _ToolInputBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _ToolOutputBase(BaseModel):
    model_config = ConfigDict(frozen=True)


# 1. search_code -----------------------------------------------------------------


class SearchCodeInput(_ToolInputBase):
    """Input schema for commit-pinned hybrid/vector/lexical code search."""

    snapshot_id: uuid.UUID
    commit_sha: CommitSha
    query: NonBlankStr = Field(min_length=1, max_length=2_000)
    top_k: int = Field(default=10, ge=1, le=20)
    mode: RetrievalMode = RetrievalMode.HYBRID
    path_prefix: str | None = Field(default=None, max_length=512)


class SearchCodeHitOutput(_ToolOutputBase):
    """Single ranked code search hit with `<untrusted_data>`-wrapped snippet."""

    chunk_id: uuid.UUID
    file_path: str
    chunk_kind: str
    start_line: int
    end_line: int
    symbol_name: str | None
    qualified_name: str | None
    snippet: str
    rrf_score: float
    vector_rank: int | None
    lexical_rank: int | None
    vector_distance: float | None
    lexical_score: float | None


class SearchCodeOutput(_ToolOutputBase):
    """Output schema for `search_code`."""

    snapshot_id: uuid.UUID
    commit_sha: str
    requested_mode: RetrievalMode
    effective_mode: RetrievalMode
    degraded_to_lexical: bool
    hits: list[SearchCodeHitOutput]


# 2. get_file --------------------------------------------------------------------


class GetFileInput(_ToolInputBase):
    """Input schema for line-bounded read from a pinned snapshot."""

    snapshot_id: uuid.UUID
    commit_sha: CommitSha
    file_path: NonBlankStr = Field(min_length=1, max_length=512)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)

    @model_validator(mode="after")
    def _validate_line_window(self) -> GetFileInput:
        if self.end_line < self.start_line:
            raise ValueError(
                f"end_line ({self.end_line}) must be >= start_line ({self.start_line})"
            )
        window = self.end_line - self.start_line + 1
        if window > MAX_FILE_WINDOW_LINES:
            raise ValueError(
                f"Requested line window ({window}) exceeds maximum of {MAX_FILE_WINDOW_LINES} lines"
            )
        return self


class GetFileOutput(_ToolOutputBase):
    """Output schema for `get_file` with `<untrusted_data>`-wrapped content."""

    file_path: str
    commit_sha: str
    start_line: int
    end_line: int
    total_lines: int
    content: str
    truncated: bool


# 3. get_symbol ------------------------------------------------------------------


class GetSymbolInput(_ToolInputBase):
    """Input schema for commit-pinned AST symbol definition lookup."""

    snapshot_id: uuid.UUID
    commit_sha: CommitSha
    symbol_name: NonBlankStr = Field(min_length=1, max_length=256)
    file_path: str | None = Field(default=None, max_length=512)
    max_results: int = Field(default=10, ge=1, le=20)


class SymbolDefinitionOutput(_ToolOutputBase):
    """Single symbol definition with `<untrusted_data>`-wrapped code fields."""

    symbol_id: uuid.UUID
    symbol_name: str
    qualified_name: str | None
    symbol_kind: str
    file_path: str
    start_line: int
    end_line: int
    enclosing_symbol: str | None
    signature: str | None
    docstring: str | None
    body: str | None


class GetSymbolOutput(_ToolOutputBase):
    """Output schema for `get_symbol`."""

    definitions: list[SymbolDefinitionOutput]


# 4. get_references --------------------------------------------------------------


class GetReferencesInput(_ToolInputBase):
    """Input schema for commit-pinned symbol reference lookup."""

    snapshot_id: uuid.UUID
    commit_sha: CommitSha
    symbol_name: NonBlankStr = Field(min_length=1, max_length=256)
    max_results: int = Field(default=20, ge=1, le=50)


class SymbolReferenceOutput(_ToolOutputBase):
    """Single symbol reference with `<untrusted_data>`-wrapped context."""

    symbol_id: uuid.UUID
    symbol_name: str
    qualified_name: str | None
    symbol_kind: str
    file_path: str
    line: int
    end_line: int
    enclosing_symbol: str | None
    context: str | None


class GetReferencesOutput(_ToolOutputBase):
    """Output schema for `get_references`."""

    references: list[SymbolReferenceOutput]


# 5. apply_patch -----------------------------------------------------------------


class ApplyPatchInput(_ToolInputBase):
    """Input schema for staging a validated unified diff into isolated run state."""

    run_id: uuid.UUID
    commit_sha: CommitSha
    unified_diff: NonBlankStr = Field(min_length=1)
    target_files: list[str] = Field(min_length=1, max_length=10)
    rationale: NonBlankStr = Field(min_length=1, max_length=2_000)


class ApplyPatchOutput(_ToolOutputBase):
    """Output schema for `apply_patch`."""

    applied: bool
    files_changed: list[str]
    hunks_applied: int
    rejected_paths: list[str]
    validation_errors: list[str]
    diff_sha256: str


# 6. inspect_diff ----------------------------------------------------------------


class InspectDiffInput(_ToolInputBase):
    """Input schema for inspecting staged diff state for a run."""

    run_id: uuid.UUID
    commit_sha: CommitSha
    file_path: str | None = Field(default=None, max_length=512)


class InspectDiffOutput(_ToolOutputBase):
    """Output schema for `inspect_diff` with `<untrusted_data>`-wrapped diff."""

    diff: str
    files_changed: list[str]
    additions: int
    deletions: int
    protected_violations: list[str]


# 7. run_tests -------------------------------------------------------------------


class RunTestsInput(_ToolInputBase):
    """Input schema for running allowlisted Pytest targets inside the sandbox."""

    run_id: uuid.UUID
    commit_sha: CommitSha
    stage: TestStage
    test_paths: list[str] = Field(default_factory=list, max_length=50)
    pytest_args: list[str] = Field(default_factory=list, max_length=50)
    timeout_seconds: int = Field(default=60, ge=1, le=120)


class RunTestsOutput(_ToolOutputBase):
    """Output schema for `run_tests` with `<untrusted_data>`-wrapped log tails."""

    exit_code: int
    passed: int
    failed: int
    errors: int
    duration_ms: int
    stdout_tail: str
    stderr_tail: str
    timed_out: bool


# 8. run_command -----------------------------------------------------------------


class RunCommandInput(_ToolInputBase):
    """Input schema for running a strictly allowlisted diagnostic command."""

    run_id: uuid.UUID
    commit_sha: CommitSha
    command: AllowedCommand
    args: list[str] = Field(default_factory=list, max_length=50)
    timeout_seconds: int = Field(default=30, ge=1, le=60)


class RunCommandOutput(_ToolOutputBase):
    """Output schema for `run_command` with `<untrusted_data>`-wrapped log tails."""

    exit_code: int
    stdout_tail: str
    stderr_tail: str
    duration_ms: int
    timed_out: bool
