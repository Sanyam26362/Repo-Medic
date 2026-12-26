"""Pure, static, deterministic Tree-sitter Python AST chunker and symbol extractor.

SECURITY INVARIANT:
This module parses source bytes purely as data via `tree-sitter-python`.
It never imports, executes, compiles, or evaluates target repository code.
"""

from __future__ import annotations

import hashlib
import re
import textwrap
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import tree_sitter_python
from tree_sitter import Language, Node, Parser

from repomedic.modules.indexing.models import ChunkKind, SymbolEntryKind, SymbolKind
from repomedic.modules.indexing.snapshot_store import iter_python_files, resolve_safe_path

DEFAULT_MAX_FILE_BYTES: int = 1_048_576
_MAX_CONTEXT_CHARS: int = 300
_MAX_SIGNATURE_CHARS: int = 500
_MAX_SYMBOL_NAME_CHARS: int = 255
_MAX_QUALIFIED_NAME_CHARS: int = 512
_WHITESPACE_RE: re.Pattern[str] = re.compile(r"\s+")

_PYTHON_LANGUAGE: Language = Language(tree_sitter_python.language())


@dataclass(frozen=True, slots=True)
class ExtractedChunk:
    """Deterministic AST-derived code chunk ready for embedding and DB persistence."""

    file_path: str
    chunk_kind: ChunkKind
    symbol_name: str | None
    qualified_name: str | None
    start_line: int
    end_line: int
    content: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class ExtractedSymbol:
    """Deterministic symbol definition or reference extracted from Python AST."""

    symbol_name: str
    qualified_name: str | None
    entry_kind: SymbolEntryKind
    symbol_kind: SymbolKind
    file_path: str
    start_line: int
    end_line: int
    enclosing_symbol: str | None
    signature: str | None
    docstring: str | None
    context: str | None


@dataclass(frozen=True, slots=True)
class FileAstExtraction:
    """AST extraction result for a single Python source file."""

    file_path: str
    chunks: tuple[ExtractedChunk, ...]
    symbols: tuple[ExtractedSymbol, ...]
    skipped_reason: str | None = None


@dataclass(frozen=True, slots=True)
class SnapshotAstExtraction:
    """Aggregated deterministic AST extraction result for an entire snapshot."""

    chunks: tuple[ExtractedChunk, ...]
    symbols: tuple[ExtractedSymbol, ...]
    files_parsed: int
    files_skipped: int


def module_name_from_path(file_path: str) -> str:
    """Derive a deterministic dotted Python module name from a POSIX relative path."""
    normalized = file_path.replace("\\", "/").lstrip("./")
    posix_path = PurePosixPath(normalized)
    if posix_path.suffix == ".py":
        posix_path = posix_path.with_suffix("")
    parts = list(posix_path.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(part for part in parts if part and part != ".")


def _truncate(value: str, limit: int) -> str:
    return value[:limit] if len(value) > limit else value


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _node_text(node: Node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _node_line_span(node: Node, total_lines: int) -> tuple[int, int]:
    """Return 1-indexed inclusive (start_line, end_line) clamped to [1, total_lines]."""
    start_line = max(1, min(node.start_point.row + 1, total_lines))
    end_row = node.end_point.row
    if node.end_point.column == 0 and end_row > node.start_point.row:
        end_row -= 1
    end_line = max(start_line, min(end_row + 1, total_lines))
    return start_line, end_line


def _slice_lines(lines: list[str], start_line: int, end_line: int) -> str:
    return "\n".join(lines[start_line - 1 : end_line])


def _line_context(lines: list[str], start_line: int) -> str | None:
    if not (1 <= start_line <= len(lines)):
        return None
    stripped = lines[start_line - 1].strip()
    if not stripped:
        return None
    return _truncate(stripped, _MAX_CONTEXT_CHARS)


def _unwrap_definition(node: Node) -> tuple[Node, Node] | None:
    """Return (outer_node, inner_def_node) for class/function/decorated defs, else None."""
    if node.type in ("class_definition", "function_definition"):
        return node, node
    if node.type == "decorated_definition":
        inner = node.child_by_field_name("definition")
        if inner is not None and inner.type in ("class_definition", "function_definition"):
            return node, inner
    return None


def _extract_docstring(def_node: Node, source: bytes) -> str | None:
    """Extract the leading docstring literal from a class/function body using AST nodes."""
    body = def_node.child_by_field_name("body")
    if body is None or not body.named_children:
        return None

    first_stmt = body.named_children[0]
    if first_stmt.type != "expression_statement" or len(first_stmt.named_children) != 1:
        return None

    expr = first_stmt.named_children[0]
    if expr.type != "string":
        return None

    parts: list[str] = []
    for child in expr.named_children:
        if child.type in ("string_content", "escape_sequence"):
            parts.append(_node_text(child, source))

    cleaned = textwrap.dedent("".join(parts)).strip()
    return cleaned or None


def _extract_header_signature(def_node: Node, source: bytes, lines: list[str]) -> str | None:
    """Extract a normalized single-line header signature (e.g. `def foo(x: int) -> str:`)."""
    body = def_node.child_by_field_name("body")
    if body is not None:
        raw = source[def_node.start_byte : body.start_byte].decode("utf-8", errors="replace")
    else:
        raw = lines[def_node.start_point.row] if def_node.start_point.row < len(lines) else ""

    normalized = _WHITESPACE_RE.sub(" ", raw).strip()
    if not normalized:
        return None
    return _truncate(normalized, _MAX_SIGNATURE_CHARS)


def _build_dotted_chain(node: Node, source: bytes) -> str | None:
    """Build dotted name for simple identifier/attribute chains; None for complex receivers."""
    if node.type == "identifier":
        return _node_text(node, source)
    if node.type == "attribute":
        obj = node.child_by_field_name("object")
        attr = node.child_by_field_name("attribute")
        if obj is None or attr is None:
            return None
        prefix = _build_dotted_chain(obj, source)
        attr_name = _node_text(attr, source)
        if not attr_name:
            return None
        return f"{prefix}.{attr_name}" if prefix else None
    return None


def _qualify(enclosing: str | None, name: str) -> str:
    return f"{enclosing}.{name}" if enclosing else name


class _PythonAstExtractor:
    """Single-file Tree-sitter AST walker collecting chunks, definitions, and references."""

    def __init__(self, file_path: str, source: bytes, lines: list[str]) -> None:
        self._file_path = file_path
        self._source = source
        self._lines = lines
        self._total_lines = len(lines)
        self._module_name = module_name_from_path(file_path)
        self._chunks: list[ExtractedChunk] = []
        self._seen_chunk_keys: set[tuple[str, int, int, str]] = set()
        self._symbols: list[ExtractedSymbol] = []
        self._skipped_callee_attrs: set[int] = set()

    def extract(self, root: Node) -> tuple[tuple[ExtractedChunk, ...], tuple[ExtractedSymbol, ...]]:
        top_level_children = list(root.named_children)
        if not top_level_children:
            return (), ()

        has_non_comment = any(child.type != "comment" for child in top_level_children)
        if not has_non_comment:
            return (), ()

        first_def_idx: int | None = None
        for idx, child in enumerate(top_level_children):
            if _unwrap_definition(child) is not None:
                first_def_idx = idx
                break

        header_nodes = (
            top_level_children if first_def_idx is None else top_level_children[:first_def_idx]
        )
        if any(node.type != "comment" for node in header_nodes):
            self._emit_module_header(header_nodes)

        scope_stack: list[tuple[str, str]] = []
        for child in top_level_children:
            self._visit_node(child, scope_stack)

        ordered_chunks = tuple(
            sorted(
                self._chunks,
                key=lambda c: (
                    c.start_line,
                    c.end_line,
                    c.chunk_kind.value,
                    c.symbol_name or "",
                    c.qualified_name or "",
                ),
            )
        )
        ordered_symbols = tuple(
            sorted(
                self._symbols,
                key=lambda s: (
                    s.start_line,
                    s.end_line,
                    s.entry_kind.value,
                    s.symbol_kind.value,
                    s.symbol_name,
                    s.qualified_name or "",
                    s.enclosing_symbol or "",
                ),
            )
        )
        return ordered_chunks, ordered_symbols

    def _current_enclosing(self, scope_stack: list[tuple[str, str]]) -> str | None:
        parts = [self._module_name] if self._module_name else []
        parts.extend(name for name, _kind in scope_stack)
        if not parts:
            return None
        return _truncate(".".join(parts), _MAX_QUALIFIED_NAME_CHARS)

    def _add_chunk(
        self,
        *,
        chunk_kind: ChunkKind,
        symbol_name: str | None,
        qualified_name: str | None,
        start_line: int,
        end_line: int,
    ) -> None:
        content = _slice_lines(self._lines, start_line, end_line)
        if not content.strip():
            return
        digest = _sha256_text(content)
        dedupe_key = (self._file_path, start_line, end_line, digest)
        if dedupe_key in self._seen_chunk_keys:
            return
        self._seen_chunk_keys.add(dedupe_key)
        self._chunks.append(
            ExtractedChunk(
                file_path=self._file_path,
                chunk_kind=chunk_kind,
                symbol_name=(
                    _truncate(symbol_name, _MAX_SYMBOL_NAME_CHARS)
                    if symbol_name is not None
                    else None
                ),
                qualified_name=(
                    _truncate(qualified_name, _MAX_QUALIFIED_NAME_CHARS)
                    if qualified_name is not None
                    else None
                ),
                start_line=start_line,
                end_line=end_line,
                content=content,
                content_sha256=digest,
            )
        )

    def _emit_module_header(self, header_nodes: list[Node]) -> None:
        start_line, _ = _node_line_span(header_nodes[0], self._total_lines)
        _, end_line = _node_line_span(header_nodes[-1], self._total_lines)
        end_line = max(start_line, end_line)
        mod_name = self._module_name or None
        self._add_chunk(
            chunk_kind=ChunkKind.MODULE_HEADER,
            symbol_name=mod_name.split(".")[-1] if mod_name else None,
            qualified_name=mod_name,
            start_line=start_line,
            end_line=end_line,
        )

    def _visit_node(self, node: Node, scope_stack: list[tuple[str, str]]) -> None:
        unwrapped = _unwrap_definition(node)
        if unwrapped is not None:
            outer_node, inner_node = unwrapped
            if inner_node.type == "class_definition":
                self._visit_class(outer_node, inner_node, scope_stack)
                return
            self._visit_function(outer_node, inner_node, scope_stack)
            return

        if node.type == "import_statement":
            self._extract_import_statement(node, scope_stack)
            return

        if node.type == "import_from_statement":
            self._extract_import_from_statement(node, scope_stack)
            return

        if node.type == "call":
            self._extract_call(node, scope_stack)

        elif node.type == "attribute" and node.id not in self._skipped_callee_attrs:
            self._extract_attribute(node, scope_stack)

        for child in node.named_children:
            self._visit_node(child, scope_stack)

    def _visit_decorators(self, outer_node: Node, scope_stack: list[tuple[str, str]]) -> None:
        if outer_node.type != "decorated_definition":
            return
        for child in outer_node.named_children:
            if child.type == "decorator":
                for expr in child.named_children:
                    self._visit_node(expr, scope_stack)

    def _visit_class(
        self,
        outer_node: Node,
        class_node: Node,
        scope_stack: list[tuple[str, str]],
    ) -> None:
        self._visit_decorators(outer_node, scope_stack)

        name_node = class_node.child_by_field_name("name")
        symbol_name = _node_text(name_node, self._source).strip() if name_node is not None else ""

        enclosing = self._current_enclosing(scope_stack)
        if symbol_name:
            qualified = _truncate(_qualify(enclosing, symbol_name), _MAX_QUALIFIED_NAME_CHARS)
            start_line, end_line = _node_line_span(outer_node, self._total_lines)
            self._add_chunk(
                chunk_kind=ChunkKind.CLASS,
                symbol_name=symbol_name,
                qualified_name=qualified,
                start_line=start_line,
                end_line=end_line,
            )
            self._symbols.append(
                ExtractedSymbol(
                    symbol_name=_truncate(symbol_name, _MAX_SYMBOL_NAME_CHARS),
                    qualified_name=qualified,
                    entry_kind=SymbolEntryKind.DEFINITION,
                    symbol_kind=SymbolKind.CLASS,
                    file_path=self._file_path,
                    start_line=start_line,
                    end_line=end_line,
                    enclosing_symbol=enclosing,
                    signature=_extract_header_signature(class_node, self._source, self._lines),
                    docstring=_extract_docstring(class_node, self._source),
                    context=_line_context(self._lines, start_line),
                )
            )

        superclasses = class_node.child_by_field_name("superclasses")
        if superclasses is not None:
            for child in superclasses.named_children:
                self._visit_node(child, scope_stack)

        body = class_node.child_by_field_name("body")
        if body is not None:
            next_scope = [*scope_stack, (symbol_name, "class")] if symbol_name else scope_stack
            for child in body.named_children:
                self._visit_node(child, next_scope)

    def _visit_function(
        self,
        outer_node: Node,
        func_node: Node,
        scope_stack: list[tuple[str, str]],
    ) -> None:
        self._visit_decorators(outer_node, scope_stack)

        name_node = func_node.child_by_field_name("name")
        symbol_name = _node_text(name_node, self._source).strip() if name_node is not None else ""

        is_method = bool(scope_stack and scope_stack[-1][1] == "class")
        chunk_kind = ChunkKind.METHOD if is_method else ChunkKind.FUNCTION
        symbol_kind = SymbolKind.METHOD if is_method else SymbolKind.FUNCTION

        enclosing = self._current_enclosing(scope_stack)
        if symbol_name:
            qualified = _truncate(_qualify(enclosing, symbol_name), _MAX_QUALIFIED_NAME_CHARS)
            start_line, end_line = _node_line_span(outer_node, self._total_lines)
            self._add_chunk(
                chunk_kind=chunk_kind,
                symbol_name=symbol_name,
                qualified_name=qualified,
                start_line=start_line,
                end_line=end_line,
            )
            self._symbols.append(
                ExtractedSymbol(
                    symbol_name=_truncate(symbol_name, _MAX_SYMBOL_NAME_CHARS),
                    qualified_name=qualified,
                    entry_kind=SymbolEntryKind.DEFINITION,
                    symbol_kind=symbol_kind,
                    file_path=self._file_path,
                    start_line=start_line,
                    end_line=end_line,
                    enclosing_symbol=enclosing,
                    signature=_extract_header_signature(func_node, self._source, self._lines),
                    docstring=_extract_docstring(func_node, self._source),
                    context=_line_context(self._lines, start_line),
                )
            )

        next_scope = [*scope_stack, (symbol_name, "function")] if symbol_name else scope_stack
        for field_name in ("parameters", "return_type", "body"):
            child = func_node.child_by_field_name(field_name)
            if child is not None:
                for grandchild in child.named_children:
                    self._visit_node(grandchild, next_scope)

    def _extract_import_statement(self, node: Node, scope_stack: list[tuple[str, str]]) -> None:
        enclosing = self._current_enclosing(scope_stack)
        start_line, end_line = _node_line_span(node, self._total_lines)
        context = _line_context(self._lines, start_line)

        for target in node.children_by_field_name("name"):
            if target.type == "aliased_import":
                orig_node = target.child_by_field_name("name")
                if orig_node is None:
                    continue
                dotted = _node_text(orig_node, self._source).strip()
            else:
                dotted = _node_text(target, self._source).strip()

            if not dotted:
                continue
            self._symbols.append(
                ExtractedSymbol(
                    symbol_name=_truncate(dotted, _MAX_SYMBOL_NAME_CHARS),
                    qualified_name=_truncate(dotted, _MAX_QUALIFIED_NAME_CHARS),
                    entry_kind=SymbolEntryKind.REFERENCE,
                    symbol_kind=SymbolKind.IMPORT,
                    file_path=self._file_path,
                    start_line=start_line,
                    end_line=end_line,
                    enclosing_symbol=enclosing,
                    signature=None,
                    docstring=None,
                    context=context,
                )
            )

    def _extract_import_from_statement(
        self,
        node: Node,
        scope_stack: list[tuple[str, str]],
    ) -> None:
        enclosing = self._current_enclosing(scope_stack)
        start_line, end_line = _node_line_span(node, self._total_lines)
        context = _line_context(self._lines, start_line)

        module_node = node.child_by_field_name("module_name")
        module_prefix = _node_text(module_node, self._source).strip() if module_node else ""

        def _join_module(imported: str) -> str:
            if not module_prefix:
                return imported
            if module_prefix.endswith("."):
                return f"{module_prefix}{imported}"
            return f"{module_prefix}.{imported}"

        wildcard_emitted = False
        for child in node.named_children:
            if child.type == "wildcard_import":
                wildcard_emitted = True
                self._symbols.append(
                    ExtractedSymbol(
                        symbol_name="*",
                        qualified_name=_truncate(_join_module("*"), _MAX_QUALIFIED_NAME_CHARS),
                        entry_kind=SymbolEntryKind.REFERENCE,
                        symbol_kind=SymbolKind.IMPORT,
                        file_path=self._file_path,
                        start_line=start_line,
                        end_line=end_line,
                        enclosing_symbol=enclosing,
                        signature=None,
                        docstring=None,
                        context=context,
                    )
                )

        if wildcard_emitted:
            return

        for target in node.children_by_field_name("name"):
            if target.type == "aliased_import":
                orig_node = target.child_by_field_name("name")
                if orig_node is None:
                    continue
                imported_name = _node_text(orig_node, self._source).strip()
            else:
                imported_name = _node_text(target, self._source).strip()

            if not imported_name:
                continue
            self._symbols.append(
                ExtractedSymbol(
                    symbol_name=_truncate(imported_name, _MAX_SYMBOL_NAME_CHARS),
                    qualified_name=_truncate(
                        _join_module(imported_name), _MAX_QUALIFIED_NAME_CHARS
                    ),
                    entry_kind=SymbolEntryKind.REFERENCE,
                    symbol_kind=SymbolKind.IMPORT,
                    file_path=self._file_path,
                    start_line=start_line,
                    end_line=end_line,
                    enclosing_symbol=enclosing,
                    signature=None,
                    docstring=None,
                    context=context,
                )
            )

    def _extract_call(self, node: Node, scope_stack: list[tuple[str, str]]) -> None:
        func_node = node.child_by_field_name("function")
        if func_node is None:
            return

        enclosing = self._current_enclosing(scope_stack)
        start_line, end_line = _node_line_span(node, self._total_lines)
        context = _line_context(self._lines, start_line)

        if func_node.type == "identifier":
            symbol_name = _node_text(func_node, self._source).strip()
            if not symbol_name:
                return
            self._symbols.append(
                ExtractedSymbol(
                    symbol_name=_truncate(symbol_name, _MAX_SYMBOL_NAME_CHARS),
                    qualified_name=_truncate(symbol_name, _MAX_QUALIFIED_NAME_CHARS),
                    entry_kind=SymbolEntryKind.REFERENCE,
                    symbol_kind=SymbolKind.CALL,
                    file_path=self._file_path,
                    start_line=start_line,
                    end_line=end_line,
                    enclosing_symbol=enclosing,
                    signature=None,
                    docstring=None,
                    context=context,
                )
            )
            return

        if func_node.type == "attribute":
            self._skipped_callee_attrs.add(func_node.id)
            attr_node = func_node.child_by_field_name("attribute")
            if attr_node is None:
                return
            symbol_name = _node_text(attr_node, self._source).strip()
            if not symbol_name:
                return
            dotted = _build_dotted_chain(func_node, self._source)
            self._symbols.append(
                ExtractedSymbol(
                    symbol_name=_truncate(symbol_name, _MAX_SYMBOL_NAME_CHARS),
                    qualified_name=(
                        _truncate(dotted, _MAX_QUALIFIED_NAME_CHARS) if dotted is not None else None
                    ),
                    entry_kind=SymbolEntryKind.REFERENCE,
                    symbol_kind=SymbolKind.CALL,
                    file_path=self._file_path,
                    start_line=start_line,
                    end_line=end_line,
                    enclosing_symbol=enclosing,
                    signature=None,
                    docstring=None,
                    context=context,
                )
            )

    def _extract_attribute(self, node: Node, scope_stack: list[tuple[str, str]]) -> None:
        attr_node = node.child_by_field_name("attribute")
        if attr_node is None:
            return
        symbol_name = _node_text(attr_node, self._source).strip()
        if not symbol_name:
            return

        enclosing = self._current_enclosing(scope_stack)
        start_line, end_line = _node_line_span(node, self._total_lines)
        dotted = _build_dotted_chain(node, self._source)
        self._symbols.append(
            ExtractedSymbol(
                symbol_name=_truncate(symbol_name, _MAX_SYMBOL_NAME_CHARS),
                qualified_name=(
                    _truncate(dotted, _MAX_QUALIFIED_NAME_CHARS) if dotted is not None else None
                ),
                entry_kind=SymbolEntryKind.REFERENCE,
                symbol_kind=SymbolKind.ATTRIBUTE,
                file_path=self._file_path,
                start_line=start_line,
                end_line=end_line,
                enclosing_symbol=enclosing,
                signature=None,
                docstring=None,
                context=_line_context(self._lines, start_line),
            )
        )


def parse_python_source(
    file_path: str,
    source: bytes,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> FileAstExtraction:
    """Parse Python source bytes statically with Tree-sitter and extract chunks & symbols."""
    if len(source) > max_file_bytes:
        return FileAstExtraction(
            file_path=file_path,
            chunks=(),
            symbols=(),
            skipped_reason="file_too_large",
        )

    decoded = source.decode("utf-8", errors="replace")
    if not decoded.strip():
        return FileAstExtraction(file_path=file_path, chunks=(), symbols=())

    lines = decoded.splitlines()
    if not lines:
        return FileAstExtraction(file_path=file_path, chunks=(), symbols=())

    parser = Parser(_PYTHON_LANGUAGE)
    tree = parser.parse(source)
    extractor = _PythonAstExtractor(file_path=file_path, source=source, lines=lines)
    chunks, symbols = extractor.extract(tree.root_node)
    return FileAstExtraction(file_path=file_path, chunks=chunks, symbols=symbols)


def extract_snapshot_ast(
    snapshot_root: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> SnapshotAstExtraction:
    """Extract deterministic AST chunks and symbols for every safe Python file in a snapshot."""
    all_chunks: list[ExtractedChunk] = []
    all_symbols: list[ExtractedSymbol] = []
    files_parsed = 0
    files_skipped = 0

    for rel_path in iter_python_files(snapshot_root):
        safe_path = resolve_safe_path(snapshot_root, rel_path)
        source_bytes = safe_path.read_bytes()
        extraction = parse_python_source(
            rel_path,
            source_bytes,
            max_file_bytes=max_file_bytes,
        )
        if extraction.skipped_reason is not None:
            files_skipped += 1
            continue
        files_parsed += 1
        all_chunks.extend(extraction.chunks)
        all_symbols.extend(extraction.symbols)

    return SnapshotAstExtraction(
        chunks=tuple(all_chunks),
        symbols=tuple(all_symbols),
        files_parsed=files_parsed,
        files_skipped=files_skipped,
    )
