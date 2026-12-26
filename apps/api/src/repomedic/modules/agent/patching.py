"""Pure-Python static unified-diff validator and isolated in-memory workspace applier.

Never mutates `snapshot_root` and never executes `git` or any subprocess on the host OS.
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from repomedic.modules.indexing.snapshot_store import PathEscapeError, resolve_safe_path
from repomedic.modules.repos.models import DEFAULT_PROTECTED_PATHS

MAX_PATCH_BYTES: int = 100_000
MAX_PATCH_FILES: int = 10

_HUNK_HEADER_RE: re.Pattern[str] = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$"
)
_GLOB_CHARS: frozenset[str] = frozenset({"*", "?", "["})


class PatchValidationError(ValueError):
    """Raised internally when a unified diff cannot be parsed or applied cleanly."""


@dataclass(frozen=True, slots=True)
class ParsedHunk:
    """Single parsed unified-diff hunk with verified line counts."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    operations: tuple[tuple[str, str], ...]
    old_has_trailing_newline: bool
    new_has_trailing_newline: bool


@dataclass(frozen=True, slots=True)
class ParsedFilePatch:
    """Parsed unified-diff operations for a single file."""

    old_path: str | None
    new_path: str | None
    hunks: tuple[ParsedHunk, ...]


@dataclass(slots=True)
class RunWorkspaceState:
    """Isolated in-memory file overlay for a single run pinned to a read-only snapshot."""

    files: dict[str, str] = field(default_factory=dict)
    deleted_files: set[str] = field(default_factory=set)
    applied_diff_hashes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PatchApplicationOutcome:
    """Result of validating and atomically applying a unified diff to `RunWorkspaceState`."""

    applied: bool
    files_changed: list[str]
    hunks_applied: int
    rejected_paths: list[str]
    validation_errors: list[str]
    diff_sha256: str


@dataclass(frozen=True, slots=True)
class WorkspaceDiffSummary:
    """Computed unified diff and exact line statistics against read-only `snapshot_root`."""

    diff: str
    files_changed: list[str]
    additions: int
    deletions: int
    protected_violations: list[str]


def compute_diff_sha256(unified_diff: str) -> str:
    """Return lowercase SHA-256 hex digest of LF-normalized unified diff content."""
    normalized = unified_diff.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _normalize_rel_posix(raw_path: str) -> str:
    normalized = posixpath.normpath(raw_path.replace("\\", "/"))
    return PurePosixPath(normalized).as_posix()


def _resolve_canonical_rel(root_resolved: Path, raw_path: str) -> str:
    resolved = resolve_safe_path(root_resolved, raw_path)
    canonical_rel = resolved.relative_to(root_resolved).as_posix()
    if canonical_rel in ("", "."):
        raise PathEscapeError(
            f"Path must point inside snapshot root, not root itself: {raw_path!r}"
        )
    return canonical_rel


def _matches_protected_rule(norm_path: str, rule: str) -> bool:
    raw_rule = rule.strip().replace("\\", "/")
    is_dir_rule = raw_rule.endswith("/")
    norm_rule = _normalize_rel_posix(raw_rule)
    if not norm_rule or norm_rule == ".":
        return False

    path_lower = norm_path.lower()
    rule_lower = norm_rule.lower()
    basename = PurePosixPath(norm_path).name
    basename_lower = basename.lower()

    if is_dir_rule:
        return path_lower == rule_lower or path_lower.startswith(f"{rule_lower}/")

    if any(ch in rule_lower for ch in _GLOB_CHARS):
        if fnmatch.fnmatch(path_lower, rule_lower):
            return True
        if "/" not in rule_lower and fnmatch.fnmatch(basename_lower, rule_lower):
            return True
        return bool(rule_lower.startswith("**/") and fnmatch.fnmatch(path_lower, rule_lower[3:]))

    if path_lower == rule_lower or path_lower.startswith(f"{rule_lower}/"):
        return True
    return basename_lower == rule_lower or basename_lower.startswith(f"{rule_lower}.")


def is_protected_path(
    relative_path: str,
    extra_protected_paths: Sequence[str] = (),
) -> bool:
    """Return True if `relative_path` matches built-in or repository protected-path rules.

    Always blocks `.git` (including any path containing a `.git` segment), `.github/workflows/**`,
    `Dockerfile`, `Dockerfile.*`, `**/Dockerfile*`, `.env`, `.env.*`, and `**/.env*` regardless of
    repository configuration.
    """
    norm_path = _normalize_rel_posix(relative_path)
    norm_lower = norm_path.lower()
    parts_lower = tuple(part.lower() for part in PurePosixPath(norm_path).parts)
    basename_lower = PurePosixPath(norm_path).name.lower()

    # Non-negotiable built-in security denylist.
    if ".git" in parts_lower:
        return True
    if norm_lower == ".github/workflows" or norm_lower.startswith(".github/workflows/"):
        return True
    if basename_lower.startswith("dockerfile"):
        return True
    if basename_lower.startswith(".env"):
        return True

    combined_rules = (*DEFAULT_PROTECTED_PATHS, *extra_protected_paths)
    return any(_matches_protected_rule(norm_path, rule) for rule in combined_rules)


def _strip_diff_prefix(raw_header_path: str, *, expected_prefix: str) -> str | None:
    path_token = raw_header_path.split("\t", 1)[0].strip()
    if path_token == "/dev/null":
        return None
    if path_token.startswith(f"{expected_prefix}/"):
        return path_token[len(expected_prefix) + 1 :]
    return path_token


def _split_lines_with_nl(content: str) -> tuple[list[str], bool]:
    if not content:
        return [], False
    normalized = content.replace("\r\n", "\n")
    has_trailing_nl = normalized.endswith("\n")
    if has_trailing_nl:
        return normalized[:-1].split("\n"), True
    return normalized.split("\n"), False


def _join_lines_with_nl(lines: list[str], has_trailing_nl: bool) -> str:
    if not lines:
        return ""
    suffix = "\n" if has_trailing_nl else ""
    return "\n".join(lines) + suffix


def parse_unified_diff(unified_diff: str) -> list[ParsedFilePatch]:
    """Parse a unified diff into validated `ParsedFilePatch` records."""
    lines = unified_diff.replace("\r\n", "\n").split("\n")
    # Drop a single trailing empty element produced by a final newline.
    if lines and lines[-1] == "":
        lines.pop()

    file_patches: list[ParsedFilePatch] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]

        # Skip git metadata header lines while checking for unsupported operations.
        if line.startswith("diff --git "):
            idx += 1
            while idx < total and not lines[idx].startswith("--- ") and not lines[idx].startswith(
                "diff --git "
            ):
                meta = lines[idx]
                if meta.startswith(("GIT binary patch", "Binary files ")):
                    raise PatchValidationError("Binary patches are not allowed")
                if "120000" in meta and meta.startswith(
                    ("new file mode ", "old mode ", "new mode ")
                ):
                    raise PatchValidationError("Symlink mode changes are not allowed")
                idx += 1
            if idx >= total or lines[idx].startswith("diff --git "):
                continue
            line = lines[idx]

        if not line.startswith("--- "):
            if not line.strip():
                idx += 1
                continue
            raise PatchValidationError(f"Unexpected diff line outside file header: {line!r}")

        old_raw = line[4:]
        idx += 1
        if idx >= total or not lines[idx].startswith("+++ "):
            raise PatchValidationError(f"Missing '+++' header following '--- {old_raw}'")
        new_raw = lines[idx][4:]
        idx += 1

        old_path = _strip_diff_prefix(old_raw, expected_prefix="a")
        new_path = _strip_diff_prefix(new_raw, expected_prefix="b")
        if old_path is None and new_path is None:
            raise PatchValidationError("Diff entry cannot have /dev/null for both old and new")

        hunks: list[ParsedHunk] = []
        while idx < total and lines[idx].startswith("@@ "):
            header_match = _HUNK_HEADER_RE.fullmatch(lines[idx])
            if header_match is None:
                raise PatchValidationError(f"Malformed hunk header: {lines[idx]!r}")

            old_start = int(header_match.group(1))
            old_count = int(header_match.group(2)) if header_match.group(2) is not None else 1
            new_start = int(header_match.group(3))
            new_count = int(header_match.group(4)) if header_match.group(4) is not None else 1
            idx += 1

            ops: list[tuple[str, str]] = []
            seen_old = 0
            seen_new = 0
            old_no_nl = False
            new_no_nl = False
            last_op: str | None = None

            while idx < total and (seen_old < old_count or seen_new < new_count):
                hline = lines[idx]
                if hline == "\\ No newline at end of file":
                    if last_op in (" ", "-"):
                        old_no_nl = True
                    if last_op in (" ", "+"):
                        new_no_nl = True
                    idx += 1
                    continue
                if not hline:
                    if seen_old < old_count and seen_new < new_count:
                        ops.append((" ", ""))
                        seen_old += 1
                        seen_new += 1
                        last_op = " "
                        idx += 1
                        continue
                    raise PatchValidationError("Malformed empty line inside hunk")
                prefix = hline[0]
                text = hline[1:]
                if prefix == " ":
                    ops.append((" ", text))
                    seen_old += 1
                    seen_new += 1
                    last_op = " "
                elif prefix == "-":
                    ops.append(("-", text))
                    seen_old += 1
                    last_op = "-"
                elif prefix == "+":
                    ops.append(("+", text))
                    seen_new += 1
                    last_op = "+"
                else:
                    raise PatchValidationError(f"Invalid hunk line prefix: {hline!r}")
                idx += 1

            # Consume trailing "\ No newline at end of file" immediately following final line.
            if idx < total and lines[idx] == "\\ No newline at end of file":
                if last_op in (" ", "-"):
                    old_no_nl = True
                if last_op in (" ", "+"):
                    new_no_nl = True
                idx += 1

            if seen_old != old_count or seen_new != new_count:
                raise PatchValidationError(
                    f"Hunk line count mismatch: expected -{old_count}/+{new_count}, "
                    f"got -{seen_old}/+{seen_new}"
                )

            hunks.append(
                ParsedHunk(
                    old_start=old_start,
                    old_count=old_count,
                    new_start=new_start,
                    new_count=new_count,
                    operations=tuple(ops),
                    old_has_trailing_newline=not old_no_nl,
                    new_has_trailing_newline=not new_no_nl,
                )
            )

        if not hunks:
            label = new_path or old_path or "<unknown>"
            raise PatchValidationError(f"No hunks found for file {label!r}")

        file_patches.append(
            ParsedFilePatch(
                old_path=old_path,
                new_path=new_path,
                hunks=tuple(hunks),
            )
        )

    if not file_patches:
        raise PatchValidationError("Unified diff contains no file patches")
    return file_patches


def _read_current_file(
    snapshot_root: Path,
    workspace_state: RunWorkspaceState,
    norm_path: str,
) -> str | None:
    if norm_path in workspace_state.deleted_files:
        return None
    if norm_path in workspace_state.files:
        return workspace_state.files[norm_path]
    resolved = resolve_safe_path(snapshot_root, norm_path)
    if not resolved.exists():
        return None
    if not resolved.is_file():
        raise PatchValidationError(f"Target path is not a regular file: {norm_path!r}")
    raw = resolved.read_bytes()
    if b"\x00" in raw:
        raise PatchValidationError(f"Target file appears to be binary: {norm_path!r}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchValidationError(f"Target file is not valid UTF-8: {norm_path!r}") from exc


def _apply_hunks_to_content(
    path_label: str,
    original_content: str,
    hunks: tuple[ParsedHunk, ...],
) -> str:
    old_lines, old_has_trailing_nl = _split_lines_with_nl(original_content)
    new_lines: list[str] = []
    cursor = 0
    new_has_trailing_nl = old_has_trailing_nl

    for hunk_idx, hunk in enumerate(hunks, start=1):
        target_idx = max(hunk.old_start - 1, 0)
        if hunk.old_count == 0 and hunk.old_start == 0:
            target_idx = 0
        if target_idx < cursor:
            raise PatchValidationError(
                f"Overlapping hunk #{hunk_idx} in {path_label!r} at line {hunk.old_start}"
            )
        if target_idx > len(old_lines):
            raise PatchValidationError(
                f"Hunk #{hunk_idx} in {path_label!r} starts at line {hunk.old_start}, "
                f"beyond EOF ({len(old_lines)} lines)"
            )

        new_lines.extend(old_lines[cursor:target_idx])
        pos = target_idx
        for op, text in hunk.operations:
            if op == " ":
                if pos >= len(old_lines) or old_lines[pos] != text:
                    actual = old_lines[pos] if pos < len(old_lines) else "<EOF>"
                    raise PatchValidationError(
                        f"Hunk #{hunk_idx} context mismatch in {path_label!r} at line {pos + 1}: "
                        f"expected {text!r}, got {actual!r}"
                    )
                new_lines.append(text)
                pos += 1
            elif op == "-":
                if pos >= len(old_lines) or old_lines[pos] != text:
                    actual = old_lines[pos] if pos < len(old_lines) else "<EOF>"
                    raise PatchValidationError(
                        f"Hunk #{hunk_idx} deletion mismatch in {path_label!r} at line {pos + 1}: "
                        f"expected {text!r}, got {actual!r}"
                    )
                pos += 1
            elif op == "+":
                new_lines.append(text)

        cursor = pos
        if cursor == len(old_lines):
            new_has_trailing_nl = hunk.new_has_trailing_newline

    new_lines.extend(old_lines[cursor:])
    return _join_lines_with_nl(new_lines, new_has_trailing_nl)


def apply_unified_diff(
    *,
    snapshot_root: Path,
    workspace_state: RunWorkspaceState,
    unified_diff: str,
    target_files: Sequence[str],
    protected_paths: Sequence[str] = (),
) -> PatchApplicationOutcome:
    """Validate and atomically apply a unified diff strictly onto `workspace_state`.

    Leaves `workspace_state` completely unchanged if any validation check or hunk fails.
    """
    diff_sha = compute_diff_sha256(unified_diff)
    validation_errors: list[str] = []
    rejected_paths: set[str] = set()

    encoded_size = len(unified_diff.encode("utf-8"))
    if encoded_size > MAX_PATCH_BYTES:
        return PatchApplicationOutcome(
            applied=False,
            files_changed=[],
            hunks_applied=0,
            rejected_paths=[],
            validation_errors=[
                f"Patch size ({encoded_size} bytes) exceeds limit of {MAX_PATCH_BYTES} bytes"
            ],
            diff_sha256=diff_sha,
        )

    try:
        file_patches = parse_unified_diff(unified_diff)
    except PatchValidationError as exc:
        return PatchApplicationOutcome(
            applied=False,
            files_changed=[],
            hunks_applied=0,
            rejected_paths=[],
            validation_errors=[str(exc)],
            diff_sha256=diff_sha,
        )

    root_resolved = snapshot_root.resolve()
    declared_targets: set[str] = set()
    for raw_target in target_files:
        try:
            declared_targets.add(_resolve_canonical_rel(root_resolved, raw_target))
        except PathEscapeError as exc:
            rejected_paths.add(raw_target)
            validation_errors.append(f"Invalid target_files entry {raw_target!r}: {exc}")

    # Collect & validate all paths touched by the diff before touching staged state.
    touched_files: list[str] = []
    seen_targets: set[str] = set()
    normalized_patches: list[tuple[str | None, str | None, ParsedFilePatch]] = []

    for patch in file_patches:
        norm_old: str | None = None
        norm_new: str | None = None

        for raw_path, is_new in ((patch.old_path, False), (patch.new_path, True)):
            if raw_path is None:
                continue
            try:
                canonical_rel = _resolve_canonical_rel(root_resolved, raw_path)
            except PathEscapeError as exc:
                rejected_paths.add(raw_path)
                validation_errors.append(f"Unsafe path in diff {raw_path!r}: {exc}")
                continue

            if is_protected_path(canonical_rel, protected_paths):
                rejected_paths.add(canonical_rel)
                validation_errors.append(f"Protected path modification blocked: {canonical_rel}")
            if canonical_rel not in declared_targets:
                rejected_paths.add(canonical_rel)
                validation_errors.append(
                    f"Path {canonical_rel!r} is modified by diff but not declared in target_files"
                )
            if canonical_rel not in touched_files:
                touched_files.append(canonical_rel)
            if is_new:
                norm_new = canonical_rel
            else:
                norm_old = canonical_rel

        key_path = norm_new or norm_old
        if key_path is not None:
            if key_path in seen_targets:
                rejected_paths.add(key_path)
                validation_errors.append(f"Duplicate patch entry for path {key_path!r}")
            seen_targets.add(key_path)

        normalized_patches.append((norm_old, norm_new, patch))

    if len(touched_files) > MAX_PATCH_FILES:
        validation_errors.append(
            f"Patch touches {len(touched_files)} files, exceeding limit of {MAX_PATCH_FILES}"
        )

    if validation_errors:
        return PatchApplicationOutcome(
            applied=False,
            files_changed=[],
            hunks_applied=0,
            rejected_paths=sorted(rejected_paths),
            validation_errors=validation_errors,
            diff_sha256=diff_sha,
        )

    # Apply atomically onto a staged copy of workspace_state.
    staged_files = dict(workspace_state.files)
    staged_deleted = set(workspace_state.deleted_files)
    total_hunks = 0
    changed_paths: list[str] = []

    try:
        for norm_old, norm_new, patch in normalized_patches:
            if norm_old is None and norm_new is not None:
                # New file creation.
                if _read_current_file(snapshot_root, workspace_state, norm_new) is not None:
                    raise PatchValidationError(f"Cannot create {norm_new!r}: file already exists")
                if len(patch.hunks) != 1:
                    raise PatchValidationError(
                        f"New file creation for {norm_new!r} must contain exactly 1 hunk"
                    )
                hunk = patch.hunks[0]
                if hunk.old_start != 0 or hunk.old_count != 0:
                    raise PatchValidationError(
                        f"New file hunk for {norm_new!r} must start at -0,0"
                    )
                if any(op != "+" for op, _ in hunk.operations):
                    raise PatchValidationError(
                        f"New file hunk for {norm_new!r} may contain only '+' lines"
                    )
                created_lines = [text for _, text in hunk.operations]
                staged_files[norm_new] = _join_lines_with_nl(
                    created_lines,
                    hunk.new_has_trailing_newline,
                )
                staged_deleted.discard(norm_new)
                total_hunks += 1
                changed_paths.append(norm_new)
            elif norm_old is not None and norm_new is None:
                # File deletion.
                existing = _read_current_file(snapshot_root, workspace_state, norm_old)
                if existing is None:
                    raise PatchValidationError(f"Cannot delete missing file {norm_old!r}")
                remaining = _apply_hunks_to_content(norm_old, existing, patch.hunks)
                if remaining != "":
                    raise PatchValidationError(
                        f"Deletion diff for {norm_old!r} did not remove full file content"
                    )
                staged_files.pop(norm_old, None)
                staged_deleted.add(norm_old)
                total_hunks += len(patch.hunks)
                changed_paths.append(norm_old)
            elif norm_old is not None and norm_new is not None:
                existing = _read_current_file(snapshot_root, workspace_state, norm_old)
                if existing is None:
                    raise PatchValidationError(f"Cannot patch missing file {norm_old!r}")
                updated = _apply_hunks_to_content(norm_old, existing, patch.hunks)
                if norm_old != norm_new:
                    staged_files.pop(norm_old, None)
                    staged_deleted.add(norm_old)
                    changed_paths.append(norm_old)
                staged_files[norm_new] = updated
                staged_deleted.discard(norm_new)
                total_hunks += len(patch.hunks)
                changed_paths.append(norm_new)
    except (PatchValidationError, PathEscapeError) as exc:
        return PatchApplicationOutcome(
            applied=False,
            files_changed=[],
            hunks_applied=0,
            rejected_paths=sorted(rejected_paths),
            validation_errors=[str(exc)],
            diff_sha256=diff_sha,
        )

    workspace_state.files = staged_files
    workspace_state.deleted_files = staged_deleted
    workspace_state.applied_diff_hashes.append(diff_sha)

    return PatchApplicationOutcome(
        applied=True,
        files_changed=sorted(set(changed_paths)),
        hunks_applied=total_hunks,
        rejected_paths=[],
        validation_errors=[],
        diff_sha256=diff_sha,
    )


def _read_snapshot_file_or_empty(snapshot_root: Path, norm_path: str) -> tuple[bool, str]:
    resolved = resolve_safe_path(snapshot_root, norm_path)
    if not resolved.exists():
        return False, ""
    if not resolved.is_file():
        return False, ""
    return True, resolved.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")


def inspect_workspace_diff(
    *,
    snapshot_root: Path,
    workspace_state: RunWorkspaceState,
    protected_paths: Sequence[str] = (),
    file_path: str | None = None,
) -> WorkspaceDiffSummary:
    """Build unified diff and exact line stats comparing `workspace_state` to `snapshot_root`."""
    root_resolved = snapshot_root.resolve()
    all_paths = sorted(set(workspace_state.files) | workspace_state.deleted_files)
    if file_path is not None:
        target_norm = _resolve_canonical_rel(root_resolved, file_path)
        all_paths = [
            p for p in all_paths if _resolve_canonical_rel(root_resolved, p) == target_norm
        ]

    diff_chunks: list[str] = []
    files_changed: list[str] = []
    additions = 0
    deletions = 0
    protected_violations: list[str] = []

    for norm_path in all_paths:
        canonical_rel = _resolve_canonical_rel(root_resolved, norm_path)
        if is_protected_path(canonical_rel, protected_paths):
            protected_violations.append(canonical_rel)

        existed, old_text = _read_snapshot_file_or_empty(root_resolved, canonical_rel)
        deleted = norm_path in workspace_state.deleted_files
        new_text = "" if deleted else workspace_state.files.get(norm_path, old_text)

        if existed and not deleted and old_text == new_text:
            continue
        if not existed and deleted:
            continue

        old_lines, _ = _split_lines_with_nl(old_text)
        new_lines, _ = _split_lines_with_nl(new_text)

        fromfile = f"a/{canonical_rel}" if existed else "/dev/null"
        tofile = "/dev/null" if deleted else f"b/{canonical_rel}"

        udiff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=fromfile,
                tofile=tofile,
                lineterm="",
            )
        )
        if not udiff_lines and existed != (not deleted):
            udiff_lines = [f"--- {fromfile}", f"+++ {tofile}"]

        for line in udiff_lines:
            if line.startswith("+") and not line.startswith("+++ "):
                additions += 1
            elif line.startswith("-") and not line.startswith("--- "):
                deletions += 1

        if udiff_lines:
            diff_chunks.append("\n".join(udiff_lines))
        files_changed.append(canonical_rel)

    return WorkspaceDiffSummary(
        diff="\n".join(diff_chunks),
        files_changed=files_changed,
        additions=additions,
        deletions=deletions,
        protected_violations=sorted(protected_violations),
    )
