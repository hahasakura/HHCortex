"""Run lease ownership, recovery, drain and scheduler resumption."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from hhcortex.domain.models import TelemetryEvent
from hhcortex.repo.errors import RunLeaseHeldError, RunLeaseLostError

from ._common import ensure_utc, is_zero_time, maybe_await, utcnow
from .align import align_run_waiting_approval, auto_succeed_align_approvals
from .conversation_sop import borrows_conversation_workspace
from .lifecycle import (
    reset_in_flight_nodes_for_resume,
    scheduled_integrate_pending,
    settle_status_for_completed_graph,
)
from .workflow_graph import workflow_for_run
from .workspace_owner import has_code_workspace, shares_workspace

_log = logging.getLogger(__name__)


def _new_cancel_context() -> tuple[Any, Any]:
    """Build a cancel context and its cancel callback."""
    try:
        from hhcortex.runner.client import CancelContext

        ctx = CancelContext()
        return ctx, ctx.cancel
    except Exception:
        pass
    try:
        from hhcortex.cli.agentflow import CancelContext

        ctx = CancelContext()
        return ctx, ctx.cancel
    except Exception:
        pass
    event = asyncio.Event()
    return event, event.set


def _sandboxes_root(sandboxes: Any) -> str:
    if sandboxes is None:
        return ""
    for name in ("get_root", "Root", "root"):
        value = getattr(sandboxes, name, None)
        if callable(value):
            return str(value() or "")
        if isinstance(value, str):
            return value
    return ""


def _lease_after(lease_until: Any) -> bool:
    if lease_until is None:
        return False
    try:
        return ensure_utc(lease_until) > utcnow()
    except Exception:
        return False


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            if is_set():
                return True
        except Exception:
            pass
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            pass
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            if done():
                return True
        except Exception:
            pass
    return False


class RunRecoveryMixin:
    """Engine methods for run recovery."""

    def owns_run(self, r: Any) -> bool:
        with self.mu:
            instance_id, enabled = self.instance_id, self.execute_runs
        if not (enabled and getattr(r, "owner_instance_id", "") == instance_id):
            return False
        if int(getattr(r, "generation", 0) or 0) <= 0:
            return False
        return _lease_after(getattr(r, "lease_until", None))

    OwnsRun = owns_run

    async def foreign_workspace_bind(self, r: Any) -> bool:
        host, root = await maybe_await(self.workspace_bind(r))
        bound_root = (root or "").strip()
        if bound_root == "":
            return False
        return bound_root != _sandboxes_root(self.sandboxes) or host != self.workspace_host

    ForeignWorkspaceBind = foreign_workspace_bind

    async def workspace_blocked(self, r: Any) -> bool:
        if not await maybe_await(self.foreign_workspace_bind(r)):
            return False
        host, _root = await maybe_await(self.workspace_bind(r))
        if host == self.workspace_host:
            return True
        alive = await maybe_await(self.repo.engine_instances.workspace_host_alive(host))
        if alive:
            return True
        runner_id = await maybe_await(self.default_execution_runner(r))
        return (runner_id or "") != "" and (
            is_zero_time(getattr(r, "workspace_cleaned_at", None))
            or not await maybe_await(self.has_saved_workspace_checkpoint(r.id))
        )

    WorkspaceBlocked = workspace_blocked

    async def workspace_lost(self, r: Any) -> bool:
        if not await maybe_await(self.foreign_workspace_bind(r)):
            return False
        if await maybe_await(self.workspace_blocked(r)):
            return False
        if not has_code_workspace(r):
            return False
        return is_zero_time(getattr(r, "workspace_cleaned_at", None)) or not await maybe_await(
            self.has_saved_workspace_checkpoint(r.id)
        )

    WorkspaceLost = workspace_lost

    async def has_saved_workspace_checkpoint(self, run_id: str) -> bool:
        meta = await maybe_await(self.repo.runs.workspace_checkpoint(run_id))
        return meta is not None and getattr(meta, "saved_at", None) is not None and getattr(meta, "error", "") == ""

    HasSavedWorkspaceCheckpoint = has_saved_workspace_checkpoint

    async def workspace_lost_message(self, r: Any) -> str:
        host, root = await maybe_await(self.workspace_bind(r))
        if borrows_conversation_workspace(r):
            return f"对话工作区所在机器 {host}:{root} 已下线，请恢复原工作区后重试"
        if shares_workspace(r):
            return f"父流程工作区所在机器 {host}:{root} 已下线，之前节点的代码改动随之丢失，请从头重跑父流程"
        return f"工作区所在机器 {host}:{root} 已下线，之前节点的代码改动随之丢失，请从头重跑"

    WorkspaceLostMessage = workspace_lost_message

    async def acquire_lease(self, r: Any) -> Any:
        with self.mu:
            instance_id = self.instance_id
            ttl = self.lease_ttl
            enabled = self.execute_runs
            draining = self.draining
        if not enabled or draining:
            from .engine import ExecutionDisabledError

            raise ExecutionDisabledError()
        await maybe_await(
            self.repo.runs.try_acquire_run_lease(r.id, instance_id, r.generation, ttl)
        )
        current = await maybe_await(self.repo.runs.run_state(r.id))
        if current is None:
            raise RuntimeError("run not found")
        return current

    AcquireLease = acquire_lease

    async def renew_run_lease(self, run_id: str, generation: int) -> None:
        with self.mu:
            instance_id = self.instance_id
            ttl = self.lease_ttl
        last: BaseException | None = None
        for attempt in range(3):
            if attempt > 0:
                await asyncio.sleep(1)
            try:
                await maybe_await(
                    self.repo.runs.renew_run_lease(run_id, instance_id, generation, ttl)
                )
                return
            except (RunLeaseLostError, RunLeaseHeldError) as err:
                raise err from None
            except Exception as err:
                last = err
        if last is not None:
            raise last
        return

    RenewRunLease = renew_run_lease

    async def resume_interrupted_runs(self) -> list[str]:
        if not self.executes():
            return []
        resumed: list[str] = []
        promote = getattr(self, "promote_queued_runs", None)
        if callable(promote):
            try:
                await maybe_await(promote())
            except Exception:
                _log.debug("promote queued runs failed", exc_info=True)
        else:
            try:
                await maybe_await(self.repo.runs.promote_queued_runs())
            except Exception:
                _log.debug("promote queued runs failed", exc_info=True)
        listed_runs = await maybe_await(self.repo.runs.runs())
        for listed in listed_runs or []:
            if listed is None:
                continue
            from hhcortex.domain.run import run_historical_group, run_is_workspace

            if run_is_workspace(listed) or run_historical_group(listed):
                continue
            if listed.status == "waiting" and not listed.cancel_requested and align_run_waiting_approval(listed):
                r = await maybe_await(self.repo.runs.run_progress(listed.id))
                if (
                    r is None
                    or r.status != "waiting"
                    or r.cancel_requested
                    or not align_run_waiting_approval(r)
                ):
                    continue
                if r.owner_instance_id != "" and _lease_after(r.lease_until):
                    continue
                try:
                    await maybe_await(self.acquire_lease(r))
                except Exception:
                    continue

                def mutate_align(current: Any) -> None:
                    if auto_succeed_align_approvals(current, utcnow()):
                        self.event(
                            current,
                            "",
                            "gate.auto_approved",
                            "基线对齐无需人工确认，已自动通过",
                        )

                await maybe_await(self.update_run(r.id, mutate_align))
                await maybe_await(self.resume(r.id))
                resumed.append(r.id)
                continue
            if listed.status == "waiting" and listed.cancel_requested:
                r = await maybe_await(self.repo.runs.run_progress(listed.id))
                if r is None or r.status != "waiting" or not r.cancel_requested:
                    continue
                if r.owner_instance_id != "" and _lease_after(r.lease_until):
                    continue
                try:
                    acquired = await maybe_await(self.acquire_lease(r))
                except Exception:
                    continue
                await self._cancel_runner_tasks_best_effort(r.id)
                await maybe_await(self.settle_orphan(r.id, "运行已被手动终止"))
                await self._release_lease_best_effort(r.id, acquired.generation)
                continue
            if listed.status == "running":
                fresh = await maybe_await(self.repo.runs.run_progress(listed.id))
                if fresh is None or fresh.status != "running":
                    continue
                status, msg, reason, done = settle_status_for_completed_graph(
                    workflow_for_run(self.repo, fresh), fresh
                )
                if done and not (status == "succeeded" and scheduled_integrate_pending(fresh)):
                    await maybe_await(
                        self.finish_at_reason(fresh.id, fresh.generation, status, msg, reason)
                    )
                    continue
            if listed.status != "running":
                continue
            r = await maybe_await(self.repo.runs.run_progress(listed.id))
            if r is None or r.status != "running":
                continue
            if r.owner_instance_id != "" and _lease_after(r.lease_until):
                continue
            with self.mu:
                live = r.id in self.running
            if live:
                continue
            blocked = await maybe_await(self.workspace_blocked(r))
            if blocked and not r.cancel_requested and not r.pause_requested:
                continue
            previous_owner = r.owner_instance_id
            try:
                acquired = await maybe_await(self.acquire_lease(r))
            except Exception:
                continue
            if r.cancel_requested or acquired.cancel_requested:
                await self._cancel_runner_tasks_best_effort(r.id)
                await maybe_await(self.settle_orphan(r.id, "运行已被手动终止"))
                await self._release_lease_best_effort(r.id, acquired.generation)
                continue
            if r.pause_requested or acquired.pause_requested:
                await self._cancel_runner_tasks_best_effort(r.id)
                await maybe_await(
                    self.pause_at(r.id, acquired.generation, "运行已由用户暂停")
                )
                await self._release_lease_best_effort(r.id, acquired.generation)
                continue
            if blocked:
                await self._release_lease_best_effort(r.id, acquired.generation)
                continue
            if await maybe_await(self.workspace_lost(acquired)) and not borrows_conversation_workspace(acquired):
                message = await maybe_await(self.workspace_lost_message(acquired))
                if not shares_workspace(acquired):
                    try:
                        await maybe_await(self.rebind_workspace_here(acquired, True))
                    except Exception as err:
                        _log.warning("rebind lost workspace %s: %s", r.id, err)
                await maybe_await(self.settle_orphan(r.id, message))
                await self._release_lease_best_effort(r.id, acquired.generation)
                continue

            def mutate_resume(
                current: Any,
                acquired: Any = acquired,
                previous_owner: str = previous_owner,
            ) -> None:
                reset_in_flight_nodes_for_resume(current, "执行实例退出，等待恢复")
                current.status = "running"
                self.event(
                    current,
                    "",
                    "run.resumed",
                    "服务恢复后继续执行（generation=%d, previousOwner=%s）"
                    % (acquired.generation, previous_owner),
                )

            await maybe_await(self.update_run(r.id, mutate_resume))
            await maybe_await(
                self.observe(
                    r.id,
                    "",
                    TelemetryEvent(
                        category="orchestration",
                        name="run.resumed",
                        phase="start",
                        message="过期执行租约已接管",
                        attributes={
                            "generation": acquired.generation,
                            "previousOwner": previous_owner,
                        },
                    ),
                )
            )
            await maybe_await(self.resume(r.id))
            resumed.append(r.id)
        return resumed

    ResumeInterruptedRuns = resume_interrupted_runs

    async def recover_interrupted_runs(self) -> list[str]:
        return await maybe_await(self.resume_interrupted_runs())

    RecoverInterruptedRuns = recover_interrupted_runs

    def active_run_count(self) -> int:
        with self.mu:
            return len(self.running)

    ActiveRunCount = active_run_count

    async def drain(self, ctx: Any = None) -> None:
        with self.mu:
            self.draining = True
            instance_id = self.instance_id
            cancels = [cancel for cancel in self.running.values() if cancel is not None]
        try:
            await maybe_await(self.repo.engine_instances.delete_engine_instance(instance_id))
        except Exception:
            pass
        for cancel in cancels:
            try:
                if hasattr(cancel, "cancel"):
                    cancel.cancel()
                elif callable(cancel):
                    await maybe_await(cancel())
            except Exception:
                pass
        while True:
            if self.active_run_count() == 0:
                await maybe_await(self.detach_all_run_environments())
                return
            if _ctx_cancelled(ctx):
                await maybe_await(self.detach_all_run_environments())
                raise asyncio.CancelledError()
            await asyncio.sleep(0.1)

    Drain = drain

    def claim_running(self, run_id: str, cancel: Any) -> bool:
        with self.mu:
            if run_id in self.running:
                return False
            self.running[run_id] = cancel
            return True

    ClaimRunning = claim_running

    def clear_running(self, run_id: str) -> None:
        with self.mu:
            self.running.pop(run_id, None)

    ClearRunning = clear_running

    def _spawn_execute(self, run_id: str, *, retry_on_conflict: bool = False) -> None:
        """Claim the scheduler slot and start ``execute`` in the background.

        Mirrors the cancel + claim + background launch pattern used by ``resume``
        and ``startWorkflowDefinitionSeeded``.
        """
        ctx, cancel = _new_cancel_context()
        if not self.claim_running(run_id, cancel):
            cancel()
            if retry_on_conflict:
                self._track_background_task(
                    asyncio.create_task(self.resume_after_scheduler_release(run_id))
                )
            return
        self._track_background_task(asyncio.create_task(self.execute(ctx, run_id)))

    def _track_background_task(self, task: asyncio.Task[Any]) -> None:
        tasks = getattr(self, "_scheduler_tasks", None)
        if tasks is None:
            tasks = set()
            self._scheduler_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def resume(self, run_id: str) -> None:
        current = await maybe_await(self.repo.runs.run_state(run_id))
        if current is None or current.status != "running" or not self.owns_run(current):
            return
        self._spawn_execute(run_id, retry_on_conflict=True)
        return

    Resume = resume

    async def resume_after_scheduler_release(self, run_id: str) -> None:
        from hhcortex.domain.run import run_is_workspace

        with self.mu:
            ttl = self.lease_ttl
        timeout = ttl.total_seconds() if ttl is not None else 0.0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout, 0.0)
        while True:
            await asyncio.sleep(0.02)
            if getattr(self, "is_run_scheduler_active", None)(run_id):
                if loop.time() >= deadline:
                    return
                continue
            current = await maybe_await(self.repo.runs.run_state(run_id))
            if current is not None and current.status == "running":
                if run_is_workspace(current) and not self.owns_run(current):
                    try:
                        await maybe_await(self.acquire_lease(current))
                    except Exception:
                        return
                if self.owns_run(current):
                    await maybe_await(self.resume(run_id))
            return

    ResumeAfterSchedulerRelease = resume_after_scheduler_release

    async def run_control_requested(self, run_id: str) -> bool:
        return bool(await maybe_await(self.repo.runs.run_control_requested(run_id)))

    RunControlRequested = run_control_requested

    async def _cancel_runner_tasks_best_effort(self, run_id: str) -> None:
        fn = getattr(self, "cancel_runner_tasks_for_run", None)
        try:
            if callable(fn):
                await maybe_await(fn(run_id))
            else:
                await maybe_await(
                    self.repo.runners.cancel_runner_tasks_for_run(run_id, utcnow())
                )
        except Exception:
            pass

    async def _release_lease_best_effort(self, run_id: str, generation: int) -> None:
        with self.mu:
            instance_id = self.instance_id
        try:
            await maybe_await(self.repo.runs.release_run_lease(run_id, instance_id, generation))
        except Exception:
            pass


__all__ = ["RunRecoveryMixin"]