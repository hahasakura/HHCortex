"""Per-request cancellation for tools/call."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any


class JSONNumber:
    """JSON number wrapper that keeps the literal text of decoded numbers."""

    def __init__(self, value: str) -> None:
        self.value = str(value)

    def __str__(self) -> str:
        return self.value

    def __repr__(self) -> str:
        return f"JSONNumber({self.value!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, JSONNumber):
            return self.value == other.value
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.value)


@dataclass
class AgentToolCallCancel:
    cancel: Any = None
    event: threading.Event = field(default_factory=threading.Event)

    def trigger(self) -> None:
        self.event.set()
        if callable(self.cancel):
            try:
                self.cancel()
            except Exception:
                pass


def agent_tool_rpc_id_key(request_id: Any) -> str:
    """Name a JSON-RPC request id; numbers and strings stay distinct."""
    if request_id is None:
        return ""
    if isinstance(request_id, str):
        return "s:" + request_id
    if isinstance(request_id, JSONNumber):
        return "n:" + request_id.value
    if isinstance(request_id, bool):
        return ""
    if isinstance(request_id, (int, float)):
        text = repr(request_id) if isinstance(request_id, float) else str(request_id)
        text = text.removesuffix(".0")
        return "n:" + text
    value = getattr(request_id, "value", None)
    if isinstance(value, (str, int, float)):
        return agent_tool_rpc_id_key(JSONNumber(str(value)))
    return ""


def _load_json_number(raw: Any) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    elif isinstance(raw, dict):
        return raw
    else:
        return None
    if not text.strip():
        return None
    try:
        return json.loads(text, parse_int=JSONNumber, parse_float=JSONNumber)
    except (TypeError, ValueError):
        return None


def cancelled_request_id(params: Any) -> str:
    """Read requestId from notifications/cancelled params."""
    payload = _load_json_number(params)
    if not isinstance(payload, dict):
        return ""
    return agent_tool_rpc_id_key(payload.get("requestId"))


class AgentToolCallContext:
    """Small cancel-aware context wrapper used by gateway tool calls."""

    def __init__(self, parent: Any, entry: AgentToolCallCancel) -> None:
        self.parent = parent
        self.entry = entry

    @property
    def cancelled(self) -> bool:
        return self.entry.event.is_set()

    def is_cancelled(self) -> bool:
        return self.entry.event.is_set()

    def value(self, key: Any, default: Any = None) -> Any:
        if isinstance(self.parent, dict):
            return self.parent.get(key, default)
        getter = getattr(self.parent, "value", None)
        if callable(getter):
            try:
                return getter(key, default)
            except TypeError:
                return getter(key)
        return getattr(self.parent, str(key), default)


def _track_tool_call(session: Any, ctx: Any, request_id: Any) -> tuple[Any, Any]:
    key = agent_tool_rpc_id_key(request_id)
    entry = AgentToolCallCancel()
    if key == "":
        return ctx, entry.trigger
    lock = getattr(session, "_lock", None)
    if lock is not None:
        lock.acquire()
    try:
        calls = getattr(session, "tool_calls", None)
        if calls is None:
            session.tool_calls = {}
            calls = session.tool_calls
        calls[key] = entry
    finally:
        if lock is not None:
            lock.release()

    def done() -> None:
        if lock is not None:
            lock.acquire()
        try:
            if getattr(session, "tool_calls", {}).get(key) is entry:
                del session.tool_calls[key]
        finally:
            if lock is not None:
                lock.release()
        entry.trigger()

    tracked: Any = ctx
    if isinstance(ctx, dict):
        tracked = dict(ctx)
        tracked["_agent_tool_cancel"] = entry
    elif ctx is not None:
        tracked = AgentToolCallContext(ctx, entry)
    else:
        tracked = AgentToolCallContext(None, entry)
    return tracked, done


def _cancel_tool_call(session: Any, key: str) -> None:
    if not key:
        return
    lock = getattr(session, "_lock", None)
    if lock is not None:
        lock.acquire()
    try:
        calls = getattr(session, "tool_calls", None) or {}
        entry = calls.pop(key, None)
    finally:
        if lock is not None:
            lock.release()
    if entry is not None:
        entry.trigger()


agentToolRPCIDKey = agent_tool_rpc_id_key
cancelledRequestID = cancelled_request_id


__all__ = [
    "AgentToolCallCancel",
    "AgentToolCallContext",
    "JSONNumber",
    "agentToolRPCIDKey",
    "agent_tool_rpc_id_key",
    "cancelledRequestID",
    "cancelled_request_id",
]