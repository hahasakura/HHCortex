"""Internal helpers shared by domain modules for string, UTF-8 and slice operations."""

from __future__ import annotations

from typing import Any


def trim_space(value: str) -> str:
    """Trim surrounding Unicode whitespace."""
    return value.strip()


def go_quote(value: str) -> str:
    """Format a double-quoted string literal with standard escapes."""
    from hhcortex.gofmt import go_quote as _go_quote

    return _go_quote(value)


def slice_contains(items: list[Any] | tuple[Any, ...] | None, value: Any) -> bool:
    if not items:
        return False
    return value in items


def go_rune_count(value: str) -> int:
    """utf8.RuneCountInString: count Unicode code points."""
    return len(value)


def go_slice(value: str, start: int, end: int | None = None) -> str:
    """Slice a string by code points.

    Byte-offset slicing is not valid for UTF-8, so callers only pass
    ASCII-bounded inputs around ASCII markers.
    """
    if end is None:
        return value[start:]
    return value[start:end]


def truncate_runes(value: str, limit: int) -> str:
    """Keep at most limit Unicode code points."""
    if limit <= 0:
        return ""
    runes = list(value)
    if len(runes) <= limit:
        return value
    return "".join(runes[:limit])


def tail_runes(value: str, limit: int) -> str:
    """Keep at most the last limit Unicode code points."""
    if limit <= 0:
        return ""
    runes = list(value)
    if len(runes) <= limit:
        return value
    return "".join(runes[-limit:])