"""Durable workspace restore status and bounded background restore."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime

from hhcortex.domain.models import WorkspaceRestoreStatus
from hhcortex.repo.errors import WorkspaceInUseError
from hhcortex.repo.workspace_checkpoints import WORKSPACE_RESTORE_INTERRUPTED

from ._common import is_zero_time, maybe_await, repo_call
from .workspace_owner import shares_workspace, workspace_run_id

logger = logging.getLogger(__name__)

RESTORE_BACKGROUND_TIMEOUT = 600.0
RESTORE_BUSY_RETRY = 1.0


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def _checkpoint(repo, run_id: str):
    return await repo_call(repo, "workspace_checkpoint", run_id, domain="runs")


async def _run_state(repo, run_id: str):
    return await repo_call(repo, "run_state", run_id, domain="runs")


class WorkspaceRestoreMixin:
    async def workspace_restore_status(self, ident: str) -> WorkspaceRestoreStatus:
        meta = await _checkpoint(self.repo, ident)
        run = await _run_state(self.repo, ident)
        if run is None:
            raise RuntimeError("run not found")
        if shares_workspace(run):
            return await self.workspace_restore_status(workspace_run_id(run))
        state = WorkspaceRestoreStatus(
            status="idle", started_at=getattr(meta, "restore_started", None) if meta is not None else None
        )
        restore_status = getattr(meta, "restore_status", "") if meta is not None else ""
        lease_until = getattr(meta, "lease_until", None) if meta is not None else None
        now = _utcnow()
        if restore_status == "restoring" and lease_until is not None and lease_until > now:
            state.status = "restoring"
        elif restore_status == "failed":
            state.status = "failed"
            state.error = getattr(meta, "restore_error", "") or ""
        elif restore_status == "restoring":
            state.status = "failed"
            state.error = WORKSPACE_RESTORE_INTERRUPTED
        elif is_zero_time(getattr(run, "workspace_cleaned_at", None)) or getattr(meta, "saved_at", None) is None:
            state.status = "ready"
        return state

    async def start_workspace_restore(self, ident: str) -> WorkspaceRestoreStatus:
        run = await _run_state(self.repo, ident)
        if run is None:
            raise RuntimeError("run not found")
        if shares_workspace(run):
            return await self.start_workspace_restore(workspace_run_id(run))
        state = await self.workspace_restore_status(ident)
        if state.status == "restoring" or state.status == "ready":
            return state
        try:
            token = await repo_call(self.repo, "begin_workspace_restore", ident, _utcnow(), domain="runs")
        except WorkspaceInUseError:
            try:
                again = await self.workspace_restore_status(ident)
            except Exception:
                again = None
            if again is not None and (again.status == "restoring" or again.status == "ready"):
                return again
            raise
        if token == "":
            return await self.workspace_restore_status(ident)
        task = asyncio.create_task(self.restore_workspace_in_background(ident, token))
        tasks = getattr(self, "workspace_restore_tasks", None)
        if tasks is None:
            tasks = set()
            try:
                self.workspace_restore_tasks = tasks
            except Exception:
                pass
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return await self.workspace_restore_status(ident)

    async def restore_workspace_in_background(self, ident: str, token: str) -> None:
        from .conversation_workspace import with_conversation_workspace_token

        ctx = with_conversation_workspace_token(None, token, ident)
        deadline = time.monotonic() + RESTORE_BACKGROUND_TIMEOUT
        error: BaseException | None = None
        while True:
            try:
                await maybe_await(self.ensure_conversation_workspace(ctx, ident, token))
                break
            except WorkspaceInUseError as err:
                error = err
                if time.monotonic() >= deadline:
                    error = TimeoutError("workspace restore timed out")
                    break
                await asyncio.sleep(RESTORE_BUSY_RETRY)
            except BaseException as err:
                error = err
                break
        message = "" if error is None else str(error)
        try:
            await repo_call(
                self.repo,
                "finish_workspace_restore",
                ident,
                token,
                _utcnow(),
                message,
                domain="runs",
            )
        except Exception as finish_err:
            logger.warning("finish workspace restore %s: %s", ident, finish_err)


StartWorkspaceRestore = WorkspaceRestoreMixin.start_workspace_restore

__all__ = [
    "RESTORE_BACKGROUND_TIMEOUT",
    "RESTORE_BUSY_RETRY",
    "StartWorkspaceRestore",
    "WorkspaceRestoreMixin",
]