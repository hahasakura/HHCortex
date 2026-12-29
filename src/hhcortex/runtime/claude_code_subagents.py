"""Claude Code subagent configuration helpers."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from typing import Any

from .agent_cli_kimi_subagents import _HomeRoot, _read_conversation_journal
from .agent_cli_stream import (
    NATIVE_CONVERSATION_UUID,
    ClaudeStream,
    _dict_value,
    _slice_value,
    _string_value,
)

CLAUDE_CODE_CHILD_ID = re.compile(r"^a[0-9a-fA-F]+$")


class ClaudeCodeSidechain:
    def __init__(self, session: str = "", call: str = "") -> None:
        self.session = session
        self.file = ""
        self.offset = 0
        self.stream = ClaudeStream(parent=call)


class ClaudeCodeSubagentObserver:
    """Forwards a Claude Code background child's prose blocks from its sidechain."""

    def __init__(self, home: str = "", publish: Callable[[str], None] | None = None) -> None:
        self.mu = threading.Lock()
        self.home = home
        self.publish = publish if publish is not None else (lambda _line: None)
        self.active: dict[str, ClaudeCodeSidechain] = {}

    def forward(self, line: str, native: Callable[[], None]) -> None:
        if '"task_' not in line:
            native()
            return
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            event = None
        if (
            not isinstance(event, dict)
            or _string_value(event.get("type")) != "system"
            or not CLAUDE_CODE_CHILD_ID.match(_string_value(event.get("task_id")))
        ):
            native()
            return
        task_id = _string_value(event.get("task_id"))
        call_id = _string_value(event.get("tool_use_id"))
        session = _string_value(event.get("session_id"))
        subtype = _string_value(event.get("subtype"))
        with self.mu:
            if subtype in ("task_started", "task_progress"):
                native()
                if (
                    call_id != ""
                    and NATIVE_CONVERSATION_UUID.match(session)
                    and self.active.get(task_id) is None
                ):
                    self.active[task_id] = ClaudeCodeSidechain(session=session, call=call_id)
                return
            if subtype == "task_notification":
                self._collect_locked()
                self.active.pop(task_id, None)
            native()

    def collect(self) -> None:
        with self.mu:
            self._collect_locked()

    def _collect_locked(self) -> None:
        if len(self.active) == 0:
            return
        root = _HomeRoot(self.home)
        for task_id, child in list(self.active.items()):
            if child.file == "":
                pattern = (
                    f".claude/projects/*/{child.session}/subagents/agent-{task_id}.jsonl"
                )
                paths = root.glob(pattern)
                if len(paths) == 1:
                    child.file = paths[0]
            if child.file != "":
                child.offset = _read_conversation_journal(
                    root,
                    child.file,
                    child.offset,
                    lambda line, c=child, tid=task_id: self._read_block(c, tid, line),
                )

    def _read_block(self, child: ClaudeCodeSidechain, task_id: str, line: bytes) -> None:
        try:
            row = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(row, dict):
            return
        if (
            _string_value(row.get("type")) != "assistant"
            or row.get("isSidechain") is not True
            or _string_value(row.get("agentId")) != task_id
            or _string_value(row.get("sessionId")) != child.session
        ):
            return
        message = _dict_value(row.get("message"))
        for item in _slice_value(message.get("content")):
            block: dict[str, Any] = _dict_value(item)
            frames: list[str] = []
            block_type = _string_value(block.get("type"))
            if block_type == "text":
                frames = child.stream.text(_string_value(block.get("text")))
            elif block_type == "thinking":
                frames = child.stream.thinking(_string_value(block.get("thinking")))
            for frame in frames:
                self.publish(frame)