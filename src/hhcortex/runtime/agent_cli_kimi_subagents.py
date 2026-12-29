"""Kimi subagent configuration helpers for the agent CLI."""

from __future__ import annotations

import glob
import json
import os
import re
import stat as stat_module
import threading
from collections.abc import Callable
from typing import Any

from .agent_cli_stream import (
    ClaudeStream,
    _dict_value,
    _go_json_marshal,
    _string_value,
    content_text,
    error_text,
    raw_field_value,
)

KIMI_MAIN_JOURNAL_PATTERN = ".kimi-code/sessions/wd_*/session_*/agents/main/wire.jsonl"

KIMI_CHILD_AGENT_ID = re.compile(r"^agent-[a-zA-Z0-9_-]+$")


def _first_non_empty(*values: str) -> str:
    for value in values:
        if value.strip() != "":
            return value.strip()
    return ""


def _skip_ws(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _scan_string_end(text: str, index: int) -> int:
    index += 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == '"':
            return index + 1
        index += 1
    return -1


def _scan_value_end(text: str, index: int) -> int:
    index = _skip_ws(text, index)
    if index >= len(text):
        return -1
    ch = text[index]
    if ch == '"':
        return _scan_string_end(text, index)
    if ch in "{[":
        depth = 0
        while index < len(text):
            ch = text[index]
            if ch == '"':
                index = _scan_string_end(text, index)
                if index < 0:
                    return -1
                continue
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
        return -1
    while index < len(text) and text[index] not in ",}] \t\r\n":
        index += 1
    return index


def _object_field_raw(text: str, key: str) -> tuple[bool, str]:
    index = _skip_ws(text, 0)
    if index >= len(text) or text[index] != "{":
        return False, ""
    index += 1
    while True:
        index = _skip_ws(text, index)
        if index >= len(text) or text[index] != '"':
            return False, ""
        key_end = _scan_string_end(text, index)
        if key_end < 0:
            return False, ""
        try:
            field_name = json.loads(text[index:key_end])
        except (ValueError, TypeError):
            return False, ""
        index = _skip_ws(text, key_end)
        if index >= len(text) or text[index] != ":":
            return False, ""
        index += 1
        value_start = _skip_ws(text, index)
        value_end = _scan_value_end(text, value_start)
        if value_end < 0:
            return False, ""
        if field_name == key:
            return True, text[value_start:value_end]
        index = _skip_ws(text, value_end)
        if index < len(text) and text[index] == ",":
            index += 1
            continue
        return False, ""


def kimi_approved_subagent(request: Any, response: Any) -> str:
    """Build the assistant tool_call line for an approved native Agent call."""
    if isinstance(request, (bytes, bytearray)):
        try:
            request_text = bytes(request).decode("utf-8")
        except UnicodeDecodeError:
            return ""
    elif isinstance(request, str):
        request_text = request
    else:
        return ""
    try:
        call = json.loads(request_text)
    except (ValueError, TypeError):
        return ""
    if not isinstance(call, dict) or _string_value(call.get("method")) != "agentflow/nativeApproval":
        return ""
    params = call.get("params")
    if not isinstance(params, dict):
        return ""
    if _string_value(params.get("name")) != "Agent":
        return ""
    call_id = _string_value(params.get("toolCallId"))
    if call_id == "":
        return ""
    arguments = ""
    found_params, params_raw = _object_field_raw(request_text, "params")
    if found_params:
        found_input, input_raw = _object_field_raw(params_raw, "input")
        if found_input:
            arguments = input_raw
    try:
        if isinstance(response, (bytes, bytearray)):
            approval = json.loads(bytes(response).decode("utf-8"))
        else:
            approval = json.loads(response)
    except (ValueError, TypeError, UnicodeDecodeError):
        return ""
    if not isinstance(approval, dict):
        return ""
    result = approval.get("result")
    if not isinstance(result, dict):
        return ""
    allow = result.get("allow")
    pending = result.get("pending")
    if not isinstance(allow, bool) or allow is not True:
        return ""
    if pending is not None and not isinstance(pending, bool):
        return ""
    if pending is True:
        return ""
    line = _go_json_marshal(
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call_id,
                    "function": {"name": "Agent", "arguments": arguments},
                }
            ],
        }
    )
    return line


def _conversation_child_activity(line: str) -> str:
    try:
        from .conversation_journal import conversation_child_activity

        return conversation_child_activity(line)
    except Exception:
        return '{"event":"hhcortex_subagent_activity","frame":' + line + "}"


class _HomeRoot:
    def __init__(self, home: str) -> None:
        self.home = home

    def path(self, rel: str) -> str:
        rel = rel.replace("\\", "/")
        parts = rel.split("/")
        if rel == "" or rel.startswith("/") or any(part == ".." for part in parts):
            raise ValueError(f"invalid root path {rel!r}")
        return os.path.join(self.home, *parts)

    def glob(self, pattern: str) -> list[str]:
        full_pattern = os.path.join(self.home, *pattern.replace("\\", "/").split("/"))
        out = []
        for path in sorted(glob.glob(full_pattern)):
            rel = os.path.relpath(path, self.home).replace("\\", "/")
            out.append(rel)
        return out


def _read_conversation_journal(
    home: _HomeRoot, rel: str, offset: int, read: Callable[[bytes], None]
) -> int:
    try:
        full = home.path(rel)
        info = os.lstat(full)
    except (OSError, ValueError):
        return offset
    if not stat_module.S_ISREG(info.st_mode) or info.st_size <= offset:
        return offset
    try:
        with open(full, "rb") as handle:
            try:
                handle.seek(offset)
                data = handle.read()
            except OSError:
                return offset
    except OSError:
        return offset
    position = offset
    while True:
        index = data.find(b"\n")
        if index < 0:
            return position
        line = data[: index + 1]
        data = data[index + 1 :]
        position += len(line)
        read(line)


def _decode_row(line: bytes) -> dict[str, Any] | None:
    try:
        row = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return row if isinstance(row, dict) else None


def _row_event(row: dict[str, Any]) -> dict[str, Any]:
    return _dict_value(row.get("event"))


def _event_args(event: dict[str, Any]) -> Any:
    if "args" in event:
        return raw_field_value(event.get("args"))
    return raw_field_value(None)


class KimiChildJournal:
    def __init__(self, path: str = "", task_id: str = "", call: str = "") -> None:
        self.path = path
        self.task_id = task_id
        self.offset = 0
        self.stream = ClaudeStream(parent=call)


class KimiSubagentObserver:
    """Binds Kimi subagent dispatches to child wire journals."""

    def __init__(self, home: str = "", publish: Callable[[str], None] | None = None) -> None:
        self.mu = threading.Lock()
        self.home = home
        self.publish = publish if publish is not None else (lambda _line: None)
        self.main: dict[str, int] = {}
        self.active: dict[str, KimiChildJournal] = {}
        self.stream = ClaudeStream()
        self._init_main_offsets()

    def _init_main_offsets(self) -> None:
        if self.home == "":
            return
        root = _HomeRoot(self.home)
        for path in root.glob(KIMI_MAIN_JOURNAL_PATTERN):
            try:
                info = os.lstat(root.path(path))
            except (OSError, ValueError):
                continue
            if stat_module.S_ISREG(info.st_mode):
                self.main[path] = info.st_size

    def collect(self) -> None:
        with self.mu:
            self._collect_locked()

    def _collect_locked(self) -> None:
        if self.home == "":
            return
        root = _HomeRoot(self.home)
        for path in root.glob(KIMI_MAIN_JOURNAL_PATTERN):
            offset = self.main.get(path, 0)
            agents_dir = "/".join(path.split("/")[:-2])

            def handle(line: bytes, agents: str = agents_dir) -> None:
                row = _decode_row(line)
                if row is not None:
                    self._main_event(root, agents, row)

            self.main[path] = _read_conversation_journal(root, path, offset, handle)
        for child in list(self.active.values()):
            self._child_events(root, child)

    def _main_event(self, home: _HomeRoot, agents: str, row: dict[str, Any]) -> None:
        key = agents + "/" + _string_value(row.get("subagentId"))
        row_type = _string_value(row.get("type"))
        event = _row_event(row)
        if row_type == "context.append_loop_event":
            if (
                _string_value(row.get("agentId")) == "main"
                and _string_value(event.get("type")) == "tool.call"
                and _string_value(event.get("name")) == "Agent"
            ):
                self._emit(
                    self.stream.tool_use(
                        _string_value(event.get("toolCallId")),
                        _string_value(event.get("name")),
                        _event_args(event),
                    )
                )
        elif row_type == "subagent.spawned":
            child_id = _string_value(row.get("subagentId"))
            dispatch_id = _string_value(row.get("parentToolCallId"))
            task_id = _string_value(row.get("taskId"))
            if (
                _string_value(row.get("callerAgentId")) != "main"
                or _string_value(row.get("parentAgentId")) != "main"
                or dispatch_id == ""
                or task_id == ""
                or not KIMI_CHILD_AGENT_ID.match(child_id)
                or self.active.get(key) is not None
            ):
                return
            self.active[key] = KimiChildJournal(
                path=key + "/wire.jsonl", task_id=task_id, call=dispatch_id
            )
            self._emit(self.stream.subagent_update(dispatch_id, task_id, "running", ""))
        elif row_type in (
            "subagent.completed",
            "subagent.failed",
            "subagent.cancelled",
            "subagent.stopped",
        ):
            child = self.active.get(key)
            if child is not None:
                self._child_events(home, child)
                status = row_type.removeprefix("subagent.")
                self._emit(
                    self.stream.subagent_update(
                        child.stream.parent,
                        child.task_id,
                        status,
                        _first_non_empty(child.stream.last_text, _string_value(row.get("resultSummary"))),
                    )
                )
                self.active.pop(key, None)

    def _child_events(self, home: _HomeRoot, child: KimiChildJournal) -> None:
        def handle(line: bytes) -> None:
            row = _decode_row(line)
            if row is None or _string_value(row.get("type")) != "context.append_loop_event":
                return
            event = _row_event(row)
            event_type = _string_value(event.get("type"))
            if event_type == "content.part":
                part = _dict_value(event.get("part"))
                part_type = _string_value(part.get("type"))
                if part_type == "text":
                    self._emit(child.stream.text(_string_value(part.get("text"))))
                elif part_type == "think":
                    self._emit(child.stream.thinking(_string_value(part.get("think"))))
            elif event_type == "tool.call":
                self._emit(
                    child.stream.tool_use(
                        _string_value(event.get("toolCallId")),
                        _string_value(event.get("name")),
                        _event_args(event),
                    )
                )
            elif event_type == "tool.result":
                result = _dict_value(event.get("result"))
                failure = error_text(result.get("error"))
                failed = result.get("isError") is True or failure != ""
                output = content_text(result.get("output"))
                self._emit(
                    child.stream.tool_result(
                        _string_value(event.get("toolCallId")),
                        failed,
                        _first_non_empty(failure, output),
                    )
                )

        child.offset = _read_conversation_journal(home, child.path, child.offset, handle)

    def _emit(self, lines: list[str]) -> None:
        for line in lines:
            self.publish(_conversation_child_activity(line))


def new_kimi_subagent_observer(home: str, publish: Callable[[str], None]) -> KimiSubagentObserver:
    return KimiSubagentObserver(home, publish)