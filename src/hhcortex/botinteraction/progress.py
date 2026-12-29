from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .context import ctx_cancelled


class StreamUnavailable(Exception):
    def __init__(self, message: str = "流式回复不可用") -> None:
        super().__init__(message)


errorsStreamUnavailable = StreamUnavailable
ErrStreamUnavailable = StreamUnavailable


def report_progress(ctx: Any, status: str) -> None:
    """Publish a public status only; never pass model thoughts, tool arguments,
    credentials or uncommitted answer text."""
    if ctx is None:
        return
    publisher = getattr(ctx, "progress_publish", None)
    if callable(publisher):
        publisher(status)


ReportProgress = report_progress


class ProgressContext:
    """A context wrapper carrying a non-blocking progress publisher."""

    def __init__(self, parent: Any, publisher: Callable[[str], None]) -> None:
        self._parent = parent
        self.progress_publish = publisher

    def cancelled(self) -> bool:
        return ctx_cancelled(self._parent)

    def done(self) -> bool:
        return self.cancelled()

    def cancel(self) -> None:
        cancel = getattr(self._parent, "cancel", None)
        if callable(cancel):
            cancel()


@dataclass
class ResponseStream:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started: bool = False
    disabled: bool = False
    finished: bool = False


class StreamMixin:
    streams: dict[str, ResponseStream]

    async def stream(self, ctx: Any, item: Any, content: str, finish: bool) -> None:
        state = self.stream_state(item.id)
        await self.stream_with_state(ctx, item, content, finish, state)

    def stream_state(self, item_id: str) -> ResponseStream:
        state = self.streams.get(item_id)
        if state is None:
            state = ResponseStream()
            self.streams[item_id] = state
        return state

    async def stream_with_state(
        self, ctx: Any, item: Any, content: str, finish: bool, state: ResponseStream
    ) -> None:
        async with state.lock:
            if state.finished:
                return
            if state.disabled or item.request_id == "":
                if finish:
                    raise StreamUnavailable()
                return
            if state.started and content == "已收到，正在处理…":
                return
            try:
                await self.request(
                    ctx,
                    "aibot_respond_msg",
                    item.request_id,
                    {
                        "msgtype": "stream",
                        "stream": {"id": item.id, "content": content, "finish": finish},
                    },
                )
            except Exception as err:
                from .socket import ReplyError

                state.disabled = isinstance(err, ReplyError)
                raise
            state.started = True
            state.finished = finish

    def progress_turn(self, ctx: Any, item: Any) -> tuple[Any, Callable[[], None]]:
        """Keep slow-model and queued work visible in one reply bubble."""
        loop = asyncio.get_running_loop()
        updates: asyncio.Queue[str] = asyncio.Queue(maxsize=1)

        def publish(status: str) -> None:
            try:
                updates.put_nowait(status)
            except asyncio.QueueFull:
                pass

        done = asyncio.Event()
        started = time.monotonic()
        phase = "正在理解你的请求"

        async def worker() -> None:
            nonlocal phase
            # Initial receipt may already have been sent by the callback reader.
            try:
                await self.stream(ctx, item, "已收到，正在处理…", False)
            except Exception:
                pass
            deadline = loop.time() + 8.0
            while not done.is_set() and not ctx_cancelled(ctx):
                getter = asyncio.ensure_future(updates.get())
                try:
                    while not done.is_set() and not ctx_cancelled(ctx):
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            break
                        finished, _ = await asyncio.wait({getter}, timeout=min(remaining, 0.05))
                        if getter in finished:
                            phase = getter.result()
                            getter = asyncio.ensure_future(updates.get())
                finally:
                    if not getter.done():
                        getter.cancel()
                        try:
                            await getter
                        except (asyncio.CancelledError, Exception):
                            pass
                if done.is_set() or ctx_cancelled(ctx):
                    return
                deadline = loop.time() + 8.0
                try:
                    elapsed_seconds = int(time.monotonic() - started)
                    await self.stream(ctx, item, f"{phase}…（已等待 {elapsed_seconds} 秒）", False)
                except Exception:
                    pass

        task = asyncio.ensure_future(worker())

        def stop() -> None:
            done.set()
            if not task.done():
                task.cancel()

        return ProgressContext(ctx, publish), stop