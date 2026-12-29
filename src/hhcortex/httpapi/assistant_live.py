"""Live assistant generation projection and SSE streams."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

from . import gin_helpers as gh
from .assistant_activity import AssistantActivityLog

LIVE_GENERATIONS: dict[str, AssistantLiveGeneration] = {}
ASSISTANT_PERSISTED_POLL_INTERVAL = 0.5


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _ev_get(event: Any, name: str, default: Any = None) -> Any:
    if isinstance(event, dict):
        return event.get(name, default)
    return getattr(event, name, default)


def assistant_draft_message_prefix(raw: str) -> str:
    marker = '"message"'
    at = (raw or "").find(marker)
    if at < 0:
        return ""
    rest = raw[at + len(marker) :].strip()
    if not rest.startswith(":"):
        return ""
    rest = rest[1:].strip()
    if not rest.startswith('"'):
        return ""
    safe = 1
    i = 1
    while i < len(rest):
        ch = rest[i]
        if ch == '"':
            try:
                return str(json.loads(rest[: i + 1]))
            except Exception:
                return ""
        if ch == "\\":
            if i + 1 >= len(rest):
                i = len(rest)
                break
            count = 2
            if rest[i + 1] == "u":
                count = 6
            if i + count > len(rest):
                i = len(rest)
                break
            i += count
            safe = i
            continue
        i += 1
        safe = i
    try:
        return str(json.loads(rest[:safe] + '"'))
    except Exception:
        return ""


class AssistantStreamProjection:
    def __init__(self) -> None:
        self.answer = ""
        self.draft = ""
        self.activity = AssistantActivityLog()

    def add(self, raw: Any) -> None:
        if isinstance(raw, (bytes, bytearray, str)):
            try:
                ev = json.loads(raw)
            except Exception:
                return
        else:
            ev = raw
        if not isinstance(ev, dict):
            return
        self.activity.add(ev)
        kind = ev.get("kind", "")
        if kind == "answerReset":
            self.answer = ""
            self.draft = ""
        elif kind == "answer":
            text = str(ev.get("text", "") or "")
            if not ev.get("full", False) or text.strip() not in self.answer:
                self.answer += text
        elif kind == "draftStart":
            self.draft = ""
        elif kind == "draftDelta":
            if len(self.draft.encode("utf-8")) < 256 << 10:
                self.draft += str(ev.get("detail", "") or "")

    def snapshot(self, sequence: int) -> Any:
        from hhcortex.domain.models import AssistantStreamSnapshot

        return AssistantStreamSnapshot(
            sequence=sequence,
            answer=self.answer,
            draft_message=assistant_draft_message_prefix(self.draft),
            draft_json=self.draft,
            activity=self.activity.snapshot(),
        )


class AssistantLiveGeneration:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self.read: Any = lambda: None
        self.diagnostics: Any = lambda: None
        self.cancel: Any = None

    def publish(self) -> None:
        with self._lock:
            self._event.set()
            self._event = threading.Event()

    def signal(self) -> threading.Event:
        with self._lock:
            return self._event

    async def wait_change(self, event: threading.Event, timeout: float = 10.0) -> str:
        changed = await asyncio.to_thread(event.wait, timeout)
        if changed:
            return "changed"
        return "heartbeat"


def _wire_generation(generation: Any) -> str:
    to_wire = getattr(generation, "to_wire", None)
    if callable(to_wire):
        return gh.go_json_marshal(to_wire())
    if isinstance(generation, dict):
        return gh.go_json_marshal(generation)
    return gh.go_json_marshal(gh._wire_value(generation))


def write_assistant_sse(generation: Any) -> bytes:
    return ("event: generation\ndata: " + _wire_generation(generation) + "\n\n").encode("utf-8")


def assistant_events_after(events: list[Any] | None, cursor: int) -> list[Any]:
    out: list[Any] = []
    for event in events or []:
        if int(_get(event, "sequence", default=0) or 0) > cursor:
            out.append(event)
    return out


def latest_assistant_event_sequence(events: list[Any] | None, cursor: int) -> int:
    for event in events or []:
        cursor = max(cursor, int(_get(event, "sequence", default=0) or 0))
    return cursor


def _copy_generation(g: Any) -> Any:
    if isinstance(g, dict):
        return dict(g)
    import copy

    return copy.copy(g)


def _set_gen(g: Any, name: str, camel: str, value: Any) -> None:
    if isinstance(g, dict):
        g[camel] = value
    else:
        setattr(g, name, value)


def _gen_events(g: Any) -> list[Any]:
    return list(_get(g, "events", default=[]) or [])


async def _stream_response(generator: Any, initial_headers: dict[str, str] | None = None) -> Any:
    from starlette.responses import StreamingResponse

    headers = {
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",
    }
    if initial_headers:
        headers.update(initial_headers)
    return StreamingResponse(generator, media_type="text/event-stream", headers=headers)


async def serve_assistant_generation_stream(
    persisted: Any, reload: Any = None
) -> Any:
    gen_id = str(_get(persisted, "id", default="") or "")
    live = LIVE_GENERATIONS.get(gen_id)

    async def live_gen():
        cursor = 0
        first = True
        while True:
            changed = live.signal()
            g = live.read()
            events = _gen_events(g)
            if first or (events and cursor < int(_get(events[0], "sequence", default=0) or 0) - 1):
                if _get(g, "stream", default=None) is not None:
                    cursor = int(_get(_get(g, "stream", default=None), "sequence", default=0) or 0)
                    _set_gen(g, "events", "Events", None)
                first = False
            else:
                _set_gen(g, "stream", "Stream", None)
                events = assistant_events_after(events, cursor)
                _set_gen(g, "events", "Events", events)
            cursor = latest_assistant_event_sequence(events, cursor)
            yield write_assistant_sse(g)
            if str(_get(g, "status", default="")) != "running":
                return
            outcome = await live.wait_change(changed, 10.0)
            if outcome == "heartbeat":
                yield b": heartbeat\n\n"

    async def persisted_gen():
        g = persisted
        cursor = 0
        stream = _get(g, "stream", default=None)
        if stream is not None:
            cursor = int(_get(stream, "sequence", default=0) or 0)
        cursor = latest_assistant_event_sequence(_gen_events(g), cursor)
        yield write_assistant_sse(g)
        cancel_requested = bool(_get(g, "cancel_requested", "cancelRequested", False))
        runtime_mode = _get(g, "runtime_mode", "runtimeMode", "")
        workspace_run_id = _get(g, "workspace_run_id", "workspaceRunId", "")
        last_emit = time.monotonic()
        while True:
            await asyncio.sleep(ASSISTANT_PERSISTED_POLL_INTERVAL)
            existing = LIVE_GENERATIONS.get(gen_id)
            if existing is not None:
                g = existing.read()
            else:
                current, ok = (None, False)
                if reload is not None:
                    result = reload()
                    current = await gh.await_maybe(result)
                    if isinstance(current, tuple):
                        current, ok = current[0], bool(current[1]) if len(current) > 1 else current[0] is not None
                    else:
                        ok = current is not None
                if not ok or current is None or str(_get(current, "id", default="")) != gen_id:
                    return
                g = current
            events = _gen_events(g)
            stream = _get(g, "stream", default=None)
            if events and cursor < int(_get(events[0], "sequence", default=0) or 0) - 1 and stream is not None:
                cursor = int(_get(stream, "sequence", default=0) or 0)
                _set_gen(g, "events", "Events", None)
            else:
                _set_gen(g, "stream", "Stream", None)
                events = assistant_events_after(events, cursor)
                cursor = latest_assistant_event_sequence(events, cursor)
                _set_gen(g, "events", "Events", events)
                if (
                    not events
                    and str(_get(g, "status", default="")) == "running"
                    and bool(_get(g, "cancel_requested", "cancelRequested", False)) == cancel_requested
                    and _get(g, "runtime_mode", "runtimeMode", "") == runtime_mode
                    and _get(g, "workspace_run_id", "workspaceRunId", "") == workspace_run_id
                ):
                    if time.monotonic() - last_emit >= 10.0:
                        last_emit = time.monotonic()
                        yield b": heartbeat\n\n"
                    continue
            cancel_requested = bool(_get(g, "cancel_requested", "cancelRequested", False))
            runtime_mode = _get(g, "runtime_mode", "runtimeMode", "")
            workspace_run_id = _get(g, "workspace_run_id", "workspaceRunId", "")
            last_emit = time.monotonic()
            yield write_assistant_sse(g)
            if str(_get(g, "status", default="")) != "running":
                return

    if live is None:
        if str(_get(persisted, "status", default="")) != "running" or reload is None:
            async def single():
                yield write_assistant_sse(persisted)

            return await _stream_response(single())
        return await _stream_response(persisted_gen())
    return await _stream_response(live_gen())


class AssistantLiveMixin:
    """Live generation projections attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "ASSISTANT_PERSISTED_POLL_INTERVAL",
    "LIVE_GENERATIONS",
    "AssistantLiveGeneration",
    "AssistantLiveMixin",
    "AssistantStreamProjection",
    "assistant_draft_message_prefix",
    "assistant_events_after",
    "latest_assistant_event_sequence",
    "register_routes",
    "serve_assistant_generation_stream",
    "write_assistant_sse",
]