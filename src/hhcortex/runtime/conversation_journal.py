"""Conversation journal readers and child activity framing."""

from __future__ import annotations

import json
import os
from collections.abc import Callable


def _go_json_marshal(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def read_conversation_journal(
    home: object,
    path: str,
    offset: int,
    read: Callable[[bytes], None],
) -> int:
    """Advance past complete newline-terminated JSONL records."""
    try:
        if hasattr(home, "lstat"):
            info = home.lstat(path)
        else:
            info = os.lstat(os.path.join(str(home), path))
    except OSError:
        return offset
    # Support both os.stat_result and simple test doubles.
    is_regular = True
    size = 0
    if hasattr(info, "st_mode"):
        import stat as _stat

        is_regular = _stat.S_ISREG(info.st_mode)
        size = info.st_size
    else:
        is_regular = bool(getattr(info, "is_regular", True))
        size = int(getattr(info, "size", 0) or 0)
    if not is_regular or size <= offset:
        return offset
    try:
        if hasattr(home, "open"):
            handle = home.open(path, "rb")
        else:
            handle = open(os.path.join(str(home), path), "rb")
    except OSError:
        return offset
    with handle:
        try:
            handle.seek(offset)
        except OSError:
            return offset
        while True:
            chunk = handle.readline()
            if not chunk or not chunk.endswith(b"\n"):
                return offset
            offset += len(chunk)
            read(chunk)


def conversation_child_activity(line: str) -> str:
    raw = line.strip()
    if raw == "":
        raw = line
    # json.Marshal of json.RawMessage embeds the frame verbatim when valid.
    try:
        parsed = json.loads(line)
        frame = _go_json_marshal(parsed)
    except (ValueError, TypeError):
        return ""
    return '{"event":"hhcortex_subagent_activity","frame":' + frame + "}"