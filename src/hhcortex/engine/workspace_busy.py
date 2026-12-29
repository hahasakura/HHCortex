from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import Awaitable, Callable
from typing import Any

from hhcortex import locale
from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import Run
from hhcortex.repo import errors as repo_errors

WORKSPACE_BUSY = getattr(domain_constants, "WorkspaceErrorBusy", "workspace-busy")
WORKSPACE_TERMINAL_ACTIVE = getattr(
    domain_constants, "WorkspaceErrorTerminalActive", "workspace-terminal-active"
)

ERR_WORKSPACE_TERMINAL_ACTIVE = "工作区终端仍处于打开状态，请先关闭终端再继续"

NODE_PREPARATION_BUSY_WAIT = dt.timedelta(minutes=16)
NODE_PREPARATION_BUSY_RETRY_MIN = 0.3
NODE_PREPARATION_BUSY_RETRY_MAX = 3.0


def runner_workspace_busy(response: Any) -> bool:
    """Report a transient fence conflict on the runner."""
    code = getattr(response, "code", "") or ""
    if code == WORKSPACE_BUSY:
        return True
    status = getattr(response, "status", 0) or 0
    if code != "" or status != 409:
        return False
    message = getattr(response, "error", "") or ""
    if message in (
        "workspace is still in use",
        "workspace preparation is in progress",
        "execution is still stopping",
    ):
        return True
    return message.startswith("workspace is in use;") or message.startswith(
        "workspace preparation is in progress;"
    )


def runner_workspace_response_error(response: Any) -> Exception:
    """Classify a failed runner workspace response."""
    code = getattr(response, "code", "") or ""
    message = getattr(response, "error", "") or ""
    if code == WORKSPACE_TERMINAL_ACTIVE:
        return RuntimeError(f"{ERR_WORKSPACE_TERMINAL_ACTIVE}（{message}）")
    if runner_workspace_busy(response):
        wrapped = repo_errors.WorkspaceInUseError(f"{repo_errors.WorkspaceInUseError.DEFAULT_MESSAGE}（{message}）")
        return wrapped
    return RuntimeError(message)


def _format_go_duration(value: dt.timedelta) -> str:
    total = value.total_seconds()
    if total == int(total):
        seconds = int(total)
        if seconds % 60 == 0 and seconds >= 60:
            return f"{seconds // 60}m0s"
        return f"{seconds}s"
    return f"{total}s"


def _truncate_utf8(value: str, limit: int) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    return raw[:limit].decode("utf-8", errors="ignore")


def _lang(run: Run) -> str:
    code = getattr(getattr(run, "execution_context", None), "language", "") or ""
    return locale.ENGLISH if str(code).strip().lower() == locale.ENGLISH else locale.CHINESE


class WorkspaceBusyMixin:
    """Engine methods for workspace busy checks."""

    async def wait_workspace_not_busy(
        self,
        run: Run,
        attempt: Callable[[Run], Any],
        ctx: Any = None,
    ) -> Any:
        """Repeat attempt while it reports a busy workspace."""
        deadline = time.monotonic() + NODE_PREPARATION_BUSY_WAIT.total_seconds()
        delay = NODE_PREPARATION_BUSY_RETRY_MIN
        while True:
            try:
                result = attempt(run)
                if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
                    result = await result
                state, err = result
            except repo_errors.WorkspaceInUseError as exc:
                state, err = None, exc
            if err is None or not isinstance(err, repo_errors.WorkspaceInUseError):
                return state, err
            if time.monotonic() >= deadline:
                wait_text = _format_go_duration(NODE_PREPARATION_BUSY_WAIT)
                return state, RuntimeError(f"等待工作区空闲超时（{wait_text}）：{err}")
            try:
                if ctx is not None and hasattr(ctx, "wait_for"):
                    await asyncio.wait_for(asyncio.sleep(delay), timeout=None)
                else:
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            delay = min(delay * 2, NODE_PREPARATION_BUSY_RETRY_MAX)
            current = await self.repo.runs.run_state(run.id)
            if current is not None:
                run = current


__all__ = [
    "ERR_WORKSPACE_TERMINAL_ACTIVE",
    "NODE_PREPARATION_BUSY_RETRY_MAX",
    "NODE_PREPARATION_BUSY_RETRY_MIN",
    "NODE_PREPARATION_BUSY_WAIT",
    "WorkspaceBusyMixin",
    "runner_workspace_busy",
    "runner_workspace_response_error",
]