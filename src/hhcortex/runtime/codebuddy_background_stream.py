"""CodeBuddy SOP stdin stream and background-child observation."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
from typing import Any

from hhcortex.domain.models import TelemetryEvent

CODE_BUDDY_BACKGROUND_AGENT_INSTRUCTIONS = (
    "CodeBuddy can run an Agent in the background with run_in_background=true. Continue independent work after "
    "dispatch and wait when you need the result.\n"
    "If the Agent call assigns a team, ask the member to send its result to the leader and wait for the matching "
    "inbox message. TaskOutput reports teammate status.\n"
    "For a standalone background Agent, use TaskOutput with block=true to collect the result."
)

CodeBuddyBackgroundAgentInstructions = CODE_BUDDY_BACKGROUND_AGENT_INSTRUCTIONS
CODE_BUDDY_BACKGROUND_TIMEOUT_EVENT = "agent.background.timeout"
CodeBuddyBackgroundTimeoutEvent = CODE_BUDDY_BACKGROUND_TIMEOUT_EVENT
CODE_BUDDY_BACKGROUND_RESULT_GRACE = 5.0


class _AsyncEvent:
    """Small async-waitable event that can be set from a timer thread."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def set(self) -> None:
        self._event.set()

    def clear(self) -> None:
        self._event.clear()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        while not self._event.is_set():
            await asyncio.sleep(0.01)


class _SOPInputReader:
    """In-memory stdin stream whose read() waits until data or EOF."""

    def __init__(self, data: bytes) -> None:
        self._condition = threading.Condition()
        self._buffer = bytearray(data)
        self._closed = False

    def _read_blocking(self, n: int) -> bytes:
        with self._condition:
            while not self._buffer and not self._closed:
                self._condition.wait(0.05)
            if not self._buffer:
                return b""
            if n is None or n < 0:
                out = bytes(self._buffer)
                self._buffer.clear()
                return out
            out = bytes(self._buffer[:n])
            del self._buffer[:n]
            return out

    async def read(self, n: int = -1) -> bytes:
        return await asyncio.to_thread(self._read_blocking, n)

    def readline(self, size: int = -1) -> bytes:
        out = bytearray()
        with self._condition:
            while True:
                if self._buffer:
                    index = self._buffer.find(b"\n")
                    if index >= 0:
                        end = index + 1
                        if size is not None and size >= 0:
                            end = min(end, size)
                        out.extend(self._buffer[:end])
                        del self._buffer[:end]
                        return bytes(out)
                    if size is not None and size >= 0 and len(out) + len(self._buffer) >= size:
                        take = size - len(out)
                        out.extend(self._buffer[:take])
                        del self._buffer[:take]
                        return bytes(out)
                    out.extend(self._buffer)
                    self._buffer.clear()
                if self._closed:
                    return bytes(out)
                self._condition.wait(0.05)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def is_closed(self) -> bool:
        with self._condition:
            return self._closed


class code_buddy_background_stream:
    def __init__(self, input_stream: Any) -> None:
        self.mu = threading.Lock()
        self.input = input_stream
        self.active: set[str] = set()
        self.parent_done = False
        self.closed = False
        self.drained = _AsyncEvent()
        self.grace_timer: threading.Timer | None = None
        self.timed_out = False

    def observe_stdout(self, line: str) -> None:
        line = (line or "").strip()
        if line == "" or line[0] != "{":
            return
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        typ = str(event.get("type") or "")
        if typ == "result":
            if str(event.get("parent_tool_use_id") or "") == "":
                self.finish_parent(bool(event.get("is_error") is True))
        elif typ == "error":
            if str(event.get("parent_tool_use_id") or "") == "":
                self.finish_parent(True)
        elif typ == "system":
            self.observe_task(event, None)

    ObserveStdout = observe_stdout

    def finish_parent(self, failed: bool) -> None:
        with self.mu:
            if self.closed:
                return
            if failed or len(self.active) == 0:
                self.close_locked(True)
                return
            if not self.parent_done:
                self.parent_done = True
                delay = CODE_BUDDY_BACKGROUND_RESULT_GRACE
                timer = threading.Timer(delay, self._on_grace_timeout)
                timer.daemon = True
                self.grace_timer = timer
                timer.start()

    FinishParent = finish_parent

    def _on_grace_timeout(self) -> None:
        with self.mu:
            if not self.closed:
                self.timed_out = True
                self.close_locked(True)

    def close_locked(self, drained: bool) -> None:
        if self.closed:
            return
        self.closed = True
        if self.grace_timer is not None:
            self.grace_timer.cancel()
        if drained:
            self.drained.set()
        try:
            self.input.close()
        except Exception:
            pass

    CloseLocked = close_locked

    def stop(self) -> None:
        with self.mu:
            self.close_locked(False)

    Stop = stop

    def is_drained(self) -> bool:
        return self.drained.is_set()

    IsDrained = is_drained

    def timeout_event(self) -> TelemetryEvent:
        with self.mu:
            if not self.timed_out:
                return TelemetryEvent()
            return TelemetryEvent(
                category="lifecycle",
                name=CODE_BUDDY_BACKGROUND_TIMEOUT_EVENT,
                phase="finish",
                level="warn",
                message=(
                    f"CodeBuddy 父 Agent 已结束，{len(self.active)} 个后台子 Agent 未在 5s 内报告完成，关闭命令输入"
                ),
                attributes={"taskIds": sorted(self.active), "graceMs": 5000},
            )

    TimeoutEvent = timeout_event

    def observe_task(self, raw: dict[str, Any], emit: Any) -> None:
        task_id = str(raw.get("task_id") or "")
        if task_id == "":
            return
        with self.mu:
            phase, status = self.update_task_locked(raw, task_id)
        if phase == "" or emit is None:
            return
        message = "CodeBuddy 子 Agent 已后台启动"
        attributes: dict[str, Any] = {"taskId": task_id}
        if status != "":
            attributes["status"] = status
            message = "CodeBuddy 子 Agent 后台任务结束"
        emit(
            TelemetryEvent(
                category="lifecycle",
                name="agent.background",
                phase=phase,
                message=message,
                session_id=str(raw.get("session_id") or ""),
                tool_call_id=str(raw.get("tool_use_id") or ""),
                attributes=attributes,
            )
        )

    ObserveTask = observe_task

    def update_task_locked(self, raw: dict[str, Any], task_id: str) -> tuple[str, str]:
        if self.closed:
            return "", ""
        subtype = str(raw.get("subtype") or "")
        if subtype == "task_started":
            task_type = str(raw.get("task_type") or "")
            if task_type.lower() != "agent" and not task_id.startswith("agent-"):
                return "", ""
            self.active.add(task_id)
            return "start", ""
        if subtype in ("task_updated", "task_notification"):
            if task_id not in self.active:
                return "", ""
            patch = raw.get("patch")
            patch = patch if isinstance(patch, dict) else {}
            status = str(raw.get("status") or "") or str(patch.get("status") or "")
            if status not in ("completed", "failed", "stopped", "killed", "cancelled"):
                return "", ""
            self.active.discard(task_id)
            if self.parent_done and len(self.active) == 0:
                self.close_locked(True)
            return "finish", status
        return "", ""

    UpdateTaskLocked = update_task_locked


def new_code_buddy_background_stream(input_stream: Any) -> code_buddy_background_stream:
    return code_buddy_background_stream(input_stream)


NewCodeBuddyBackgroundStream = new_code_buddy_background_stream


def code_buddy_sop_drain_deadline(observer: Any, ctx: Any) -> _AsyncEvent | None:
    adapter = getattr(observer, "adapter", None)
    if adapter is None:
        return None
    stream = getattr(adapter, "code_buddy_stream", None)
    if stream is None:
        return None
    return stream.drained


def sop_drain_deadline(observer: Any, ctx: Any) -> Any:
    adapter = getattr(observer, "adapter", None)
    if adapter is None:
        return None
    completed = getattr(adapter, "completed", None)
    if callable(completed):
        return completed()
    stream = getattr(adapter, "code_buddy_stream", None)
    if stream is not None:
        return stream.drained
    return getattr(adapter, "done", None)


def open_sop_input(observer: Any, command: Any) -> tuple[Any, Any, BaseException | None]:
    data = getattr(command, "code_buddy_sop_input", None)
    if not data:
        return command, (lambda: None), None
    adapter = getattr(observer, "adapter", None)
    if observer is None or adapter is None:
        return command, None, RuntimeError("CodeBuddy SOP stdin requires a protocol observer")
    return open_adapter_sop_input(adapter, command)


def open_adapter_sop_input(adapter: Any, command: Any) -> tuple[Any, Any, BaseException | None]:
    data = getattr(command, "code_buddy_sop_input", None)
    if not data:
        return command, (lambda: None), None
    raw = bytes(data)
    reader = _SOPInputReader(raw)
    out = copy.copy(command)
    out.stdin = reader
    stream = new_code_buddy_background_stream(reader)
    adapter.code_buddy_stream = stream

    def close() -> None:
        stream.stop()
        reader.close()

    return out, close, None


__all__ = [
    "CODE_BUDDY_BACKGROUND_AGENT_INSTRUCTIONS",
    "CODE_BUDDY_BACKGROUND_RESULT_GRACE",
    "CODE_BUDDY_BACKGROUND_TIMEOUT_EVENT",
    "CodeBuddyBackgroundAgentInstructions",
    "CodeBuddyBackgroundTimeoutEvent",
    "code_buddy_background_stream",
    "code_buddy_sop_drain_deadline",
    "new_code_buddy_background_stream",
    "open_adapter_sop_input",
    "open_sop_input",
    "sop_drain_deadline",
]