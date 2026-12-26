"""Pure deterministic builders for branch names, commit messages, PR titles, and PR bodies."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal

from repomedic.modules.agent.pricing import COST_QUANTUM
from repomedic.modules.indexing.snapshot_store import validate_commit_sha
from repomedic.modules.sandbox.verifier import StageVerificationArtifact, VerificationReport

MAX_PR_BODY_CHARS: int = 60_000
MAX_PR_TITLE_CHARS: int = 120
MAX_DIFF_PREVIEW_CHARS: int = 20_000
MAX_LOG_PREVIEW_CHARS: int = 4_000
MAX_PROSE_PREVIEW_CHARS: int = 4_000
MAX_LIST_ITEMS: int = 50

_UNTRUSTED_OPEN_TAG_RE: re.Pattern[str] = re.compile(
    r"<\s*untrusted_data(?:\s+source\s*=\s*(?:\"[^\"]*\"|'[^']*'))?\s*>",
    re.IGNORECASE,
)
_UNTRUSTED_CLOSE_TAG_RE: re.Pattern[str] = re.compile(
    r"<\s*/\s*untrusted_data\s*>",
    re.IGNORECASE,
)
_CONTROL_CHARS_RE: re.Pattern[str] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BACKTICK_RUN_RE: re.Pattern[str] = re.compile(r"`+")


def _validate_issue_number(issue_number: int) -> int:
    if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number < 1:
        raise ValueError(f"issue_number must be a positive integer, got {issue_number!r}")
    return issue_number


def _clean_single_line(text: str) -> str:
    collapsed = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return re.sub(r"\s+", " ", collapsed).strip()


def _strip_untrusted_wrappers(text: str) -> str:
    no_ctrl = _CONTROL_CHARS_RE.sub("", text)
    without_open = _UNTRUSTED_OPEN_TAG_RE.sub("", no_ctrl)
    return _UNTRUSTED_CLOSE_TAG_RE.sub("", without_open)


def _inline_code_span(text: str) -> str:
    cleaned = _clean_single_line(_strip_untrusted_wrappers(text))
    if not cleaned:
        return "`(empty)`"
    runs = _BACKTICK_RUN_RE.findall(cleaned)
    delim = "`" * (max((len(run) for run in runs), default=0) + 1)
    if cleaned.startswith("`") or cleaned.endswith("`"):
        return f"{delim} {cleaned} {delim}"
    return f"{delim}{cleaned}{delim}"


def _bounded_text(text: str, *, max_chars: int, from_tail: bool = False) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    marker = "... [truncated] ...\n" if from_tail else "\n... [truncated] ..."
    if max_chars <= len(marker):
        return text[-max_chars:] if from_tail else text[:max_chars]
    budget = max_chars - len(marker)
    if from_tail:
        return f"{marker}{text[-budget:]}"
    return f"{text[:budget]}{marker}"


def _fenced_block(content: str, *, language: str = "", max_chars: int, from_tail: bool) -> str:
    cleaned = _strip_untrusted_wrappers(content).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = cleaned.strip("\n")
    if not cleaned:
        cleaned = "(no output)"
    bounded = _bounded_text(cleaned, max_chars=max_chars, from_tail=from_tail)
    runs = _BACKTICK_RUN_RE.findall(bounded)
    fence = "`" * max(3, max((len(run) for run in runs), default=0) + 1)
    return f"{fence}{language}\n{bounded}\n{fence}"


def _truncate_with_ellipsis(text: str, *, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return f"{text[: max_chars - 3].rstrip()}..."


def build_branch_name(issue_number: int, run_id: uuid.UUID) -> str:
    """Return deterministic RepoMedic branch name `repomedic/issue-{n}-{run_id[:8]}`."""
    validated_issue = _validate_issue_number(issue_number)
    return f"repomedic/issue-{validated_issue}-{run_id.hex[:8]}"


def build_pr_title(*, issue_number: int, issue_title: str) -> str:
    """Build a clean single-line PR title bounded to `MAX_PR_TITLE_CHARS`."""
    validated_issue = _validate_issue_number(issue_number)
    cleaned = _clean_single_line(_strip_untrusted_wrappers(issue_title)) or "Automated fix"
    return _truncate_with_ellipsis(
        f"fix(#{validated_issue}): {cleaned}",
        max_chars=MAX_PR_TITLE_CHARS,
    )


def build_commit_message(
    *,
    issue_number: int,
    issue_title: str,
    run_id: uuid.UUID,
    commit_sha: str,
) -> str:
    """Build a structured commit message pinned to issue, run_id, and base commit_sha."""
    validated_issue = _validate_issue_number(issue_number)
    normalized_sha = validate_commit_sha(commit_sha)
    cleaned = _clean_single_line(_strip_untrusted_wrappers(issue_title)) or "Automated fix"
    subject = _truncate_with_ellipsis(
        f"fix(#{validated_issue}): {cleaned}",
        max_chars=MAX_PR_TITLE_CHARS,
    )
    return (
        f"{subject}\n\n"
        f"Fixes #{validated_issue}\n"
        f"RepoMedic-Run-ID: {run_id}\n"
        f"RepoMedic-Base-Commit: {normalized_sha}\n"
    )


def _format_stage_row(label: str, artifact: StageVerificationArtifact) -> str:
    verdict = "PASS" if artifact.passed_stage else "FAIL"
    exit_code = str(artifact.exit_code) if artifact.exit_code is not None else "n/a"
    return (
        f"| {_inline_code_span(label)} | {verdict} | `{exit_code}` | "
        f"`{artifact.passed}` | `{artifact.failed}` | `{artifact.errors}` | "
        f"`{artifact.duration_ms}ms` |"
    )


def _format_stage_details(
    title: str,
    artifact: StageVerificationArtifact,
    *,
    max_log_chars: int,
) -> str:
    stdout_block = _fenced_block(
        artifact.stdout_tail,
        language="text",
        max_chars=max_log_chars,
        from_tail=True,
    )
    stderr_block = _fenced_block(
        artifact.stderr_tail,
        language="text",
        max_chars=max_log_chars,
        from_tail=True,
    )
    return (
        f"<details>\n"
        f"<summary>{title} logs</summary>\n\n"
        f"**Verdict reason:** {_inline_code_span(artifact.verdict_reason)}\n\n"
        f"**stdout:**\n{stdout_block}\n\n"
        f"**stderr:**\n{stderr_block}\n"
        f"</details>"
    )


def _render_confidence_section(
    confidence_payload: Mapping[str, object] | None,
    *,
    max_prose_chars: int,
) -> str:
    if not confidence_payload:
        return "## Root-Cause & Confidence Assessment\n\n_Not available._"

    nested_assessment = confidence_payload.get("assessment")
    source: Mapping[str, object] = (
        nested_assessment if isinstance(nested_assessment, Mapping) else confidence_payload
    )

    raw_score = source.get("confidence_score")
    score_str = (
        f"`{raw_score:.2f}`"
        if not isinstance(raw_score, bool) and isinstance(raw_score, (int, float))
        else "`n/a`"
    )

    raw_root_cause = source.get("root_cause")
    root_cause_text = str(raw_root_cause) if raw_root_cause is not None else "(not provided)"

    raw_plan = source.get("reproduction_plan")
    plan_text = str(raw_plan) if raw_plan is not None else "(not provided)"

    raw_files = source.get("affected_files")
    file_items: list[str] = []
    if isinstance(raw_files, Sequence) and not isinstance(raw_files, (str, bytes)):
        for item in raw_files[:MAX_LIST_ITEMS]:
            file_items.append(f"- {_inline_code_span(str(item))}")
    affected_block = "\n".join(file_items) if file_items else "- `(none)`"

    raw_evidence = source.get("evidence_refs")
    evidence_items: list[str] = []
    if isinstance(raw_evidence, Sequence) and not isinstance(raw_evidence, (str, bytes)):
        for ref in raw_evidence[:MAX_LIST_ITEMS]:
            if isinstance(ref, Mapping):
                fpath = str(ref.get("file_path", "unknown"))
                symbol = ref.get("symbol_name")
                line_start = ref.get("start_line")
                line_end = ref.get("end_line")
                label = fpath
                if line_start is not None:
                    label = (
                        f"{label}:{line_start}-{line_end}"
                        if line_end is not None
                        else f"{label}:{line_start}"
                    )
                if symbol:
                    label = f"{label} ({symbol})"
                rationale = ref.get("rationale") or ref.get("summary")
                if rationale:
                    label = f"{label} — {rationale}"
                evidence_items.append(f"- {_inline_code_span(label)}")
            else:
                evidence_items.append(f"- {_inline_code_span(str(ref))}")
    evidence_block = "\n".join(evidence_items) if evidence_items else "- `(none)`"

    root_cause_block = _fenced_block(
        root_cause_text,
        language="text",
        max_chars=max_prose_chars,
        from_tail=False,
    )
    plan_block = _fenced_block(
        plan_text,
        language="text",
        max_chars=max_prose_chars,
        from_tail=False,
    )

    return (
        "## Root-Cause & Confidence Assessment\n\n"
        f"- **Confidence score:** {score_str}\n\n"
        "**Root cause:**\n"
        f"{root_cause_block}\n\n"
        "**Evidence references:**\n"
        f"{evidence_block}\n\n"
        "**Affected files:**\n"
        f"{affected_block}\n\n"
        "**Reproduction plan:**\n"
        f"{plan_block}"
    )


def _assemble_pr_body(
    *,
    issue_number: int,
    issue_title: str,
    run_id: uuid.UUID,
    patch_id: uuid.UUID,
    commit_sha: str,
    files_changed: Sequence[str],
    diff_sha256: str,
    unified_diff: str,
    verification_report: VerificationReport,
    confidence_payload: Mapping[str, object] | None,
    steps_used: int,
    tokens_used: int,
    cost_usd: Decimal,
    max_diff_chars: int,
    max_log_chars: int,
    max_prose_chars: int,
) -> str:
    static = verification_report.static_validation
    safe_title = _inline_code_span(issue_title)
    f2p_verdict = "PASS" if verification_report.fail_to_pass_passed else "FAIL"
    p2p_verdict = "PASS" if verification_report.pass_to_pass_passed else "FAIL"
    overall_verdict = "PASS" if verification_report.overall_passed else "FAIL"
    summary_section = (
        "## Summary\n\n"
        f"Fixes #{issue_number} ({safe_title}).\n\n"
        f"- **Pinned base commit:** `{commit_sha}`\n"
        f"- **Fail-to-Pass verdict:** `{f2p_verdict}`\n"
        f"- **Pass-to-Pass verdict:** `{p2p_verdict}`\n"
        f"- **Overall verification:** `{overall_verdict}`"
    )

    confidence_section = _render_confidence_section(
        confidence_payload,
        max_prose_chars=max_prose_chars,
    )

    unique_files = list(files_changed)
    file_bullets = "\n".join(
        f"- {_inline_code_span(path)}" for path in unique_files[:MAX_LIST_ITEMS]
    ) or "- `(none)`"
    if len(unique_files) > MAX_LIST_ITEMS:
        file_bullets = f"{file_bullets}\n- `... (+{len(unique_files) - MAX_LIST_ITEMS} more)`"
    diff_block = _fenced_block(
        unified_diff,
        language="diff",
        max_chars=max_diff_chars,
        from_tail=False,
    )
    diff_section = (
        "## Diff Summary\n\n"
        f"- **Files changed ({len(unique_files)}):**\n"
        f"{file_bullets}\n"
        f"- **Additions:** `+{static.additions}` | **Deletions:** `-{static.deletions}`\n"
        f"- **Diff SHA-256:** `{diff_sha256}`\n\n"
        f"{diff_block}"
    )

    table_header = (
        "| Stage | Verdict | Exit | Passed | Failed | Errors | Duration |\n"
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |"
    )
    f2p_rows = "\n".join(
        [
            _format_stage_row("repro_base (Fail-to-Pass)", verification_report.repro_base),
            _format_stage_row("repro_patched (Fail-to-Pass)", verification_report.repro_patched),
        ]
    )
    p2p_rows = _format_stage_row("regression (Pass-to-Pass)", verification_report.regression)
    repro_base_details = _format_stage_details(
        "repro_base",
        verification_report.repro_base,
        max_log_chars=max_log_chars,
    )
    repro_patched_details = _format_stage_details(
        "repro_patched",
        verification_report.repro_patched,
        max_log_chars=max_log_chars,
    )
    regression_details = _format_stage_details(
        "regression",
        verification_report.regression,
        max_log_chars=max_log_chars,
    )
    verification_section = (
        "## Two-Stage Verification Evidence\n\n"
        f"{table_header}\n"
        f"{f2p_rows}\n"
        f"{p2p_rows}\n\n"
        f"{repro_base_details}\n\n"
        f"{repro_patched_details}\n\n"
        f"{regression_details}"
    )

    quantized_cost = cost_usd.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)
    audit_section = (
        "## Audit Trail\n\n"
        "| Field | Value |\n"
        "| :--- | :--- |\n"
        f"| Run ID | `{run_id}` |\n"
        f"| Patch ID | `{patch_id}` |\n"
        f"| Pinned Commit SHA | `{commit_sha}` |\n"
        f"| Steps Used | `{steps_used}` |\n"
        f"| Tokens Used | `{tokens_used}` |\n"
        f"| Cost (USD) | `${quantized_cost}` |"
    )

    return "\n\n".join(
        [
            summary_section,
            confidence_section,
            diff_section,
            verification_section,
            audit_section,
        ]
    )


def build_pr_body(
    *,
    issue_number: int,
    issue_title: str,
    run_id: uuid.UUID,
    patch_id: uuid.UUID,
    commit_sha: str,
    files_changed: Sequence[str],
    diff_sha256: str,
    unified_diff: str,
    verification_report: VerificationReport,
    confidence_payload: Mapping[str, object] | None,
    steps_used: int,
    tokens_used: int,
    cost_usd: Decimal,
) -> str:
    """Render a safe, evidence-backed Markdown PR body strictly `<= MAX_PR_BODY_CHARS`."""
    validated_issue = _validate_issue_number(issue_number)
    normalized_sha = validate_commit_sha(commit_sha)

    # Progressively tighten preview budgets if needed to stay safely below GitHub's 65,536 limit.
    budgets: tuple[tuple[int, int, int], ...] = (
        (MAX_DIFF_PREVIEW_CHARS, MAX_LOG_PREVIEW_CHARS, MAX_PROSE_PREVIEW_CHARS),
        (10_000, 2_000, 2_000),
        (4_000, 1_000, 1_000),
        (1_500, 400, 400),
        (500, 150, 150),
    )
    body = ""
    for diff_cap, log_cap, prose_cap in budgets:
        body = _assemble_pr_body(
            issue_number=validated_issue,
            issue_title=issue_title,
            run_id=run_id,
            patch_id=patch_id,
            commit_sha=normalized_sha,
            files_changed=files_changed,
            diff_sha256=diff_sha256,
            unified_diff=unified_diff,
            verification_report=verification_report,
            confidence_payload=confidence_payload,
            steps_used=steps_used,
            tokens_used=tokens_used,
            cost_usd=cost_usd,
            max_diff_chars=diff_cap,
            max_log_chars=log_cap,
            max_prose_chars=prose_cap,
        )
        if len(body) <= MAX_PR_BODY_CHARS:
            return body

    # Final hard safety cap if list items alone push the body above MAX_PR_BODY_CHARS.
    suffix = "\n\n_Body truncated to stay within GitHub PR size limits._"
    return f"{body[: MAX_PR_BODY_CHARS - len(suffix)]}{suffix}"
