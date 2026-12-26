"""Offline unit tests for Tree-sitter Python AST chunking and symbol extraction."""

from __future__ import annotations

import hashlib
from pathlib import Path

from repomedic.modules.indexing import (
    ChunkKind,
    SymbolEntryKind,
    SymbolKind,
    extract_snapshot_ast,
    module_name_from_path,
    parse_python_source,
)


def _write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def test_module_name_from_path() -> None:
    assert module_name_from_path("src/pkg/math_ops.py") == "src.pkg.math_ops"
    assert module_name_from_path("pkg/__init__.py") == "pkg"
    assert module_name_from_path("app.py") == "app"
    assert module_name_from_path("__init__.py") == ""
    assert module_name_from_path("./pkg/sub/mod.py") == "pkg.sub.mod"


def test_extract_snapshot_ast_multi_file_fixture_and_determinism(tmp_path: Path) -> None:
    _write_file(
        tmp_path / "pkg" / "__init__.py",
        '"""Package exports."""\nfrom .billing import InvoiceParser, compute_tax\n',
    )
    _write_file(
        tmp_path / "pkg" / "billing.py",
        '''"""Billing utilities."""

import decimal
import os.path as osp
from dataclasses import dataclass

from .utils import log_event as emit_event

DEFAULT_RATE = decimal.Decimal("0.10")


@dataclass
class InvoiceParser:
    """Parse raw invoice payloads."""

    rate: float = 0.1

    @property
    def active_rate(self) -> float:
        """Return effective tax rate."""
        return self.rate

    @classmethod
    def default(cls) -> "InvoiceParser":
        """Build default parser."""
        return cls()

    async def parse(self, order: object) -> float:
        """Parse an order total asynchronously."""
        base = order.total
        emit_event(osp.basename("invoice.json"))
        return self._apply_rate(base)

    def _apply_rate(self, amount: float) -> float:
        return amount * self.rate


def _decorator(fn: object) -> object:
    return fn


@_decorator
def compute_tax(amount: float) -> float:
    """Compute tax with nested helper."""

    def helper(val: float) -> float:
        return val * 0.1

    return helper(amount)
''',
    )
    _write_file(
        tmp_path / "pkg" / "utils.py",
        '''"""Shared logging helper."""


def log_event(name: str) -> str:
    """Format an event message."""
    return f"event:{name}"
''',
    )

    first = extract_snapshot_ast(tmp_path)
    second = extract_snapshot_ast(tmp_path)
    assert first == second
    assert first.files_parsed == 3
    assert first.files_skipped == 0

    chunk_keys = [
        (c.file_path, c.start_line, c.end_line, c.content_sha256) for c in first.chunks
    ]
    assert len(chunk_keys) == len(set(chunk_keys))

    for chunk in first.chunks:
        assert chunk.start_line >= 1
        assert chunk.end_line >= chunk.start_line
        assert chunk.content_sha256 == hashlib.sha256(chunk.content.encode("utf-8")).hexdigest()

    billing_chunks = {
        (c.chunk_kind, c.qualified_name): c
        for c in first.chunks
        if c.file_path == "pkg/billing.py"
    }
    assert (ChunkKind.MODULE_HEADER, "pkg.billing") in billing_chunks
    assert (ChunkKind.CLASS, "pkg.billing.InvoiceParser") in billing_chunks
    assert (ChunkKind.METHOD, "pkg.billing.InvoiceParser.active_rate") in billing_chunks
    assert (ChunkKind.METHOD, "pkg.billing.InvoiceParser.default") in billing_chunks
    assert (ChunkKind.METHOD, "pkg.billing.InvoiceParser.parse") in billing_chunks
    assert (ChunkKind.METHOD, "pkg.billing.InvoiceParser._apply_rate") in billing_chunks
    assert (ChunkKind.FUNCTION, "pkg.billing._decorator") in billing_chunks
    assert (ChunkKind.FUNCTION, "pkg.billing.compute_tax") in billing_chunks
    assert (ChunkKind.FUNCTION, "pkg.billing.compute_tax.helper") in billing_chunks

    header = billing_chunks[(ChunkKind.MODULE_HEADER, "pkg.billing")]
    assert header.start_line == 1
    assert header.end_line == 9
    assert "DEFAULT_RATE" in header.content

    cls_chunk = billing_chunks[(ChunkKind.CLASS, "pkg.billing.InvoiceParser")]
    assert cls_chunk.start_line == 12
    assert cls_chunk.content.startswith("@dataclass")

    prop_chunk = billing_chunks[(ChunkKind.METHOD, "pkg.billing.InvoiceParser.active_rate")]
    assert "@property" in prop_chunk.content

    classmethod_chunk = billing_chunks[(ChunkKind.METHOD, "pkg.billing.InvoiceParser.default")]
    assert "@classmethod" in classmethod_chunk.content

    tax_chunk = billing_chunks[(ChunkKind.FUNCTION, "pkg.billing.compute_tax")]
    assert tax_chunk.content.startswith("@_decorator")

    # Verify definitions
    defs = {
        (s.symbol_kind, s.qualified_name): s
        for s in first.symbols
        if s.entry_kind == SymbolEntryKind.DEFINITION and s.file_path == "pkg/billing.py"
    }
    parser_def = defs[(SymbolKind.CLASS, "pkg.billing.InvoiceParser")]
    assert parser_def.signature == "class InvoiceParser:"
    assert parser_def.docstring == "Parse raw invoice payloads."
    assert parser_def.enclosing_symbol == "pkg.billing"

    parse_def = defs[(SymbolKind.METHOD, "pkg.billing.InvoiceParser.parse")]
    assert parse_def.signature == "async def parse(self, order: object) -> float:"
    assert parse_def.docstring == "Parse an order total asynchronously."
    assert parse_def.enclosing_symbol == "pkg.billing.InvoiceParser"

    helper_def = defs[(SymbolKind.FUNCTION, "pkg.billing.compute_tax.helper")]
    assert helper_def.signature == "def helper(val: float) -> float:"
    assert helper_def.enclosing_symbol == "pkg.billing.compute_tax"

    # Verify references: imports, calls, non-call attributes
    billing_refs = [
        s for s in first.symbols if s.entry_kind == SymbolEntryKind.REFERENCE
        and s.file_path == "pkg/billing.py"
    ]
    import_refs = {
        (s.symbol_name, s.qualified_name): s
        for s in billing_refs
        if s.symbol_kind == SymbolKind.IMPORT
    }
    assert ("decimal", "decimal") in import_refs
    assert ("os.path", "os.path") in import_refs
    assert ("dataclass", "dataclasses.dataclass") in import_refs
    assert ("log_event", ".utils.log_event") in import_refs
    assert import_refs[("os.path", "os.path")].context == "import os.path as osp"

    call_refs = {
        (s.symbol_name, s.qualified_name, s.enclosing_symbol): s
        for s in billing_refs
        if s.symbol_kind == SymbolKind.CALL
    }
    assert ("Decimal", "decimal.Decimal", "pkg.billing") in call_refs
    assert ("emit_event", "emit_event", "pkg.billing.InvoiceParser.parse") in call_refs
    assert ("basename", "osp.basename", "pkg.billing.InvoiceParser.parse") in call_refs
    assert ("_apply_rate", "self._apply_rate", "pkg.billing.InvoiceParser.parse") in call_refs
    assert ("helper", "helper", "pkg.billing.compute_tax") in call_refs

    attr_refs = {
        (s.symbol_name, s.qualified_name, s.enclosing_symbol): s
        for s in billing_refs
        if s.symbol_kind == SymbolKind.ATTRIBUTE
    }
    assert ("total", "order.total", "pkg.billing.InvoiceParser.parse") in attr_refs
    assert ("rate", "self.rate", "pkg.billing.InvoiceParser.active_rate") in attr_refs
    assert ("rate", "self.rate", "pkg.billing.InvoiceParser._apply_rate") in attr_refs
    # Immediate callee attributes must NOT be duplicated as ATTRIBUTE
    assert ("Decimal", "decimal.Decimal", "pkg.billing") not in attr_refs
    assert ("_apply_rate", "self._apply_rate", "pkg.billing.InvoiceParser.parse") not in attr_refs
    assert ("basename", "osp.basename", "pkg.billing.InvoiceParser.parse") not in attr_refs
    assert all(ref.context for ref in billing_refs)


def test_empty_and_comment_only_files_handled_cleanly() -> None:
    empty = parse_python_source("empty.py", b"")
    assert empty.chunks == ()
    assert empty.symbols == ()
    assert empty.skipped_reason is None

    whitespace = parse_python_source("ws.py", b"   \n\t\n  ")
    assert whitespace.chunks == ()
    assert whitespace.symbols == ()

    comments = parse_python_source("comments.py", b"# just a comment\n# another one\n")
    assert comments.chunks == ()
    assert comments.symbols == ()


def test_constants_only_module_emits_single_module_header() -> None:
    src = b'"""Config."""\nimport os\n\nTIMEOUT = 30\nDEBUG = os.getenv("DEBUG") == "1"\n'
    result = parse_python_source("config.py", src)
    assert len(result.chunks) == 1
    chunk = result.chunks[0]
    assert chunk.chunk_kind == ChunkKind.MODULE_HEADER
    assert chunk.start_line == 1
    assert chunk.end_line == 5
    assert chunk.qualified_name == "config"


def test_malformed_python_file_does_not_crash_and_extracts_valid_def() -> None:
    broken = b"def broken(x:\n    return x\n\ndef healthy() -> int:\n    return 1\n"
    result = parse_python_source("broken.py", broken)
    assert result.skipped_reason is None
    func_names = {
        s.symbol_name
        for s in result.symbols
        if s.entry_kind == SymbolEntryKind.DEFINITION and s.symbol_kind == SymbolKind.FUNCTION
    }
    assert "healthy" in func_names
    assert any(c.symbol_name == "healthy" for c in result.chunks)


def test_oversized_file_is_skipped(tmp_path: Path) -> None:
    _write_file(tmp_path / "big.py", "X = 1\n" * 200)
    _write_file(tmp_path / "small.py", "def ok() -> int:\n    return 1\n")

    direct = parse_python_source("big.py", b"X = 1\n" * 200, max_file_bytes=64)
    assert direct.skipped_reason == "file_too_large"
    assert direct.chunks == ()
    assert direct.symbols == ()

    snapshot = extract_snapshot_ast(tmp_path, max_file_bytes=64)
    assert snapshot.files_skipped == 1
    assert snapshot.files_parsed == 1
    assert all(c.file_path == "small.py" for c in snapshot.chunks)


def test_non_utf8_bytes_do_not_crash() -> None:
    raw = b"# bad byte: \xff\xfe\ndef greet() -> str:\n    return 'hi'\n"
    result = parse_python_source("latin.py", raw)
    assert result.skipped_reason is None
    assert any(c.symbol_name == "greet" for c in result.chunks)


def test_malicious_top_level_code_is_never_executed(tmp_path: Path) -> None:
    sentinel = tmp_path / "pwned.txt"
    payload = (
        f"open({str(sentinel)!r}, 'w').write('executed')\n"
        'raise SystemExit("must never run")\n'
        "\ndef safe() -> int:\n    return 42\n"
    )
    _write_file(tmp_path / "evil.py", payload)

    extraction = extract_snapshot_ast(tmp_path)
    assert not sentinel.exists()
    assert extraction.files_parsed == 1
    assert any(c.symbol_name == "safe" for c in extraction.chunks)
