"""Untrusted-data prompt-injection framing and bounded text truncation helpers."""

from __future__ import annotations

import html
import re
from typing import Literal

_UNTRUSTED_TAG_RE: re.Pattern[str] = re.compile(
    r"<\s*(/?)\s*untrusted_data",
    re.IGNORECASE,
)
_CONTROL_CHARS_RE: re.Pattern[str] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _sanitize_source_label(source: str) -> str:
    """Normalize and escape an `<untrusted_data source="...">` attribute label."""
    no_ctrl = _CONTROL_CHARS_RE.sub("", source)
    collapsed = no_ctrl.replace("\r", " ").replace("\n", " ").strip()
    return html.escape(collapsed or "unknown", quote=True)


def wrap_untrusted_data(content: str, *, source: str) -> str:
    """Escape embedded `<untrusted_data>` delimiters and wrap content safely.

    Strips NUL and non-whitespace C0/DEL control characters before case-insensitively
    neutralizing any embedded opening or closing `<untrusted_data` / `</untrusted_data>`
    tags (including whitespace variants) and wrapping inside
    `<untrusted_data source="...">...</untrusted_data>`.
    """
    safe_source = _sanitize_source_label(source)
    no_ctrl = _CONTROL_CHARS_RE.sub("", content)
    escaped = _UNTRUSTED_TAG_RE.sub(r"&lt;\1untrusted_data", no_ctrl)
    return f'<untrusted_data source="{safe_source}">{escaped}</untrusted_data>'


def truncate_text(
    text: str,
    *,
    max_chars: int,
    mode: Literal["head", "tail"] = "tail",
) -> tuple[str, bool]:
    """Truncate text to at most `max_chars` characters, returning `(result, truncated)`."""
    if max_chars < 0:
        raise ValueError(f"max_chars must be >= 0, got {max_chars}")
    if len(text) <= max_chars:
        return text, False
    if max_chars == 0:
        return "", True
    if mode == "head":
        return text[:max_chars], True
    return text[-max_chars:], True
