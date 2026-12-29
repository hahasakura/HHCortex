"""Generation recorder accumulating stream events."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from . import gin_helpers as gh
from .assistant_live import LIVE_GENERATIONS, AssistantLiveGeneration, AssistantStreamProjection

ASSISTANT_GENERATION_HEARTBEAT_INTERVAL = 10.0


def live_generation_exists(generation_id: str) -> bool:
    return bool(generation_id) and generation_id in LIVE_GENERATIONS


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _set(obj: Any, name: str, camel: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[camel] = value
    else:
        setattr(obj, name, value)


class AssistantGenerationRecorder:
    def __init__(self, generation: Any, cancel: Any = None) -> None:
        self.mu = threading.Lock()
        self.g = generation
        self.version = 0
        self.sequence = 0
        self.event_bytes = 0
        self.projection = AssistantStreamProjection()
        self.complete_activity: Any = None
        self.live = AssistantLiveGeneration()
        self.live.read = self.snapshot
        self.diagnostics: Any = None
        try:
            from .assistant_diagnostics import newAssistantDiagnosticsCollector

            self.diagnostics = newAssistantDiagnosticsCollector(generation)
            self.live.diagnostics = lambda: self.diagnostics.snapshot(self.snapshot())
        except Exception:
            self.diagnostics = None
        if cancel is not None:
            def _cancel() -> None:
                with self.mu:
                    running = str(_get(self.g, "status", default="")) == "running"
                    if running:
                        _set(self.g, "cancel_requested", "CancelRequested", True)
                        self.version += 1
                if running:
                    try:
                        cancel()
                    except Exception:
                        pass
                    self.live.publish()

            self.live.cancel = _cancel
        gen_id = str(_get(generation, "id", default="") or "")
        if gen_id:
            LIVE_GENERATIONS[gen_id] = self.live

    def close(self) -> None:
        gen_id = str(_get(self.g, "id", default="") or "")
        if gen_id and LIVE_GENERATIONS.get(gen_id) is self.live:
            LIVE_GENERATIONS.pop(gen_id, None)

    def snapshot_locked(self) -> Any:
        g = self.g
        try:
            import copy

            copied = copy.copy(g)
        except Exception:
            copied = g
        events = list(_get(g, "events", default=[]) or [])
        _set(copied, "events", "Events", events)
        _set(copied, "stream", "Stream", self.projection.snapshot(self.sequence))
        return copied

    def snapshot(self) -> Any:
        with self.mu:
            return self.snapshot_locked()

    def snapshot_with_version(self) -> tuple[Any, int]:
        with self.mu:
            return self.snapshot_locked(), self.version

    def sink(self, kind: str, value: Any) -> None:
        try:
            raw = json.dumps(gh._wire_value(value), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except Exception:
            try:
                raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
            except Exception:
                raw = b"null"
        try:
            with self.mu:
                if kind == "runtime_mode":
                    update = json.loads(raw)
                    if isinstance(update, dict) and update.get("mode") in ("platform", "workspace"):
                        _set(self.g, "runtime_mode", "RuntimeMode", update["mode"])
                        _set(self.g, "workspace_run_id", "WorkspaceRunID", str(update.get("workspaceRunId", "") or ""))
                        self.version += 1
                elif kind == "thought":
                    if self.complete_activity is not None:
                        event = value if isinstance(value, dict) else json.loads(raw)
                        self.complete_activity.add(event)
                    if len(raw) > 256 << 10:
                        return
                    self.sequence += 1
                    self.version += 1
                    self.projection.add(raw)
                    self.event_bytes += len(raw)
                    events = list(_get(self.g, "events", default=[]) or [])
                    from hhcortex.domain.models import AssistantGenerationEvent

                    events.append(AssistantGenerationEvent(sequence=self.sequence, data=raw))
                    while len(events) > 500 or self.event_bytes > 2 << 20:
                        removed = events.pop(0)
                        self.event_bytes -= len(_get(removed, "data", default=b"") or b"")
                    _set(self.g, "events", "Events", events)
                elif kind == "result":
                    reply = raw
                    _set(self.g, "reply", "Reply", reply)
                    self.version += 1
                elif kind == "workspace_warning":
                    _set(self.g, "workspace_warning", "WorkspaceWarning", str(value))
                    self.version += 1
                elif kind == "error":
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        _set(self.g, "error", "Error", str(data.get("error", "") or ""))
                        _set(self.g, "failure", "Failure", data.get("failure"))
                        self.version += 1
        finally:
            self.live.publish()

    def activity(self) -> list[Any]:
        with self.mu:
            return self.projection.activity.snapshot()


def new_assistant_generation_recorder(generation: Any, cancel: Any = None) -> AssistantGenerationRecorder:
    return AssistantGenerationRecorder(generation, cancel)


async def _repo(handler: Any, names: tuple[str, ...], generation: Any, *extra: Any) -> Any:
    from .assistant_preferences import repo_call

    return await repo_call(handler, names, generation, *extra)


class AssistantGenerationRecorderMixin:
    async def checkpoint_running_generation(self, generation: Any, diagnostics: Any = None) -> Any:
        if diagnostics is not None:
            try:
                report, write = diagnostics.checkpoint_snapshot(generation)
                if write:
                    return await _repo(
                        self, ("checkpoint_assistant_generation", "CheckpointAssistantGeneration"), generation, report
                    )
            except Exception:
                pass
        return await _repo(self, ("heartbeat_assistant_generation", "HeartbeatAssistantGeneration"), generation)

    async def tick_running_generation(
        self,
        generation: Any,
        version: int,
        state: dict[str, Any],
        diagnostics: Any = None,
    ) -> None:
        now = time.monotonic()
        last_version = state.get("last_version")
        last_checkpoint = state.get("last_checkpoint")
        if last_checkpoint is None or version != last_version or now - last_checkpoint >= ASSISTANT_GENERATION_HEARTBEAT_INTERVAL:
            await self.checkpoint_running_generation(generation, diagnostics)
            state["last_version"] = version
            state["last_checkpoint"] = now
            return
        if diagnostics is not None:
            try:
                report, write = diagnostics.checkpoint_snapshot(generation)
                if write:
                    await _repo(
                        self, ("checkpoint_assistant_generation", "CheckpointAssistantGeneration"), generation, report
                    )
                    state["last_version"] = version
                    state["last_checkpoint"] = now
            except Exception:
                pass


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "ASSISTANT_GENERATION_HEARTBEAT_INTERVAL",
    "AssistantGenerationRecorder",
    "AssistantGenerationRecorderMixin",
    "live_generation_exists",
    "new_assistant_generation_recorder",
    "register_routes",
]