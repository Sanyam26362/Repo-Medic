"""Deterministic parser for pytest summary counts."""

from __future__ import annotations

import re

_ANSI_RE: re.Pattern[str] = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PASSED_RE: re.Pattern[str] = re.compile(r"\b(\d+)\s+passed\b")
_FAILED_RE: re.Pattern[str] = re.compile(r"\b(\d+)\s+failed\b")
_ERROR_RE: re.Pattern[str] = re.compile(r"\b(\d+)\s+errors?\b")
_SUMMARY_TIME_RE: re.Pattern[str] = re.compile(r"\bin\s+\d+(?:\.\d+)?s\b")
_COLLECTION_INTERRUPT_RE: re.Pattern[str] = re.compile(
    r"Interrupted:\s+(\d+)\s+errors?\s+during\s+collection",
    re.IGNORECASE,
)
_ERROR_COLLECTING_RE: re.Pattern[str] = re.compile(r"^ERROR collecting\b", re.MULTILINE)


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _extract_counts(line: str) -> tuple[int, int, int] | None:
    passed_match = _PASSED_RE.search(line)
    failed_match = _FAILED_RE.search(line)
    error_match = _ERROR_RE.search(line)
    if passed_match is None and failed_match is None and error_match is None:
        return None
    passed = int(passed_match.group(1)) if passed_match is not None else 0
    failed = int(failed_match.group(1)) if failed_match is not None else 0
    errors = int(error_match.group(1)) if error_match is not None else 0
    return passed, failed, errors


def parse_pytest_counts(
    stdout: str,
    stderr: str,
    *,
    exit_code: int,
) -> tuple[int, int, int]:
    """Extract `(passed, failed, errors)` deterministically from pytest stdout/stderr."""
    cleaned_stdout = _strip_ansi(stdout)
    cleaned_stderr = _strip_ansi(stderr)
    combined = "\n".join(part for part in (cleaned_stdout, cleaned_stderr) if part)
    lines = combined.splitlines()

    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if "no tests ran" in stripped.lower():
            return 0, 0, 0
        interrupt_match = _COLLECTION_INTERRUPT_RE.search(stripped)
        if interrupt_match is not None:
            return 0, 0, int(interrupt_match.group(1))
        if _SUMMARY_TIME_RE.search(stripped) is None:
            continue
        counts = _extract_counts(stripped)
        if counts is not None:
            return counts

    if exit_code == 5:
        return 0, 0, 0

    collecting_errors = len(_ERROR_COLLECTING_RE.findall(combined))
    if collecting_errors > 0:
        return 0, 0, collecting_errors

    for line in reversed(lines):
        counts = _extract_counts(line)
        if counts is not None:
            return counts

    return 0, 0, 0
