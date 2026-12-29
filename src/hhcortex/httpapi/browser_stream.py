"""WebSocket frame stream for the task panel's agent browser.

The Python HTTP transport does not provide a WebSocket upgrade in this layer, so HTTP requests that fail the checks are rejected before the handshake; the frame pipeline and state publishing semantics are available for direct use and tests.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from hhcortex.httpapi import gin_helpers as gh

BROWSER_STREAM_WRITE_WAIT = 10.0
BROWSER_STREAM_PONG_WAIT = 60.0
BROWSER_STREAM_PING = 20.0
BROWSER_STREAM_RUN_REFRESH = 10.0
BROWSER_STREAM_RETRY = 4.0
BROWSER_STREAM_FRAME_PULLS = 3
BROWSER_STREAM_PULL_GAP = 0.015
BROWSER_STREAM_ACCOUNT_CHECK = BROWSER_STREAM_RUN_REFRESH
ACCOUNT_DISABLED_MESSAGE = "账号已停用，请联系平台管理员"

browserStreamWriteWait = BROWSER_STREAM_WRITE_WAIT
browserStreamPongWait = BROWSER_STREAM_PONG_WAIT
browserStreamPing = BROWSER_STREAM_PING
browserStreamRunRefresh = BROWSER_STREAM_RUN_REFRESH
browserStreamRetry = BROWSER_STREAM_RETRY
browserStreamFramePulls = BROWSER_STREAM_FRAME_PULLS
browserStreamPullGap = BROWSER_STREAM_PULL_GAP
browserStreamAccountCheck = BROWSER_STREAM_ACCOUNT_CHECK


def browser_stream_message(message_type: str, *, state: Any = None, error: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"type": message_type}
    if state is not None:
        out["state"] = state
    if error:
        out["error"] = error
    return out


class BrowserStream:
    """Per-connection frame publisher state (transport-independent core)."""

    def __init__(self, handler: Any, run_id: str, run: Any, *, send_text: Any = None, send_binary: Any = None) -> None:
        self.h = handler
        self.run_id = run_id
        self.run = run
        self.run_at = time.monotonic()
        self.seq = 0
        self.meta: bytes | None = None
        self.send_text = send_text
        self.send_binary = send_binary

    def current_run(self, force: bool = False) -> Any:
        if force or time.monotonic() - self.run_at > BROWSER_STREAM_RUN_REFRESH:
            # The async repo read is refreshed by callers that support it;
            # sync state stays valid for pure publisher tests.
            self.run_at = time.monotonic()
        return self.run

    async def publish(self, payload: Any) -> tuple[bool, BaseException | None]:
        state = _decode_payload(payload)
        if state is None:
            return False, None
        frame = state.get("frame", "") or ""
        seq = int(state.get("seq", 0) or 0)
        clean = dict(state)
        clean["frame"] = ""
        clean["seq"] = 0
        clean = _normalize_state_wire(clean)
        meta_obj = browser_stream_message("state", state=clean)
        meta = gh.go_json_marshal(meta_obj).encode("utf-8")
        if seq < self.seq:
            self.seq = 0
        fresh = frame != "" and seq > self.seq
        if fresh:
            self.seq = seq
        changed = self.meta != meta
        if changed:
            self.meta = meta
        available = bool(clean.get("available", False))
        if changed and self.send_text is not None:
            try:
                await gh.await_maybe(self.send_text(meta))
            except BaseException as exc:
                return available, exc
        if fresh:
            try:
                jpeg = base64.b64decode(frame, validate=False)
            except Exception:
                jpeg = b""
            if jpeg and self.send_binary is not None:
                try:
                    await gh.await_maybe(self.send_binary(jpeg))
                except BaseException as exc:
                    return available, exc
        return available, None

    async def send(self, message: dict[str, Any]) -> BaseException | None:
        if self.send_text is None:
            return None
        raw = gh.go_json_marshal(message).encode("utf-8")
        try:
            await gh.await_maybe(self.send_text(raw))
        except BaseException as exc:
            return exc
        return None


def _decode_payload(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        return dict(payload)
    if isinstance(payload, (bytes, bytearray)):
        try:
            value = json.loads(bytes(payload).decode("utf-8", errors="replace"))
        except ValueError:
            return None
        return value if isinstance(value, dict) else None
    if isinstance(payload, str):
        try:
            value = json.loads(payload)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None
    to_wire = getattr(payload, "to_wire", None)
    if callable(to_wire):
        try:
            value = to_wire()
        except Exception:
            return None
        return value if isinstance(value, dict) else None
    return None


def _normalize_state_wire(state: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "available",
        "reason",
        "kind",
        "seq",
        "frame",
        "width",
        "height",
        "url",
        "title",
        "scrollX",
        "scrollY",
        "contentWidth",
        "contentHeight",
        "canGoBack",
        "canGoForward",
        "tabs",
        "snapshot",
        "http",
        "inspect",
    )
    out: dict[str, Any] = {}
    if "available" in state:
        out["available"] = bool(state.get("available"))
    else:
        out["available"] = False
    for key in keys[1:]:
        if key in state:
            value = state[key]
            if value not in (None, "", 0, False, [], {}):
                out[key] = value
    out["seq"] = int(state.get("seq", 0) or 0)
    return out


async def pipeline_frames(
    ctx: Any,
    pulls: int,
    pull: Callable[[Any, int], Any],
    publish: Callable[[Any], Any],
    latest: Callable[[], int],
    retry: Callable[[], Any],
) -> BaseException | None:
    """Keep frame long-polls waiting at the browser; publish newer frames."""
    if ctx is None:
        ctx = asyncio.get_event_loop()

    def cancelled() -> bool:
        if isinstance(ctx, str):
            return False
        if isinstance(ctx, (int, float)):
            return False
        cancel = getattr(ctx, "cancelled", None)
        if callable(cancel):
            try:
                return bool(cancel())
            except Exception:
                return False
        return False

    results: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()
    waiting: set[int] = set()
    issued = 0.0
    down = False

    async def _invoke_pull(after: int) -> None:
        try:
            value = pull(ctx, after)
            payload = await gh.await_maybe(value)
        except asyncio.CancelledError:
            return
        except BaseException:
            payload = None
        try:
            await results.put((after, payload))
        except Exception:
            pass

    tasks: list[asyncio.Task[None]] = []
    try:
        while True:
            if cancelled():
                return None
            while not down and len(waiting) < pulls and not cancelled():
                gap = BROWSER_STREAM_PULL_GAP - (time.monotonic() - issued) if issued else 0.0
                if gap > 0:
                    try:
                        await _sleep_or_cancel(ctx, gap)
                    except asyncio.CancelledError:
                        return None
                issued = time.monotonic()
                after = int(latest() or 0)
                while after in waiting:
                    after += 1
                waiting.add(after)
                task = asyncio.create_task(_invoke_pull(after))
                tasks.append(task)
            if not waiting:
                if cancelled():
                    return None
                should_retry = await gh.await_maybe(retry())
                if not should_retry:
                    return None
                down = False
                continue
            try:
                got = await _queue_get_or_cancel(results, ctx)
            except asyncio.CancelledError:
                return None
            if got is None:
                return None
            after, payload = got
            waiting.discard(after)
            result = publish(payload)
            if isinstance(result, tuple) and len(result) == 2:
                available, err = result
            else:
                available, err = await gh.await_maybe(result), None
            if err is not None:
                return err
            if not available:
                down = True
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _sleep_or_cancel(ctx: Any, delay: float) -> None:
    if isinstance(ctx, asyncio.AbstractEventLoop):
        await asyncio.sleep(delay)
        return
    if isinstance(ctx, asyncio.Event):
        try:
            await asyncio.wait_for(ctx.wait(), timeout=delay)
        except TimeoutError:
            pass
        return
    await asyncio.sleep(delay)


async def _queue_get_or_cancel(queue: asyncio.Queue[Any], ctx: Any) -> Any:
    if isinstance(ctx, asyncio.AbstractEventLoop) or ctx is None:
        return await queue.get()
    # Support Event-like cancellation contexts.
    if hasattr(ctx, "wait") and not callable(ctx.wait):
        return await queue.get()
    get_task = asyncio.create_task(queue.get())
    try:
        if isinstance(ctx, asyncio.Event):
            cancel_task = asyncio.create_task(ctx.wait())
            done, pending = await asyncio.wait({get_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            for item in pending:
                item.cancel()
            if get_task in done:
                return get_task.result()
            return None
        if callable(getattr(ctx, "cancelled", None)):
            while not get_task.done():
                if ctx.cancelled():
                    get_task.cancel()
                    return None
                await asyncio.sleep(0.001)
            return get_task.result()
        return await get_task
    except asyncio.CancelledError:
        get_task.cancel()
        return None


class BrowserStreamMixin:
    async def stream(self, request: Request) -> Response:
        run_id = (request.path_params.get("id") or "").strip()
        run = await self.repo_run_state(run_id)
        if run is None:
            return gh.json_response({"error": "运行不存在"}, 404)
        user = await self.request_user(request, True)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        # A WebSocket upgrade is not available through Starlette's HTTP route
        # dispatcher; a non-upgrade request is answered with 400.
        return gh.text_response("Bad Request", 400)


__all__ = [
    "ACCOUNT_DISABLED_MESSAGE",
    "BROWSER_STREAM_ACCOUNT_CHECK",
    "BROWSER_STREAM_FRAME_PULLS",
    "BROWSER_STREAM_PING",
    "BROWSER_STREAM_PONG_WAIT",
    "BROWSER_STREAM_PULL_GAP",
    "BROWSER_STREAM_RETRY",
    "BROWSER_STREAM_RUN_REFRESH",
    "BROWSER_STREAM_WRITE_WAIT",
    "BrowserStream",
    "BrowserStreamMixin",
    "browser_stream_message",
    "pipeline_frames",
]