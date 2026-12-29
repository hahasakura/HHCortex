"""Preview tunnel concurrency queue.

Freed slots are handed to workspaces in round-robin order. Idle slots are
shared and admission never blocks the runner socket reader.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from typing import Any

LEGACY_PREVIEW_CONCURRENCY = 4
legacyPreviewConcurrency = 4
previewQueueWait = 30.0
previewQueueLimit = 2048
previewWorkspaceQueueLimit = 512
previewQueueRequestBytes = 16 << 20


class RunnerPreviewBusyError(Exception):
    """Raised when preview forwarding capacity is exhausted."""

    def __init__(self, message: str = "预览转发繁忙，请稍后重试") -> None:
        super().__init__(message)
        self.message = message


class RunnerWorkspaceUnavailableError(Exception):
    """raised when the runner control connection closed."""

    def __init__(self, message: str = "runner workspace unavailable") -> None:
        super().__init__(message)
        self.message = message


errRunnerPreviewBusy = RunnerPreviewBusyError()
ERR_RUNNER_PREVIEW_BUSY = errRunnerPreviewBusy
errRunnerWorkspaceUnavailable = RunnerWorkspaceUnavailableError()
ERR_RUNNER_WORKSPACE_UNAVAILABLE = errRunnerWorkspaceUnavailable


@dataclass
class _PreviewWaiter:
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event
    bytes: int
    granted: bool = False


@dataclass
class RunnerPreviewQueue:
    active: int = 0
    waiting: int = 0
    bytes: int = 0
    order: list[str] = field(default_factory=list)
    queues: dict[str, list[_PreviewWaiter]] = field(default_factory=dict)
    _mu: threading.Lock = field(default_factory=threading.Lock, repr=False)

    async def acquire(
        self,
        ctx: Any,
        closed: Any,
        workspace: str,
        size: int,
        concurrency: int,
    ) -> Any:
        """Acquire a slot; returns a release callback."""
        err = _preview_wait_error(ctx, closed)
        if err is not None:
            raise err
        with self._mu:
            if self.active < concurrency and self.waiting == 0:
                self.active += 1
                return self.release
            waiting = self.queues.get(workspace) or []
            if (
                self.waiting >= previewQueueLimit
                or len(waiting) >= previewWorkspaceQueueLimit
                or size > previewQueueRequestBytes - self.bytes
            ):
                raise errRunnerPreviewBusy
            if not waiting:
                self.order.append(workspace)
            if self.queues is None:
                self.queues = {}
            loop = asyncio.get_running_loop()
            waiter = _PreviewWaiter(loop=loop, event=asyncio.Event(), bytes=size)
            self.queues[workspace] = [*waiting, waiter]
            self.waiting += 1
            self.bytes += size
        try:
            await asyncio.wait_for(waiter.event.wait(), timeout=previewQueueWait)
        except TimeoutError:
            self.cancel(workspace, waiter)
            raise errRunnerPreviewBusy from None
        except asyncio.CancelledError:
            self.cancel(workspace, waiter)
            raise
        err = _preview_wait_error(ctx, closed)
        if err is not None:
            self.release()
            raise err
        return self.release

    def cancel(self, workspace: str, waiter: _PreviewWaiter) -> None:
        with self._mu:
            waiting = self.queues.get(workspace) or []
            try:
                index = waiting.index(waiter)
            except ValueError:
                index = -1
            if index >= 0:
                del waiting[index]
                self.waiting -= 1
                self.bytes -= waiter.bytes
                if not self.queues.get(workspace):
                    self.queues.pop(workspace, None)
                    if workspace in self.order:
                        self.order.remove(workspace)
                else:
                    self.queues[workspace] = waiting
                return
            # Admission won the race with cancellation. Pass its slot to the next waiter.
            self._release_locked()

    def release(self) -> None:
        with self._mu:
            self._release_locked()

    def _release_locked(self) -> None:
        if self.waiting == 0:
            self.active -= 1
            return
        if not self.order:
            self.active -= 1
            return
        workspace = self.order.pop(0)
        waiting = self.queues.get(workspace) or []
        if not waiting:
            self.active -= 1
            return
        waiter = waiting[0]
        if len(waiting) == 1:
            self.queues.pop(workspace, None)
        else:
            self.queues[workspace] = waiting[1:]
            self.order.append(workspace)
        self.waiting -= 1
        self.bytes -= waiter.bytes
        waiter.granted = True
        try:
            waiter.loop.call_soon_threadsafe(waiter.event.set)
        except RuntimeError:
            pass


def _preview_wait_error(ctx: Any, closed: Any) -> Exception | None:
    if ctx is not None:
        is_set = getattr(ctx, "is_set", None)
        if callable(is_set) and is_set():
            return asyncio.CancelledError()
    if closed is not None:
        is_set = getattr(closed, "is_set", None)
        if callable(is_set) and is_set():
            return errRunnerWorkspaceUnavailable
    return None


def preview_workspace(request: Any) -> str:
    layout = str(getattr(request, "workspace_layout", "") or "")
    workspace_run_id = str(getattr(request, "workspace_run_id", "") or "")
    if layout == "shared" and workspace_run_id != "":
        return workspace_run_id
    return str(getattr(request, "run_id", "") or "")


def preview_request_size(request: Any) -> int:
    browser = getattr(request, "browser", None)
    http = getattr(browser, "http", None) if browser is not None else None
    body = getattr(http, "body", None) if http is not None else None
    if body is None:
        return 0
    if isinstance(body, (bytes, bytearray)):
        return len(body)
    return len(str(body).encode("utf-8"))


__all__ = [
    "ERR_RUNNER_PREVIEW_BUSY",
    "ERR_RUNNER_WORKSPACE_UNAVAILABLE",
    "RunnerPreviewBusyError",
    "RunnerPreviewQueue",
    "RunnerWorkspaceUnavailableError",
    "errRunnerPreviewBusy",
    "errRunnerWorkspaceUnavailable",
    "legacyPreviewConcurrency",
    "previewQueueLimit",
    "previewQueueRequestBytes",
    "previewQueueWait",
    "previewWorkspaceQueueLimit",
    "preview_request_size",
    "preview_workspace",
]