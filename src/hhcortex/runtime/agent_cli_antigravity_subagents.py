"""Antigravity subagent configuration helpers for the agent CLI."""

from __future__ import annotations

import json
import os
import stat as stat_module
import threading
from dataclasses import dataclass, field
from typing import Any

from .agent_cli_stream import (
    NATIVE_CONVERSATION_UUID,
    ClaudeStream,
    _dict_value,
    _go_json_marshal,
    _slice_value,
    _string_value,
    error_text,
    raw_field_value,
)


def antigravity_subagents(s: ClaudeStream, step: dict[str, Any], index: int) -> list[str]:
    info = _dict_value(step.get("subagent_info"))
    parent = _string_value(step.get("conversation_id"))
    out: list[str] = []
    for ordinal, item in enumerate(_slice_value(info.get("subagents"))):
        agent = _dict_value(item)
        call_id = antigravity_dispatch_id(parent, index, ordinal)
        out.extend(
            s.tool_use(
                call_id,
                "Agent",
                {
                    "subagent_type": agent.get("type_name"),
                    "description": agent.get("role"),
                    "prompt": agent.get("initial_prompt"),
                },
            )
        )
        child = _string_value(agent.get("conversation_id"))
        if child != "":
            # The DONE launch step supplies the child ID while its work is
            # still running. Its own transcript supplies the terminal status.
            out.extend(s.subagent_update(call_id, child, "running", ""))
        elif _string_value(step.get("state")) in ("ERROR", "FAILED"):
            out.extend(s.tool_result(call_id, True, error_text(step.get("error"))))
    return out


def antigravity_dispatch_id(parent: str, index: int, ordinal: int) -> str:
    return f"{parent}#{index}/subagent/{ordinal}"


def _parse_args(raw: Any, present: bool = True) -> Any:
    if not present:
        return raw_field_value(None)
    return raw_field_value(raw)


@dataclass
class AntigravityChildStep:
    index: int = 0
    type: str = ""
    status: str = ""
    content: str = ""
    thinking: str = ""
    tool_calls: list[Any] = field(default_factory=list)

    @classmethod
    def from_wire(cls, data: dict[str, Any]) -> AntigravityChildStep:
        raw_calls = data.get("tool_calls")
        calls: list[Any] = []
        if isinstance(raw_calls, list):
            for item in raw_calls:
                call = _dict_value(item)
                calls.append(
                    {
                        "name": _string_value(call.get("name")),
                        "args": _parse_args(call.get("args"), "args" in call),
                    }
                )
        return cls(
            index=int(data.get("step_index") or 0),
            type=_string_value(data.get("type")),
            status=_string_value(data.get("status")),
            content=_string_value(data.get("content")),
            thinking=_string_value(data.get("thinking")),
            tool_calls=calls,
        )


class _HomeRoot:
    def __init__(self, home: str) -> None:
        self.home = home

    def _path(self, rel: str) -> str:
        rel = rel.replace("\\", "/")
        parts = rel.split("/")
        if rel == "" or rel.startswith("/") or any(part == ".." for part in parts):
            raise ValueError(f"invalid root path {rel!r}")
        return os.path.join(self.home, *parts)

    def lstat(self, rel: str) -> os.stat_result:
        return os.lstat(self._path(rel))

    def read_bytes(self, rel: str) -> bytes:
        with open(self._path(rel), "rb") as handle:
            return handle.read()


class AntigravityChild:
    def __init__(self, parent: str = "", call: str = "") -> None:
        self.parent = parent
        self.stream = ClaudeStream(parent=call)
        self.steps: dict[int, AntigravityChildStep] = {}
        self.open: list[str] = []
        self.size = 0
        self.modified = 0
        self.finished = False

    def read(self, home: _HomeRoot, brain: str, child_id: str) -> tuple[list[str], str, str]:
        transcript = f"{brain}/{child_id}/.system_generated/logs/transcript.jsonl"
        out: list[str] = []
        last = AntigravityChildStep()
        try:
            info = home.lstat(transcript)
        except OSError:
            info = None
        if (
            info is not None
            and stat_module.S_ISREG(info.st_mode)
            and (info.st_size != self.size or info.st_mtime_ns != self.modified)
        ):
            try:
                raw = home.read_bytes(transcript)
            except OSError:
                raw = None
            if raw is not None:
                for line in raw.split(b"\n"):
                    if len(line) == 0:
                        continue
                    try:
                        data = json.loads(line.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(data, dict):
                        continue
                    step = AntigravityChildStep.from_wire(data)
                    out.extend(self.record(step))
                    last = step
                self.size = info.st_size
                self.modified = info.st_mtime_ns
        descriptor = "/".join([brain, self.parent, ".system_generated", "subagents", child_id + ".json"])
        try:
            raw_descriptor = home.read_bytes(descriptor)
        except OSError:
            raw_descriptor = None
        if raw_descriptor is not None:
            try:
                state = json.loads(raw_descriptor.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                state = None
            if isinstance(state, dict) and _string_value(state.get("conversationId")) == child_id:
                status = _string_value(state.get("state"))
                if status in ("SUBAGENT_STATE_KILLED", "SUBAGENT_STATE_STOPPED"):
                    return out, "stopped", ""
                if status == "SUBAGENT_STATE_FAILED":
                    return out, "failed", ""
        if last.type == "PLANNER_RESPONSE":
            if last.status in ("ERROR", "FAILED"):
                return out, "failed", last.content
            if last.status == "CANCELLED":
                return out, "cancelled", last.content
            if last.status == "DONE" and len(last.tool_calls) == 0:
                return out, "completed", last.content
        return out, "", ""

    def record(self, step: AntigravityChildStep) -> list[str]:
        out: list[str] = []
        previous = self.steps.get(step.index)
        seen = previous is not None
        previous_thinking = previous.thinking if previous else ""
        previous_content = previous.content if previous else ""
        previous_calls = len(previous.tool_calls) if previous else 0
        if step.type == "PLANNER_RESPONSE":
            key = f"planner-{step.index}"
            for kind, old, text in (
                ("thinking", previous_thinking, step.thinking),
                ("text", previous_content, step.content),
            ):
                if text.startswith(old):
                    delta = text[len(old) :]
                    if delta != "":
                        out.extend(self.stream.delta(key + "-" + kind, kind, delta))
            for index in range(previous_calls, len(step.tool_calls)):
                tool = step.tool_calls[index]
                if isinstance(tool, dict):
                    name = _string_value(tool.get("name"))
                    args = tool.get("args")
                else:
                    name, args = "", None
                call_id = f"{self.stream.parent}/{step.index}/{index}"
                self.open.append(call_id)
                out.extend(self.stream.tool_use(call_id, name, args))
        elif step.type == "GENERIC":
            if not seen and len(self.open) > 0 and step.status == "DONE":
                failed = "\nCommand failed to run:" in step.content
                out.extend(self.stream.tool_result(self.open[0], failed, step.content))
                self.open = self.open[1:]
        self.steps[step.index] = step
        return out


def _conversation_child_activity(line: str) -> str:
    try:
        from .conversation_journal import conversation_child_activity

        return conversation_child_activity(line)
    except Exception:
        return '{"event":"hhcortex_subagent_activity","frame":' + line + "}"


class AntigravitySubagentObserver:
    """Watches Antigravity child transcripts written while the parent runs."""

    def __init__(self, home: str = "") -> None:
        self.mu = threading.Lock()
        self.home = home
        self.children: dict[str, AntigravityChild] = {}

    def observe(self, line: str) -> list[str]:
        try:
            frame = json.loads(line)
        except (ValueError, TypeError):
            return []
        if not isinstance(frame, dict):
            return []
        event = _string_value(frame.get("event"))
        step = _dict_value(frame.get("step_update"))
        step_kind = _string_value(step.get("step_type"))
        if event == "result" or event == "system_message" or step_kind == "system_message":
            return self.collect()
        parent = _string_value(step.get("conversation_id"))
        if event != "step_update" or step_kind != "subagent" or not NATIVE_CONVERSATION_UUID.match(parent):
            return []
        with self.mu:
            info = _dict_value(step.get("subagent_info"))
            index = step.get("step_index")
            index = int(index) if isinstance(index, (int, float)) and not isinstance(index, bool) else 0
            for ordinal, item in enumerate(_slice_value(info.get("subagents"))):
                child = _dict_value(item)
                child_id = _string_value(child.get("conversation_id"))
                if child_id == parent or not NATIVE_CONVERSATION_UUID.match(child_id):
                    continue
                call = antigravity_dispatch_id(parent, index, ordinal)
                previous = self.children.get(child_id)
                if previous is None or previous.stream.parent != call:
                    next_child = AntigravityChild(parent=parent, call=call)
                    if previous is not None:
                        next_child.steps = previous.steps
                    self.children[child_id] = next_child
        return []

    def collect(self) -> list[str]:
        with self.mu:
            if len(self.children) == 0:
                return []
            root = _HomeRoot(self.home)
            brain = ".gemini/antigravity-cli/brain"
            out: list[str] = []
            for child_id, child in self.children.items():
                if child.finished:
                    continue
                progress, status, summary = child.read(root, brain, child_id)
                for line in progress:
                    out.append(_conversation_child_activity(line))
                if status == "":
                    continue
                child.finished = True
                frame = _go_json_marshal(
                    {
                        "event": "hhcortex_subagent_outcome",
                        "task_id": child_id,
                        "call_id": child.stream.parent,
                        "status": status,
                        "summary": summary,
                    }
                )
                out.append(frame)
            return out