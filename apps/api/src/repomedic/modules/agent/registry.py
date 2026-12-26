"""Controlled 8-tool registry enforcing schemas, pinning, framing, and safety gates."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repomedic.modules.agent.framing import truncate_text, wrap_untrusted_data
from repomedic.modules.agent.patching import (
    RunWorkspaceState,
    apply_unified_diff,
    inspect_workspace_diff,
)
from repomedic.modules.agent.sandbox_adapter import (
    SandboxAdapter,
    validate_command_args,
    validate_pytest_invocation,
)
from repomedic.modules.agent.schemas import (
    MAX_FILE_CONTENT_CHARS,
    MAX_FILE_READ_BYTES,
    MAX_OUTPUT_TAIL_CHARS,
    ApplyPatchInput,
    ApplyPatchOutput,
    GetFileInput,
    GetFileOutput,
    GetReferencesInput,
    GetReferencesOutput,
    GetSymbolInput,
    GetSymbolOutput,
    InspectDiffInput,
    InspectDiffOutput,
    RunCommandInput,
    RunCommandOutput,
    RunTestsInput,
    RunTestsOutput,
    SearchCodeHitOutput,
    SearchCodeInput,
    SearchCodeOutput,
    SymbolDefinitionOutput,
    SymbolReferenceOutput,
    ToolName,
)
from repomedic.modules.indexing.embeddings import EmbeddingProvider
from repomedic.modules.indexing.retrieval import get_references, get_symbol, search_code
from repomedic.modules.indexing.snapshot_store import resolve_safe_path, validate_commit_sha
from repomedic.modules.repos.models import DEFAULT_PROTECTED_PATHS


class ToolRegistryError(Exception):
    """Base exception for ToolRegistry dispatch, pinning, and permission failures."""


class UnknownToolError(ToolRegistryError):
    """Raised when attempting to execute a tool name outside the 8 controlled tools."""


class ToolPinMismatchError(ToolRegistryError):
    """Raised when input commit_sha, snapshot_id, or run_id mismatches execution context."""


class ConfidenceGateRequiredError(ToolRegistryError):
    """Raised when `apply_patch` is invoked before the Root-Cause Confidence Gate passes."""


class ToolDependencyMissingError(ToolRegistryError):
    """Raised when a required context dependency (session_factory / sandbox_adapter) is absent."""


class ToolFileError(ToolRegistryError):
    """Raised when `get_file` encounters a missing, directory, binary, or oversized file."""


@dataclass(slots=True)
class ToolExecutionContext:
    """Immutable-pin execution context supplied to every `ToolRegistry.execute` call."""

    run_id: uuid.UUID
    snapshot_id: uuid.UUID
    commit_sha: str
    snapshot_root: Path
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    confidence_gate_passed: bool = False
    workspace_state: RunWorkspaceState = field(default_factory=RunWorkspaceState)
    session_factory: async_sessionmaker[AsyncSession] | None = None
    embedding_provider: EmbeddingProvider | None = None
    sandbox_adapter: SandboxAdapter | None = None

    def __post_init__(self) -> None:
        self.commit_sha = validate_commit_sha(self.commit_sha)


class ToolDefinition(BaseModel):
    """Advertised tool metadata and strict JSON input schema."""

    model_config = ConfigDict(frozen=True)

    name: ToolName
    description: str
    input_schema: dict[str, Any]


class ToolExecutionResult(BaseModel):
    """Structured audit record returned by `ToolRegistry.execute`."""

    model_config = ConfigDict(frozen=True)

    tool_name: ToolName
    args_hash: str
    input_payload: dict[str, Any]
    output_payload: dict[str, Any]
    duration_ms: int
    ok: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _ToolSpec:
    name: ToolName
    description: str
    input_model: type[BaseModel]


_TOOL_SPECS: tuple[_ToolSpec, ...] = (
    _ToolSpec(
        name=ToolName.SEARCH_CODE,
        description="Hybrid AST + dense + lexical RRF search over the pinned repository snapshot.",
        input_model=SearchCodeInput,
    ),
    _ToolSpec(
        name=ToolName.GET_FILE,
        description="Read a line-bounded window (<=250 lines) of a file from the pinned snapshot.",
        input_model=GetFileInput,
    ),
    _ToolSpec(
        name=ToolName.GET_SYMBOL,
        description="Fetch AST symbol definitions and metadata from the pinned snapshot.",
        input_model=GetSymbolInput,
    ),
    _ToolSpec(
        name=ToolName.GET_REFERENCES,
        description="Find symbol import, call, and attribute references in the pinned snapshot.",
        input_model=GetReferencesInput,
    ),
    _ToolSpec(
        name=ToolName.APPLY_PATCH,
        description="Validate and stage a unified diff in the isolated in-memory run workspace.",
        input_model=ApplyPatchInput,
    ),
    _ToolSpec(
        name=ToolName.INSPECT_DIFF,
        description=(
            "Inspect the current staged unified diff, line stats, and protected violations."
        ),
        input_model=InspectDiffInput,
    ),
    _ToolSpec(
        name=ToolName.RUN_TESTS,
        description="Execute allowlisted Pytest targets inside the hardened sandbox.",
        input_model=RunTestsInput,
    ),
    _ToolSpec(
        name=ToolName.RUN_COMMAND,
        description=(
            "Execute a strictly allowlisted diagnostic command inside the hardened sandbox."
        ),
        input_model=RunCommandInput,
    ),
)

_SPEC_BY_NAME: dict[ToolName, _ToolSpec] = {spec.name: spec for spec in _TOOL_SPECS}


def canonical_args_hash(tool_name: ToolName, validated_input: BaseModel) -> str:
    """Compute a deterministic 64-char lowercase SHA-256 hash of `(tool_name, canonical_args)`."""
    canonical_payload = json.dumps(
        {
            "tool_name": tool_name.value,
            "args": validated_input.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()


def _verify_pins(validated_input: BaseModel, context: ToolExecutionContext) -> None:
    input_commit_sha = getattr(validated_input, "commit_sha", None)
    if input_commit_sha is not None and input_commit_sha != context.commit_sha:
        raise ToolPinMismatchError(
            f"commit_sha mismatch: tool input {input_commit_sha!r} != "
            f"context {context.commit_sha!r}"
        )

    input_snapshot_id = getattr(validated_input, "snapshot_id", None)
    if input_snapshot_id is not None and input_snapshot_id != context.snapshot_id:
        raise ToolPinMismatchError(
            f"snapshot_id mismatch: tool input {input_snapshot_id} != context {context.snapshot_id}"
        )

    input_run_id = getattr(validated_input, "run_id", None)
    if input_run_id is not None and input_run_id != context.run_id:
        raise ToolPinMismatchError(
            f"run_id mismatch: tool input {input_run_id} != context {context.run_id}"
        )


def _read_bounded_file(inp: GetFileInput, context: ToolExecutionContext) -> GetFileOutput:
    root_resolved = context.snapshot_root.resolve()
    resolved = resolve_safe_path(root_resolved, inp.file_path)
    if not resolved.exists():
        raise ToolFileError(f"File does not exist in snapshot: {inp.file_path!r}")
    if not resolved.is_file():
        raise ToolFileError(f"Path is not a regular file: {inp.file_path!r}")

    file_size = resolved.stat().st_size
    if file_size > MAX_FILE_READ_BYTES:
        raise ToolFileError(
            f"File {inp.file_path!r} ({file_size} bytes) exceeds max read size of "
            f"{MAX_FILE_READ_BYTES} bytes"
        )

    raw_bytes = resolved.read_bytes()
    if b"\x00" in raw_bytes:
        raise ToolFileError(f"File appears to be binary: {inp.file_path!r}")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolFileError(f"File is not valid UTF-8: {inp.file_path!r}") from exc

    all_lines = text.replace("\r\n", "\n").splitlines()
    total_lines = len(all_lines)
    sliced_lines = all_lines[inp.start_line - 1 : inp.end_line]
    raw_content = "\n".join(sliced_lines)
    line_truncated = inp.end_line < total_lines
    bounded_content, char_truncated = truncate_text(
        raw_content,
        max_chars=MAX_FILE_CONTENT_CHARS,
        mode="head",
    )

    rel_posix = resolved.relative_to(root_resolved).as_posix()
    actual_end = min(inp.end_line, total_lines) if total_lines > 0 else inp.end_line
    wrapped = wrap_untrusted_data(
        bounded_content,
        source=f"file:{rel_posix}:{inp.start_line}-{actual_end}",
    )
    return GetFileOutput(
        file_path=rel_posix,
        commit_sha=context.commit_sha,
        start_line=inp.start_line,
        end_line=inp.end_line,
        total_lines=total_lines,
        content=wrapped,
        truncated=line_truncated or char_truncated,
    )


class ToolRegistry:
    """Dispatcher enforcing strict validation, commit/run pinning, framing, and guardrails."""

    def list_tool_definitions(self) -> list[ToolDefinition]:
        """Return JSON schemas and descriptions for all 8 controlled tools."""
        return [
            ToolDefinition(
                name=spec.name,
                description=spec.description,
                input_schema=spec.input_model.model_json_schema(),
            )
            for spec in _TOOL_SPECS
        ]

    def get_input_model(self, tool_name: ToolName) -> type[BaseModel]:
        """Return the strict Pydantic v2 input model for a registered tool."""
        return _SPEC_BY_NAME[tool_name].input_model

    async def execute(
        self,
        tool_name: ToolName | str,
        raw_args: Mapping[str, Any],
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        """Validate, pin-check, execute, frame, and audit a single controlled tool call."""
        try:
            resolved_name = tool_name if isinstance(tool_name, ToolName) else ToolName(tool_name)
        except ValueError as exc:
            raise UnknownToolError(f"Unknown tool: {tool_name!r}") from exc

        spec = _SPEC_BY_NAME[resolved_name]
        validated_input = spec.input_model.model_validate(dict(raw_args))
        _verify_pins(validated_input, context)
        args_hash = canonical_args_hash(resolved_name, validated_input)
        input_payload = validated_input.model_dump(mode="json")

        started = time.perf_counter()
        ok = True
        error: str | None = None

        if isinstance(validated_input, SearchCodeInput):
            output: BaseModel = await self._exec_search_code(validated_input, context)
        elif isinstance(validated_input, GetFileInput):
            output = _read_bounded_file(validated_input, context)
        elif isinstance(validated_input, GetSymbolInput):
            output = await self._exec_get_symbol(validated_input, context)
        elif isinstance(validated_input, GetReferencesInput):
            output = await self._exec_get_references(validated_input, context)
        elif isinstance(validated_input, ApplyPatchInput):
            patch_out = self._exec_apply_patch(validated_input, context)
            output = patch_out
            ok = patch_out.applied
            if not ok and patch_out.validation_errors:
                error = "; ".join(patch_out.validation_errors)
        elif isinstance(validated_input, InspectDiffInput):
            output = self._exec_inspect_diff(validated_input, context)
        elif isinstance(validated_input, RunTestsInput):
            output = await self._exec_run_tests(validated_input, context)
        elif isinstance(validated_input, RunCommandInput):
            output = await self._exec_run_command(validated_input, context)
        else:
            raise UnknownToolError(f"No handler registered for tool: {resolved_name.value!r}")

        duration_ms = int((time.perf_counter() - started) * 1000)
        return ToolExecutionResult(
            tool_name=resolved_name,
            args_hash=args_hash,
            input_payload=input_payload,
            output_payload=output.model_dump(mode="json"),
            duration_ms=duration_ms,
            ok=ok,
            error=error,
        )

    async def _exec_search_code(
        self,
        inp: SearchCodeInput,
        context: ToolExecutionContext,
    ) -> SearchCodeOutput:
        if context.session_factory is None:
            raise ToolDependencyMissingError("session_factory is required for search_code")
        async with context.session_factory() as session:
            resp = await search_code(
                session,
                snapshot_id=inp.snapshot_id,
                commit_sha=inp.commit_sha,
                query=inp.query,
                top_k=inp.top_k,
                mode=inp.mode,
                path_prefix=inp.path_prefix,
                embedding_provider=context.embedding_provider,
            )
        hits = [
            SearchCodeHitOutput(
                chunk_id=h.chunk_id,
                file_path=h.file_path,
                chunk_kind=h.chunk_kind,
                start_line=h.start_line,
                end_line=h.end_line,
                symbol_name=h.symbol_name,
                qualified_name=h.qualified_name,
                snippet=wrap_untrusted_data(
                    h.snippet,
                    source=f"search_code:{h.file_path}:{h.start_line}-{h.end_line}",
                ),
                rrf_score=h.rrf_score,
                vector_rank=h.vector_rank,
                lexical_rank=h.lexical_rank,
                vector_distance=h.vector_distance,
                lexical_score=h.lexical_score,
            )
            for h in resp.hits
        ]
        return SearchCodeOutput(
            snapshot_id=resp.snapshot_id,
            commit_sha=resp.commit_sha,
            requested_mode=resp.requested_mode,
            effective_mode=resp.effective_mode,
            degraded_to_lexical=resp.degraded_to_lexical,
            hits=hits,
        )

    async def _exec_get_symbol(
        self,
        inp: GetSymbolInput,
        context: ToolExecutionContext,
    ) -> GetSymbolOutput:
        if context.session_factory is None:
            raise ToolDependencyMissingError("session_factory is required for get_symbol")
        async with context.session_factory() as session:
            defs = await get_symbol(
                session,
                snapshot_id=inp.snapshot_id,
                commit_sha=inp.commit_sha,
                symbol_name=inp.symbol_name,
                file_path=inp.file_path,
                max_results=inp.max_results,
            )
        framed = [
            SymbolDefinitionOutput(
                symbol_id=d.symbol_id,
                symbol_name=d.symbol_name,
                qualified_name=d.qualified_name,
                symbol_kind=d.symbol_kind,
                file_path=d.file_path,
                start_line=d.start_line,
                end_line=d.end_line,
                enclosing_symbol=d.enclosing_symbol,
                signature=(
                    wrap_untrusted_data(
                        d.signature,
                        source=f"symbol:{d.file_path}:{d.symbol_name}:signature",
                    )
                    if d.signature is not None
                    else None
                ),
                docstring=(
                    wrap_untrusted_data(
                        d.docstring,
                        source=f"symbol:{d.file_path}:{d.symbol_name}:docstring",
                    )
                    if d.docstring is not None
                    else None
                ),
                body=(
                    wrap_untrusted_data(
                        d.body,
                        source=f"symbol:{d.file_path}:{d.symbol_name}:body",
                    )
                    if d.body is not None
                    else None
                ),
            )
            for d in defs
        ]
        return GetSymbolOutput(definitions=framed)

    async def _exec_get_references(
        self,
        inp: GetReferencesInput,
        context: ToolExecutionContext,
    ) -> GetReferencesOutput:
        if context.session_factory is None:
            raise ToolDependencyMissingError("session_factory is required for get_references")
        async with context.session_factory() as session:
            refs = await get_references(
                session,
                snapshot_id=inp.snapshot_id,
                commit_sha=inp.commit_sha,
                symbol_name=inp.symbol_name,
                max_results=inp.max_results,
            )
        framed = [
            SymbolReferenceOutput(
                symbol_id=r.symbol_id,
                symbol_name=r.symbol_name,
                qualified_name=r.qualified_name,
                symbol_kind=r.symbol_kind,
                file_path=r.file_path,
                line=r.line,
                end_line=r.end_line,
                enclosing_symbol=r.enclosing_symbol,
                context=(
                    wrap_untrusted_data(
                        r.context,
                        source=f"reference:{r.file_path}:{r.line}",
                    )
                    if r.context is not None
                    else None
                ),
            )
            for r in refs
        ]
        return GetReferencesOutput(references=framed)

    def _exec_apply_patch(
        self,
        inp: ApplyPatchInput,
        context: ToolExecutionContext,
    ) -> ApplyPatchOutput:
        if not context.confidence_gate_passed:
            raise ConfidenceGateRequiredError(
                "apply_patch is blocked until the Root-Cause Confidence Gate passes"
            )
        outcome = apply_unified_diff(
            snapshot_root=context.snapshot_root,
            workspace_state=context.workspace_state,
            unified_diff=inp.unified_diff,
            target_files=inp.target_files,
            protected_paths=context.protected_paths,
        )
        return ApplyPatchOutput(
            applied=outcome.applied,
            files_changed=outcome.files_changed,
            hunks_applied=outcome.hunks_applied,
            rejected_paths=outcome.rejected_paths,
            validation_errors=outcome.validation_errors,
            diff_sha256=outcome.diff_sha256,
        )

    def _exec_inspect_diff(
        self,
        inp: InspectDiffInput,
        context: ToolExecutionContext,
    ) -> InspectDiffOutput:
        summary = inspect_workspace_diff(
            snapshot_root=context.snapshot_root,
            workspace_state=context.workspace_state,
            protected_paths=context.protected_paths,
            file_path=inp.file_path,
        )
        source_label = f"diff:{context.run_id}:{inp.file_path or 'all'}"
        return InspectDiffOutput(
            diff=wrap_untrusted_data(summary.diff, source=source_label),
            files_changed=summary.files_changed,
            additions=summary.additions,
            deletions=summary.deletions,
            protected_violations=summary.protected_violations,
        )

    async def _exec_run_tests(
        self,
        inp: RunTestsInput,
        context: ToolExecutionContext,
    ) -> RunTestsOutput:
        clean_paths, clean_args = validate_pytest_invocation(inp.test_paths, inp.pytest_args)
        if context.sandbox_adapter is None:
            raise ToolDependencyMissingError("sandbox_adapter is required for run_tests")

        result = await context.sandbox_adapter.run_tests(
            run_id=context.run_id,
            commit_sha=context.commit_sha,
            stage=inp.stage,
            test_paths=clean_paths,
            pytest_args=clean_args,
            timeout_seconds=inp.timeout_seconds,
            snapshot_root=context.snapshot_root,
            workspace_state=context.workspace_state,
        )
        stdout_tail, _ = truncate_text(
            result.stdout,
            max_chars=MAX_OUTPUT_TAIL_CHARS,
            mode="tail",
        )
        stderr_tail, _ = truncate_text(
            result.stderr,
            max_chars=MAX_OUTPUT_TAIL_CHARS,
            mode="tail",
        )
        return RunTestsOutput(
            exit_code=result.exit_code,
            passed=result.passed,
            failed=result.failed,
            errors=result.errors,
            duration_ms=result.duration_ms,
            stdout_tail=wrap_untrusted_data(stdout_tail, source=f"run_tests:{inp.stage}:stdout"),
            stderr_tail=wrap_untrusted_data(stderr_tail, source=f"run_tests:{inp.stage}:stderr"),
            timed_out=result.timed_out,
        )

    async def _exec_run_command(
        self,
        inp: RunCommandInput,
        context: ToolExecutionContext,
    ) -> RunCommandOutput:
        clean_args = validate_command_args(inp.command, inp.args)
        if context.sandbox_adapter is None:
            raise ToolDependencyMissingError("sandbox_adapter is required for run_command")

        result = await context.sandbox_adapter.run_command(
            run_id=context.run_id,
            commit_sha=context.commit_sha,
            command=inp.command,
            args=clean_args,
            timeout_seconds=inp.timeout_seconds,
            snapshot_root=context.snapshot_root,
            workspace_state=context.workspace_state,
        )
        stdout_tail, _ = truncate_text(
            result.stdout,
            max_chars=MAX_OUTPUT_TAIL_CHARS,
            mode="tail",
        )
        stderr_tail, _ = truncate_text(
            result.stderr,
            max_chars=MAX_OUTPUT_TAIL_CHARS,
            mode="tail",
        )
        return RunCommandOutput(
            exit_code=result.exit_code,
            stdout_tail=wrap_untrusted_data(
                stdout_tail,
                source=f"run_command:{inp.command}:stdout",
            ),
            stderr_tail=wrap_untrusted_data(
                stderr_tail,
                source=f"run_command:{inp.command}:stderr",
            ),
            duration_ms=result.duration_ms,
            timed_out=result.timed_out,
        )
