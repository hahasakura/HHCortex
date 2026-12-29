"""JSON serialization helpers shared by the runeval package."""

from __future__ import annotations

import json
from typing import Any

_GO_JSON_ESCAPES = (
    ("<", "\\u003c"),
    (">", "\\u003e"),
    ("&", "\\u0026"),
    ("\u2028", "\\u2028"),
    ("\u2029", "\\u2029"),
)


def go_json_marshal(value: Any) -> str:
    """Compact JSON encoding that keeps UTF-8 and escapes HTML characters."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    for char, escape in _GO_JSON_ESCAPES:
        text = text.replace(char, escape)
    return text


def sorted_map(value: dict[str, Any]) -> dict[str, Any]:
    return {key: value[key] for key in sorted(value)}


def go_json_marshal_indent(value: Any, indent: str = "  ") -> str:
    """Pretty JSON with sorted keys, two-space indent and escaped HTML characters."""
    text = json.dumps(value, ensure_ascii=False, indent=len(indent), sort_keys=True)
    for char, escape in _GO_JSON_ESCAPES:
        text = text.replace(char, escape)
    return text


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid character {value!r} looking for beginning of value")


def go_json_loads(text: str | bytes) -> Any:
    """json.Unmarshal-compatible strict JSON decoding."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", errors="replace")
    return json.loads(text, parse_constant=_reject_constant)