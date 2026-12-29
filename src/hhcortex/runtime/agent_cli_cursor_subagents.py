"""Cursor subagent configuration helpers for the agent CLI."""

from __future__ import annotations

import glob
import json
import os
import stat as stat_module
import threading
import time
from collections.abc import Callable
from typing import Any

from .agent_cli_stream import (
    NATIVE_CONVERSATION_UUID,
    ClaudeStream,
    _dict_value,
    _slice_value,
    _string_value,
    raw_field_value,
)

CURSOR_SUBAGENT_FRAME_PREFIX = '{"hhcortex_cursor_subagent":'


def cursor_subagent_frame(line: str) -> str:
    """Unwrap an event emitted on the same pipe as Cursor's native output."""
    if line.startswith(CURSOR_SUBAGENT_FRAME_PREFIX):
        body = line[len(CURSOR_SUBAGENT_FRAME_PREFIX) :]
        if body.endswith("}"):
            return body[:-1]
        return body
    return ""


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


class CursorObservedTask:
    def __init__(self, parent: str = "", prompt: str = "", started: float = 0.0, call: str = "") -> None:
        self.parent = parent
        self.prompt = prompt
        self.started = started
        self.child = ""
        self.file = ""
        self.offset = 0
        self.stream = ClaudeStream(parent=call)
        self.open: list[str] = []
        self.finished = False

    def read(self, home: _HomeRoot) -> list[str]:
        out: list[str] = []

        def handle(row: dict[str, Any], next_offset: int) -> None:
            role = _string_value(row.get("role"))
            row_type = _string_value(row.get("type"))
            status = _string_value(row.get("status"))
            if role == "assistant" or (row_type == "turn_ended" and status == "success"):
                for call_id in self.open:
                    out.extend(self.stream.tool_result(call_id, False, ""))
                self.open = []
            if role == "assistant":
                message = _dict_value(row.get("message"))
                for index, item in enumerate(_slice_value(message.get("content"))):
                    block = _dict_value(item)
                    block_type = _string_value(block.get("type"))
                    if block_type == "text":
                        out.extend(self.stream.text(_string_value(block.get("text"))))
                    elif block_type == "tool_use":
                        call_id = f"{self.stream.parent}/{next_offset}/{index}"
                        self.open.append(call_id)
                        input_value = raw_field_value(block.get("input")) if "input" in block else raw_field_value(None)
                        out.extend(self.stream.tool_use(call_id, _string_value(block.get("name")), input_value))
            if row_type == "turn_ended":
                mapped = status
                if mapped == "success":
                    mapped = "completed"
                elif mapped == "error":
                    mapped = "failed"
                elif mapped == "aborted":
                    mapped = "cancelled"
                terminal = ClaudeStream().subagent_update(self.stream.parent, self.child, mapped, self.stream.last_text)
                if len(terminal) != 0:
                    self.finished = True
                    out.extend(terminal)

        self.offset = _read_cursor_transcript(home, self.file, self.offset, handle)
        return out


def _read_cursor_transcript(
    home: _HomeRoot, path: str, offset: int, read: Callable[[dict[str, Any], int], None]
) -> int:
    try:
        full = home.path(path)
        with open(full, "rb") as handle:
            try:
                info = os.fstat(handle.fileno())
            except OSError:
                return offset
            if not stat_module.S_ISREG(info.st_mode) or info.st_size <= offset:
                return offset
            try:
                handle.seek(offset)
                data = handle.read()
            except OSError:
                return offset
    except (OSError, ValueError):
        return offset
    position = offset
    while True:
        index = data.find(b"\n")
        if index < 0:
            return position
        line = data[: index + 1]
        data = data[index + 1 :]
        position += len(line)
        try:
            row = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(row, dict):
            continue
        read(row, position)


def cursor_child_turn(home: _HomeRoot, path: str, prompt: str) -> tuple[int, bool]:
    start = 0
    match = False

    def handle(row: dict[str, Any], next_offset: int) -> None:
        nonlocal start, match
        if _string_value(row.get("role")) != "user":
            return
        start = next_offset
        match = False
        message = _dict_value(row.get("message"))
        for item in _slice_value(message.get("content")):
            block = _dict_value(item)
            text = _string_value(block.get("text"))
            _, sep, query = text.partition("<user_query>")
            found = sep != ""
            query, end_sep, _ = query.partition("</user_query>")
            ended = end_sep != ""
            if found and ended and query.strip() == prompt:
                match = True

    _read_cursor_transcript(home, path, 0, handle)
    return start, match


class CursorSubagentObserver:
    """Observes Cursor children through per-child transcripts."""

    def __init__(self, home: str = "", publish: Callable[[str], None] | None = None) -> None:
        self.mu = threading.Lock()
        self.home = home
        self.publish = publish if publish is not None else (lambda _line: None)
        self.tasks: dict[str, CursorObservedTask] = {}

    def watch(self, ctx: Any = None) -> Callable[[], None]:
        del ctx
        stop = threading.Event()

        def run() -> None:
            while not stop.wait(0.3):
                with self.mu:
                    self._collect_locked()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def cancel() -> None:
            stop.set()
            thread.join(timeout=5)
            with self.mu:
                self._collect_locked()

        return cancel

    def forward(self, line: str, native: Callable[[], None]) -> None:
        if '"taskToolCall"' not in line:
            native()
            return
        try:
            frame = json.loads(line)
        except (ValueError, TypeError):
            frame = None
        if not isinstance(frame, dict):
            native()
            return
        tool = _dict_value(frame.get("tool_call"))
        task = tool.get("taskToolCall")
        phase = _string_value(frame.get("subtype"))
        call = _string_value(frame.get("call_id"))
        session = _string_value(frame.get("session_id"))
        if (
            _string_value(frame.get("type")) != "tool_call"
            or not isinstance(task, dict)
            or call == ""
            or not NATIVE_CONVERSATION_UUID.match(session)
        ):
            native()
            return
        with self.mu:
            if phase == "started":
                native()
                started_raw = _string_value(tool.get("startedAtMs"))
                try:
                    started = int(started_raw, 10)
                except ValueError:
                    started = 0
                if started == 0:
                    timestamp = frame.get("timestamp_ms")
                    started = int(timestamp) if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool) else 0
                start_time = time.time()
                if started > 0:
                    start_time = started / 1000.0
                args = _dict_value(task.get("args"))
                prompt = _string_value(args.get("prompt")).strip()
                self.tasks[call] = CursorObservedTask(
                    parent=session, prompt=prompt, started=start_time, call=call
                )
                return
            observed = self.tasks.get(call)
            if observed is not None and phase == "completed":
                result = _dict_value(_dict_value(task.get("result")).get("success"))
                agent_id = _string_value(result.get("agentId"))
                if NATIVE_CONVERSATION_UUID.match(agent_id):
                    observed.child = agent_id
                self._collect_locked()
                if result.get("isBackground") is not True:
                    self.tasks.pop(call, None)
            native()

    def _collect_locked(self) -> None:
        if len(self.tasks) == 0:
            return
        root = _HomeRoot(self.home)
        for task_id, task in list(self.tasks.items()):
            if task.finished:
                self.tasks.pop(task_id, None)
                continue
            if task.file == "":
                self._bind(root, task)
            if task.file != "":
                self._emit(task.read(root))

    def _bind(self, home: _HomeRoot, task: CursorObservedTask) -> None:
        # Before Task completion, match only an unambiguous native child under
        # this session whose first prompt is exactly the dispatched prompt.
        if task.prompt == "":
            return
        if task.child == "":
            for other in self.tasks.values():
                if (
                    other is not task
                    and other.parent == task.parent
                    and other.prompt == task.prompt
                    and other.file == ""
                ):
                    return
        name = task.child
        if name == "":
            name = "*"
        pattern = os.path.join(
            self.home,
            ".cursor",
            "projects",
            "*",
            "agent-transcripts",
            task.parent,
            "subagents",
            name + ".jsonl",
        )
        match = ""
        offset = 0
        for path in sorted(glob.glob(pattern)):
            rel = os.path.relpath(path, self.home).replace("\\", "/")
            try:
                info = os.lstat(path)
            except OSError:
                continue
            child = os.path.basename(path)
            child = child.removesuffix(".jsonl")
            if (
                not stat_module.S_ISREG(info.st_mode)
                or info.st_mtime < task.started
                or not NATIVE_CONVERSATION_UUID.match(child)
            ):
                continue
            start, ok = cursor_child_turn(home, rel, task.prompt)
            if ok:
                if match != "":
                    return
                match, offset = rel, start
        if match != "":
            task.file, task.offset = match, offset
            task.child = os.path.basename(match).removesuffix(".jsonl")

    def _emit(self, frames: list[str]) -> None:
        for frame in frames:
            self.publish(CURSOR_SUBAGENT_FRAME_PREFIX + frame + "}")