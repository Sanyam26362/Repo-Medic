"""Strict Pydantic v2 contracts and I/O helpers for Phase 8 benchmark datasets."""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from repomedic.modules.indexing.snapshot_store import InvalidCommitShaError, validate_commit_sha

BenchmarkSource = Literal["curated", "swebench_lite"]

_CASE_ID_RE: re.Pattern[str] = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class DatasetValidationError(ValueError):
    """Raised when a benchmark dataset manifest fails schema or invariant validation."""


def _validate_non_empty_text(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty string")
    return cleaned


def _validate_relative_posix_path(raw_path: str, field_name: str) -> str:
    if not raw_path or "\x00" in raw_path:
        raise ValueError(f"{field_name} entry must be a non-empty path without NUL bytes")
    if "\\" in raw_path:
        raise ValueError(f"{field_name} entry must use POSIX '/' separators: {raw_path!r}")
    if (
        raw_path.startswith("/")
        or PurePosixPath(raw_path).is_absolute()
        or PureWindowsPath(raw_path).is_absolute()
        or bool(PureWindowsPath(raw_path).drive)
    ):
        raise ValueError(f"{field_name} entry must be a relative path: {raw_path!r}")
    parts = PurePosixPath(raw_path).parts
    if not parts or parts == (".",) or ".." in parts:
        raise ValueError(f"{field_name} entry must not traverse or point to root: {raw_path!r}")
    normalized = PurePosixPath(raw_path).as_posix()
    if normalized in ("", ".") or normalized.startswith("/"):
        raise ValueError(f"{field_name} entry is invalid: {raw_path!r}")
    return normalized


def _validate_pytest_target(raw_target: str, field_name: str) -> str:
    if not raw_target or "\x00" in raw_target:
        raise ValueError(f"{field_name} entry must be a non-empty pytest target")
    if raw_target.startswith("-"):
        raise ValueError(f"{field_name} entry must not start with '-': {raw_target!r}")
    file_part, sep, node_part = raw_target.partition("::")
    clean_file = _validate_relative_posix_path(file_part, field_name)
    if sep:
        if not node_part or node_part.strip() != node_part:
            raise ValueError(f"{field_name} node ID is malformed: {raw_target!r}")
        return f"{clean_file}::{node_part}"
    return clean_file


class BenchmarkCase(BaseModel):
    """Immutable single benchmark task pinned to an exact repository commit SHA."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    source: BenchmarkSource
    repo_slug: str
    repo_url: str | None = None
    commit_sha: str
    issue_number: int = Field(ge=1)
    issue_title: str
    issue_body: str
    category: str
    ground_truth_files: list[str] = Field(min_length=1)
    ground_truth_symbols: list[str] = Field(min_length=1)
    fail_to_pass_tests: list[str] = Field(min_length=1)
    pass_to_pass_tests: list[str] = Field(default_factory=list)
    gold_patch: str | None = None
    repro_test_patch: str | None = None
    metadata: dict[str, object] = Field(default_factory=dict)

    @field_validator("case_id")
    @classmethod
    def _validate_case_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or _CASE_ID_RE.fullmatch(cleaned) is None:
            raise ValueError(
                f"Invalid case_id {value!r}: expected lowercase slug matching [a-z0-9][a-z0-9._-]*"
            )
        return cleaned

    @field_validator("repo_slug", "issue_title", "issue_body", "category")
    @classmethod
    def _validate_required_strings(cls, value: str, info: object) -> str:
        field_name = getattr(info, "field_name", None) or "field"
        return _validate_non_empty_text(value, str(field_name))

    @field_validator("repo_url")
    @classmethod
    def _validate_repo_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("commit_sha")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        try:
            return validate_commit_sha(value)
        except InvalidCommitShaError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("ground_truth_files")
    @classmethod
    def _validate_gt_files(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("ground_truth_files must not be empty")
        return [_validate_relative_posix_path(v, "ground_truth_files") for v in values]

    @field_validator("ground_truth_symbols")
    @classmethod
    def _validate_gt_symbols(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("ground_truth_symbols must not be empty")
        return [_validate_non_empty_text(v, "ground_truth_symbols") for v in values]

    @field_validator("fail_to_pass_tests")
    @classmethod
    def _validate_f2p(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("fail_to_pass_tests must not be empty")
        return [_validate_pytest_target(v, "fail_to_pass_tests") for v in values]

    @field_validator("pass_to_pass_tests")
    @classmethod
    def _validate_p2p(cls, values: list[str]) -> list[str]:
        return [_validate_pytest_target(v, "pass_to_pass_tests") for v in values]


class BenchmarkDataset(BaseModel):
    """Versioned collection of uniquely identified benchmark cases."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    dataset_name: str
    description: str
    cases: list[BenchmarkCase] = Field(min_length=1)

    @field_validator("dataset_name", "description")
    @classmethod
    def _validate_header_text(cls, value: str, info: object) -> str:
        field_name = getattr(info, "field_name", None) or "field"
        return _validate_non_empty_text(value, str(field_name))

    @model_validator(mode="after")
    def _validate_unique_case_ids(self) -> BenchmarkDataset:
        seen: set[str] = set()
        duplicates: list[str] = []
        for case in self.cases:
            if case.case_id in seen:
                duplicates.append(case.case_id)
            seen.add(case.case_id)
        if duplicates:
            dup_str = ", ".join(sorted(set(duplicates)))
            raise ValueError(f"Duplicate case_id values in dataset: {dup_str}")
        return self


def load_benchmark_dataset(path: Path) -> BenchmarkDataset:
    """Load and strictly validate a `BenchmarkDataset` JSON manifest from disk."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DatasetValidationError(f"Failed to read dataset file {path}: {exc}") from exc
    try:
        payload: object = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise DatasetValidationError(f"Malformed JSON in dataset file {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise DatasetValidationError(
            f"Dataset manifest {path} must be a JSON object, got {type(payload).__name__}"
        )
    try:
        return BenchmarkDataset.model_validate(payload)
    except ValidationError as exc:
        raise DatasetValidationError(f"Invalid dataset manifest {path}: {exc}") from exc


def save_benchmark_dataset(dataset: BenchmarkDataset, path: Path) -> None:
    """Serialize a `BenchmarkDataset` as canonical sorted JSON with LF line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(
        dataset.model_dump(mode="json"),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(rendered)
        handle.write("\n")


def filter_benchmark_cases(
    dataset: BenchmarkDataset,
    *,
    source: BenchmarkSource | None = None,
    category: str | None = None,
    case_ids: Collection[str] | None = None,
    limit: int | None = None,
) -> list[BenchmarkCase]:
    """Filter benchmark cases by source, category, explicit IDs, and optional limit."""
    if limit is not None and limit < 0:
        raise ValueError(f"limit must be >= 0, got {limit}")
    id_filter = frozenset(case_ids) if case_ids is not None else None
    result: list[BenchmarkCase] = []
    for case in dataset.cases:
        if source is not None and case.source != source:
            continue
        if category is not None and case.category != category:
            continue
        if id_filter is not None and case.case_id not in id_filter:
            continue
        result.append(case)
        if limit is not None and len(result) >= limit:
            break
    return result
