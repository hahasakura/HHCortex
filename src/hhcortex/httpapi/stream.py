"""SSE run streaming and clarify job endpoints.

``streamRun`` wires the clarify composer endpoints onto the shared
:class:`ClarifyHub`. Clarify job logic itself lives in ``clarify_jobs.py`` /
``clarify_mcp.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from typing import Any

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from . import gin_helpers as gh
from .clarify_jobs import ClarifyHub, StreamClarifyJobsMixin
from .clarify_mcp import StreamClarifyMCPMixin
from .runs_helpers import path_param, sorted_map, wire_obj
from .server import HandlerBase

_SSE_HEADERS = {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}
_SSE_PING_SECONDS = 15.0
_SSE_DELTA_LIMIT = 80


def _parse_int64(raw: str) -> int:
    text = (raw or "").strip()
    if text == "":
        return 0
    try:
        return int(text, 10)
    except ValueError:
        return 0


class StreamHandlers(HandlerBase, StreamClarifyMCPMixin, StreamClarifyJobsMixin):
    """streamHandlers: SSE run stream plus clarify composer endpoints."""

    def __init__(self, server: Any, /, **dependencies: Any) -> None:
        super().__init__(server, **dependencies)
        repo = dependencies.get("repo")
        if repo is None:
            repo = getattr(server, "store", None) or getattr(server, "repo", None)
        sync = dependencies.get("sync")
        if sync is None:
            sync = getattr(server, "sync", None)
        self.repo = repo
        self.sync = sync
        self.clarify_cancels: dict[str, Any] = {}
        self.clarify_repo_lock: dict[str, threading.Lock] = {}
        self.clarify_mu = threading.Lock()
        self.clarify_repo_mu = threading.Lock()
        self.clarify_run: Any = None
        self.predecessor: Any = None
        handlers = getattr(server, "handlers", None)
        hub = dependencies.get("jobs")
        if hub is None and isinstance(handlers, dict):
            candidate = handlers.get("clarify_hub")
            if isinstance(candidate, ClarifyHub):
                hub = candidate
        if hub is None and hasattr(server, "clarify_hub"):
            candidate = getattr(server, "clarify_hub", None)
            if isinstance(candidate, ClarifyHub):
                hub = candidate
        if not isinstance(hub, ClarifyHub):
            hub = ClarifyHub(self, repo=repo, sync=sync)
        self.jobs = hub
        if isinstance(handlers, dict):
            with contextlib.suppress(Exception):
                handlers.setdefault("clarify_hub", hub)

    async def stream_run(self, request: Request) -> Response:
        from .runs import public_live_run, slim_log_record, slim_telemetry_event

        run_id = path_param(request, "id")
        engine = self.engine
        if engine is None:
            return gh.json_response({"error": "run not found"}, 404)
        subscribe = getattr(engine, "subscribe", None) or getattr(engine, "Subscribe", None)
        if not callable(subscribe):
            return gh.json_response({"error": "run not found"}, 404)
        try:
            result = subscribe(run_id)
            updates, cancel = await gh.await_maybe(result)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 404)
        after = _parse_int64(gh.query(request, "after", ""))
        logs_after = _parse_int64(gh.query(request, "logsAfter", ""))

        async def event_stream() -> Any:
            nonlocal after, logs_after
            try:
                while True:
                    try:
                        run = await asyncio.wait_for(updates.get(), timeout=_SSE_PING_SECONDS)
                    except TimeoutError:
                        yield b": heartbeat\n\n"
                        continue
                    if run is None:
                        break
                    telemetry = list(getattr(run, "telemetry", None) or [])
                    delta = [
                        slim_telemetry_event(event)
                        for event in telemetry
                        if int(getattr(event, "sequence", 0) or 0) > after
                    ]
                    after = int(getattr(run, "telemetry_sequence", 0) or 0)
                    logs = list(getattr(run, "logs", None) or [])
                    log_delta = [
                        slim_log_record(record)
                        for record in logs
                        if int(getattr(record, "sequence", 0) or 0) > logs_after
                    ]
                    logs_after = int(getattr(run, "log_sequence", 0) or 0)
                    if len(delta) > _SSE_DELTA_LIMIT:
                        delta = delta[len(delta) - _SSE_DELTA_LIMIT :]
                    if len(log_delta) > _SSE_DELTA_LIMIT:
                        log_delta = log_delta[len(log_delta) - _SSE_DELTA_LIMIT :]
                    public_run = public_live_run(run)
                    payload = sorted_map(
                        {
                            "run": wire_obj(public_run),
                            "telemetryDelta": [wire_obj(item) for item in delta],
                            "logDelta": [wire_obj(item) for item in log_delta],
                        }
                    )
                    revision = int(getattr(run, "revision", 0) or 0)
                    frame = (
                        f"id: {revision}\nevent: run\ndata: {gh.go_json_marshal(payload)}\n\n"
                    ).encode()
                    yield frame
            finally:
                if callable(cancel):
                    with contextlib.suppress(Exception):
                        cancel()

        return StreamingResponse(
            event_stream(),
            status_code=200,
            headers=dict(_SSE_HEADERS),
        )


def stream_handler(server: Any) -> StreamHandlers:
    handlers = getattr(server, "handlers", None)
    handler = handlers.get("stream") if isinstance(handlers, dict) else None
    if handler is None:
        handler = getattr(server, "stream", None)
    if not isinstance(handler, StreamHandlers):
        handler = StreamHandlers(server)
    if isinstance(handlers, dict):
        handlers["stream"] = handler
    with contextlib.suppress(Exception):
        server.stream = handler
    return handler


def register_routes(server: Any) -> None:
    handler = stream_handler(server)
    server.post("/api/chat-clarify", handler.chat_clarify)
    server.get("/api/chat-clarify", handler.attach_chat_clarify)
    server.post("/api/chat-clarify/cancel", handler.chat_clarify_cancel)
    server.get("/api/runs/:id/stream", handler.stream_run)


__all__ = ["StreamHandlers", "register_routes", "stream_handler"]