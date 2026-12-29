"""Assistant background task dispatch tracking."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any

_BACKGROUND_TASK_ID = re.compile(r"(?i)\btask[ _]?id:[ \t]*([a-z0-9][a-z0-9_-]*)\b")
_BACKGROUND_AGENT_ID = re.compile(r"(?im)^agent[ _]?id:[ \t]*([a-z0-9][a-z0-9_-]*)\b")


def _get(obj: Any, name: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _set(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


@dataclass
class AssistantBackgroundTask:
    parent: str = ""
    background: bool = False
    terminal: Any = None

    def finish(self, event: Any) -> tuple[Any, bool]:
        previous = self.terminal
        if previous is not None and _get(previous, "kind", ""):
            same_failure = bool(_get(previous, "failed", False)) == bool(_get(event, "failed", False))
            prev_output = _get(previous, "output", "")
            event_output = _get(event, "output", "")
            if not same_failure or prev_output or not event_output:
                return {}, False
            previous = copy.copy(previous)
            _set(previous, "output", event_output)
            if not _get(previous, "agent_id", ""):
                _set(previous, "agent_id", _get(event, "agent_id", ""))
            event = previous
        self.terminal = event
        return event, True


@dataclass
class AssistantTaskEvent:
    subtype: str = ""
    task_id: str = ""
    tool_use_id: str = ""
    status: str = ""
    summary: str = ""
    is_backgrounded: bool | None = None
    patch_status: str = ""
    patch_tool_use_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "subtype": self.subtype,
            "task_id": self.task_id,
            "tool_use_id": self.tool_use_id,
            "status": self.status,
            "summary": self.summary,
        }
        if self.is_backgrounded is not None:
            out["is_backgrounded"] = self.is_backgrounded
        out["patch"] = {"status": self.patch_status, "tool_use_id": self.patch_tool_use_id}
        return out


@dataclass
class AssistantDispatchResult:
    is_async: bool = False
    status: str = ""
    task_id: str = ""
    agent_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {
            "isAsync": self.is_async,
            "status": self.status,
            "task_id": self.task_id,
            "agentId": self.agent_id,
        }


def _dispatch_tool(name: str) -> bool:
    return (name or "").strip().lower() in ("agent", "task", "dispatch_agent", "spawn_agent")


def _agent_report(text: str) -> str:
    return (text or "").strip()


def first_non_empty(*values: str) -> str:
    for value in values:
        if (value or "").strip() != "":
            return value
    return ""


def background_receipt_task_id(text: str) -> str:
    value = text or ""
    if not (
        value.startswith(
            ("Async agent launched successfully.", "Task started in background", "Spawned successfully."),
        )
    ):
        return ""
    match = _BACKGROUND_TASK_ID.search(value)
    if match:
        return match.group(1)
    match = _BACKGROUND_AGENT_ID.search(value)
    if match:
        return match.group(1)
    return ""


class AssistantBackgroundTasks:
    def __init__(self) -> None:
        self.dispatches: dict[str, AssistantBackgroundTask] = {}
        self.task_calls: dict[str, str] = {}
        self.unbound: dict[str, AssistantTaskEvent] = {}

    def start(self, event: Any, parent: str = "") -> None:
        event_id = _get(event, "id", "")
        if not event_id or not _dispatch_tool(_get(event, "tool", "")):
            return
        self.dispatches.setdefault(event_id, AssistantBackgroundTask(parent=parent))

    def result(self, event: Any, text: str, metadata: Any) -> tuple[Any, bool]:
        event_id = _get(event, "id", "")
        task = self.dispatches.get(event_id)
        if task is None:
            return event, True
        native: dict[str, Any] = {}
        if isinstance(metadata, (str, bytes)):
            try:
                decoded = json.loads(metadata)
                if isinstance(decoded, dict):
                    native = decoded
            except Exception:
                native = {}
        elif isinstance(metadata, dict):
            native = metadata
        native_result = AssistantDispatchResult(
            is_async=bool(native.get("isAsync", native.get("is_async", False))),
            status=str(native.get("status", "") or ""),
            task_id=str(native.get("task_id", native.get("taskId", "")) or ""),
            agent_id=str(native.get("agentId", native.get("agent_id", "")) or ""),
        )
        if not _get(event, "failed", False):
            if native_result.is_async or native_result.status == "async_launched":
                task.background = True
                task_id = first_non_empty(native_result.task_id, native_result.agent_id)
                if not task_id:
                    task_id = background_receipt_task_id(text)
                if task_id:
                    return self.bind(event_id, task_id)
                return event, False
            task_id = background_receipt_task_id(text)
            if task_id:
                task.background = True
                return self.bind(event_id, task_id)
            if task.background and native_result.status != "completed":
                return event, False
            if native_result.agent_id:
                _set(event, "agent_id", native_result.agent_id)
        if not _get(event, "output", ""):
            _set(event, "output", _agent_report(text))
        return task.finish(event)

    def bind(self, call_id: str, task_id: str) -> tuple[Any, bool]:
        self.task_calls[task_id] = call_id
        outcome = self.unbound.pop(task_id, None)
        if outcome is not None:
            return self.notification(outcome)
        return {}, False

    def notification(self, event: Any) -> tuple[Any, bool]:
        task_id = str(_get(event, "task_id", _get(event, "taskId", "")) or "").strip()
        if not self.dispatches or not task_id:
            return {}, False
        if isinstance(event, dict):
            patch = event.get("patch") or {}
            call_id = first_non_empty(
                str(event.get("tool_use_id") or event.get("toolUseId") or "").strip(),
                str(patch.get("tool_use_id") or patch.get("toolUseId") or "").strip(),
            )
            subtype = str(event.get("subtype") or "")
            status = str(event.get("status") or "")
            summary = str(event.get("summary") or "")
            is_backgrounded = event.get("is_backgrounded", event.get("isBackgrounded"))
            patch_status = str(patch.get("status") or "")
            patch_tool = str(patch.get("tool_use_id") or patch.get("toolUseId") or "").strip()
        else:
            call_id = first_non_empty(
                str(getattr(event, "tool_use_id", "") or "").strip(),
                str(getattr(event, "patch_tool_use_id", "") or "").strip(),
            )
            subtype = str(getattr(event, "subtype", "") or "")
            status = str(getattr(event, "status", "") or "")
            summary = str(getattr(event, "summary", "") or "")
            is_backgrounded = getattr(event, "is_backgrounded", None)
            patch_status = str(getattr(event, "patch_status", "") or "")
            patch_tool = str(getattr(event, "patch_tool_use_id", "") or "").strip()
        if self.dispatches.get(call_id) is None:
            call_id = self.task_calls.get(task_id, "")
        task = self.dispatches.get(call_id)
        if subtype == "task_started":
            if task is not None and not (task.terminal and _get(task.terminal, "kind", "")):
                if is_backgrounded:
                    task.background = True
                return self.bind(call_id, task_id)
        elif subtype in ("task_updated", "task_notification"):
            status = first_non_empty(status, patch_status)
            if status in ("completed", "failed", "stopped", "killed", "cancelled", "canceled", "interrupted"):
                if task is None:
                    prior = self.unbound.get(task_id)
                    if prior is None:
                        self.unbound[task_id] = AssistantTaskEvent(
                            subtype=subtype,
                            task_id=task_id,
                            tool_use_id=str(_get(event, "tool_use_id", "") or ""),
                            status=status,
                            summary=summary,
                            is_backgrounded=is_backgrounded,
                            patch_status=patch_status,
                            patch_tool_use_id=patch_tool,
                        )
                    elif prior.summary == "" and first_non_empty(prior.status, prior.patch_status) == status:
                        prior = copy.copy(prior)
                        prior.summary = summary
                        self.unbound[task_id] = prior
                    return {}, False
                if status == "killed":
                    status = "stopped"
                elif status == "canceled":
                    status = "cancelled"
                done = {
                    "kind": "toolDone",
                    "id": call_id,
                    "parent": task.parent,
                    "agent_id": task_id,
                    "failed": status != "completed",
                    "outcome": status,
                    "output": summary,
                }
                return task.finish(done)
        return {}, False


class AssistantBackgroundTasksMixin:
    """Background task helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AssistantBackgroundTask",
    "AssistantBackgroundTasks",
    "AssistantBackgroundTasksMixin",
    "AssistantDispatchResult",
    "AssistantTaskEvent",
    "background_receipt_task_id",
    "register_routes",
]