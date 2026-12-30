"""Small Go ``text/template`` subset used to render Docker inspect formats.

Only the constructs the runtime actually sends to ``docker inspect --format``
are supported: field paths (``.Config.Image``), ``json``, ``index``,
``range``, ``if eq``/plain ``if``, ``else``, ``end`` and ``println``.
"""

from __future__ import annotations

import json
import re
from typing import Any

_ACTION_RE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)


class TemplateError(ValueError):
    """Unsupported or malformed template expression."""


def _tokenize(template: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    for match in _ACTION_RE.finditer(template or ""):
        if match.start() > pos:
            tokens.append(("text", template[pos:match.start()]))
        tokens.append(("action", match.group(1).strip()))
        pos = match.end()
    if pos < len(template or ""):
        tokens.append(("text", template[pos:]))
    return tokens


def _split_expr(expr: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    depth = 0
    for ch in expr or "":
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            continue
        if ch == ")":
            depth -= 1
            buf.append(ch)
            continue
        if ch.isspace() and depth == 0:
            if buf:
                parts.append("".join(buf))
                buf = []
            continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def _is_block_open(action: str) -> bool:
    return action.startswith("range ") or action == "range" or action.startswith("if ") or action == "if"


def _find_block(tokens: list[tuple[str, str]], start: int) -> tuple[list[tuple[str, str]], list[tuple[str, str]], int]:
    """Return (body, else_body, index_after_end) for the block opening at ``start``."""
    depth = 1
    body: list[tuple[str, str]] = []
    else_body: list[tuple[str, str]] = []
    in_else = False
    index = start + 1
    while index < len(tokens):
        kind, value = tokens[index]
        if kind == "action":
            if _is_block_open(value):
                depth += 1
            elif value == "end":
                depth -= 1
                if depth == 0:
                    return body, else_body, index + 1
            elif value == "else" and depth == 1:
                in_else = True
                index += 1
                continue
        (else_body if in_else else body).append(tokens[index])
        index += 1
    raise TemplateError("unterminated template block")


def _lookup(data: Any, path: str) -> Any:
    current = data
    for part in path.split("."):
        if part == "":
            continue
        if isinstance(current, dict):
            current = current.get(part)
        else:
            current = getattr(current, part, None)
        if current is None:
            return None
    return current


def _eval(expr: str, data: Any) -> Any:
    text = (expr or "").strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    if text == "":
        return ""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        try:
            return json.loads(text) if text[0] == '"' else text[1:-1]
        except ValueError:
            return text[1:-1]
    if text == "true":
        return True
    if text == "false":
        return False
    if text.startswith("."):
        return _lookup(data, text)
    parts = _split_expr(text)
    if not parts:
        return ""
    head = parts[0]
    if head == "json":
        value = _eval(" ".join(parts[1:]), data) if len(parts) > 1 else None
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if head == "println":
        value = _eval(" ".join(parts[1:]), data) if len(parts) > 1 else None
        return _stringify(value) + "\n"
    if head == "index":
        container = _eval(parts[1], data) if len(parts) > 1 else None
        current = container
        for raw_key in parts[2:]:
            key = _eval(raw_key, data)
            if isinstance(current, dict):
                current = current.get(key if isinstance(key, str) else str(key))
            elif isinstance(current, (list, tuple)) and isinstance(key, int) and 0 <= key < len(current):
                current = current[key]
            else:
                current = None
            if current is None:
                return ""
        return "" if current is None else current
    if head == "eq":
        left = _eval(parts[1], data) if len(parts) > 1 else ""
        right = _eval(parts[2], data) if len(parts) > 2 else ""
        return _stringify(left) == _stringify(right)
    if head == "not":
        value = _eval(" ".join(parts[1:]), data) if len(parts) > 1 else None
        return not _truthy(value)
    if head == "len":
        value = _eval(" ".join(parts[1:]), data) if len(parts) > 1 else None
        try:
            return len(value)
        except TypeError:
            return 0
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    raise TemplateError(f"unsupported template expression: {expr!r}")


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _truthy(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value not in ("", "false", "0", "<no value>", "<nil>")
    try:
        return len(value) > 0
    except TypeError:
        return True


def _render_tokens(tokens: list[tuple[str, str]], data: Any) -> str:
    out: list[str] = []
    index = 0
    while index < len(tokens):
        kind, value = tokens[index]
        if kind == "text":
            out.append(value)
            index += 1
            continue
        if value == "end" or value == "else":
            raise TemplateError(f"unexpected {{{{{value}}}}}")
        if value.startswith("range"):
            body, _else_body, index = _find_block(tokens, index)
            items = _eval(value[len("range"):].strip(), data) if value.startswith("range ") else data
            if isinstance(items, dict):
                items = list(items.values())
            if items:
                for item in items:
                    out.append(_render_tokens(body, item))
            continue
        if value.startswith("if"):
            body, else_body, index = _find_block(tokens, index)
            condition = _eval(value[len("if"):].strip(), data) if value.startswith("if ") else None
            out.append(_render_tokens(body if _truthy(condition) else else_body, data))
            continue
        out.append(_stringify(_eval(value, data)))
        index += 1
    return "".join(out)


def render(template: str, data: Any) -> str:
    """Render ``template`` against ``data`` (docker-inspect shaped mapping)."""
    return _render_tokens(_tokenize(template), data)


def field(data: Any, path: str) -> Any:
    """Lookup a dotted field path such as ``.Config.Image``."""
    text = (path or "").strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    if text.startswith("."):
        return _lookup(data, text)
    return None


__all__ = ["TemplateError", "field", "render"]