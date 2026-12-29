"""Background conversation workspace saves."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime

from hhcortex.domain.constants import RunnerWorkspaceOperationCheckpointStatus
from hhcortex.domain.models import RunnerWorkspaceRequest
from hhcortex.repo.errors import WorkspaceInUseError

from ._common import is_zero_time, maybe_await, repo_call
from .workspace_busy import runner_workspace_busy

logger = logging.getLogger(__name__)

SAVE_TIMEOUT = 300.0
SAVE_LEASE_POLL = 0.1
SAVE_BUSY_RETRY = 0.1
BACKGROUND_SAVE_WAIT = 2.0
BACKGROUND_SAVE_POLL = 0.025


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _ctx_cancelled(ctx) -> bool:
    if ctx is None:
        return False
    for name in ("is_cancelled", "cancelled"):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                return bool(attr())
            except Exception:
                return False
        if attr is True:
            return True
    err_fn = getattr(ctx, "err", None)
    if callable(err_fn):
        try:
            return err_fn() is not None
        except Exception:
            return False
    return False


def _ctx_done(ctx) -> bool:
    if ctx is None:
        return False
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            return False
    return _ctx_cancelled(ctx)


class ConversationWorkspaceSaveMixin:
    def _conversation_saves(self) -> dict:
        saves = getattr(self, "conversation_saves", None)
        if saves is None:
            saves = {}
            try:
                self.conversation_saves = saves
            except Exception:
                pass
        return saves

    async def save_conversation_workspace_after_use(self, ctx, ident: str, token: str) -> None:
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is None or not is_zero_time(getattr(run, "workspace_cleaned_at", None)):
            return
        if not await maybe_await(self.conversation_workspace_idle(run)):
            return
        from .conversation_workspace import with_conversation_workspace_token

        ctx = with_conversation_workspace_token(ctx, token, ident)
        try:
            await maybe_await(self.save_conversation_workspace(ctx, run, token, None))
        except FileNotFoundError:
            return
        except OSError as err:
            if getattr(err, "errno", None) == 2:
                return
            raise
        return

    async def end_conversation_workspace_use_async(self, ctx, ident: str, token: str):
        used_at = _utcnow()
        save_token = await repo_call(
            self.repo, "handoff_workspace_use_to_save", ident, token, used_at, domain="runs"
        )

        saves = self._conversation_saves()
        stop_event = asyncio.Event()
        task = asyncio.create_task(
            self._run_background_save(ident, used_at, save_token, stop_event)
        )
        saves[save_token] = (stop_event, task)
        task.add_done_callback(lambda _t, key=save_token: saves.pop(key, None))
        return task

    async def _run_background_save(self, ident: str, used_at: datetime, save_token: str, stop_event) -> BaseException | None:
        from .conversation_workspace import with_conversation_workspace_token

        ctx = with_conversation_workspace_token(None, save_token, ident)
        deadline = time.monotonic() + SAVE_TIMEOUT
        watch_stop = asyncio.Event()

        async def watch() -> None:
            while not watch_stop.is_set() and not _ctx_cancelled(ctx):
                meta = await repo_call(self.repo, "workspace_checkpoint", ident, domain="runs")
                if meta is None or getattr(meta, "lease_token", "") != save_token:
                    stop_event.set()
                    return
                try:
                    await asyncio.wait_for(watch_stop.wait(), timeout=SAVE_LEASE_POLL)
                except TimeoutError:
                    continue

        watcher = asyncio.create_task(watch())
        error: BaseException | None = None
        try:
            while True:
                try:
                    error = await self.save_conversation_workspace_after_use(ctx, ident, save_token)
                except BaseException as err:
                    error = err
                meta = await repo_call(self.repo, "workspace_checkpoint", ident, domain="runs")
                if meta is None or getattr(meta, "lease_token", "") != save_token:
                    error = None
                    break
                if isinstance(error, WorkspaceInUseError) and not stop_event.is_set() and not _ctx_done(ctx):
                    if time.monotonic() >= deadline:
                        break
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=SAVE_BUSY_RETRY)
                    except TimeoutError:
                        continue
                    if stop_event.is_set():
                        break
                    continue
                message = "" if error is None else str(error)
                try:
                    await repo_call(
                        self.repo,
                        "finish_workspace_use",
                        ident,
                        save_token,
                        used_at,
                        None,
                        message,
                        domain="runs",
                    )
                except WorkspaceInUseError:
                    error = None
                except BaseException as finish_err:
                    if error is None:
                        error = finish_err
                    else:
                        error = RuntimeError(f"{error}\n{finish_err}")
                break
        finally:
            watch_stop.set()
            try:
                await watcher
            except Exception:
                pass
        return error

    async def end_conversation_workspace_use_async_handle(self, ctx, ident: str, token: str):
        return await self.end_conversation_workspace_use_async(ctx, ident, token)

    async def wait_for_background_workspace_save(self, ident: str) -> None:
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is None:
            return
        runner = await maybe_await(self.default_execution_runner(run))
        foreign = await maybe_await(self.foreign_workspace_bind(run))
        if not runner and not foreign:
            return
        deadline = time.monotonic() + BACKGROUND_SAVE_WAIT
        while True:

            request = RunnerWorkspaceRequest(
                run_id=ident,
                workspace_layout=run.execution_context.runner_workspace_layout,
                operation=RunnerWorkspaceOperationCheckpointStatus,
            )
            error = None
            response = None
            try:
                response = await maybe_await(self.request_workspace_checkpoint(None, run, request))
                if isinstance(response, tuple) and len(response) == 2:
                    response, error = response
            except Exception as err:
                error = err
            if error is not None or response is None or not runner_workspace_busy(response):
                return
            if time.monotonic() >= deadline:
                raise WorkspaceInUseError()
            await asyncio.sleep(BACKGROUND_SAVE_POLL)


SaveConversationWorkspaceAfterUse = ConversationWorkspaceSaveMixin.save_conversation_workspace_after_use
EndConversationWorkspaceUseAsync = ConversationWorkspaceSaveMixin.end_conversation_workspace_use_async
WaitForBackgroundWorkspaceSave = ConversationWorkspaceSaveMixin.wait_for_background_workspace_save

__all__ = [
    "BACKGROUND_SAVE_POLL",
    "BACKGROUND_SAVE_WAIT",
    "SAVE_BUSY_RETRY",
    "SAVE_LEASE_POLL",
    "SAVE_TIMEOUT",
    "ConversationWorkspaceSaveMixin",
    "EndConversationWorkspaceUseAsync",
    "SaveConversationWorkspaceAfterUse",
    "WaitForBackgroundWorkspaceSave",
]