"""Untrusted-data prompt-injection framing and bounded text truncation helpers."""

from __future__ import annotations

import html
import re
from typing import Literal

_UNTRUSTED_TAG_RE: re.Pattern[str] = re.compile(
    r"<\s*(/?)\s*untrusted_data",
    re.IGNORECASE,
)


def _sanitize_source_label(source: str) -> str:
    """Normalize and escape an `<untrusted_data source="...">` attribute label."""
    collapsed = source.replace("\r", " ").replace("\n", " ").strip()
    return html.escape(collapsed or "unknown", quote=True)


def wrap_untrusted_data(content: str, *, source: str) -> str:
    """Escape embedded `<untrusted_data>` delimiters and wrap content safely.

    Case-insensitively neutralizes any embedded opening or closing
    `<untrusted_data` / `</untrusted_data>` tags (including whitespace variants)
    before wrapping the text inside `<untrusted_data source="...">...</untrusted_data>`.
    """
    safe_source = _sanitize_source_label(source)
    escaped = _UNTRUSTED_TAG_RE.sub(r"&lt;\1untrusted_data", content)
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
