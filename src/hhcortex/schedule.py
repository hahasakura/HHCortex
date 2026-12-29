"""Schedule job execution service.

Due-time computation, claiming,
dispatch eligibility, background ticker, and execution history recording.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import datetime as dt
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from . import cronexpr
from .domain import issue as issue_domain
from .domain import schedule_execution as se
from .domain import workflow as workflow_domain
from .domain.models import (
    Issue,
    ScheduleJob,
    ScheduleJobBlocker,
    ScheduleJobExecution,
    ScheduleJobExecutionRun,
    TokenUsage,
)
from .domain.notification_template import notification_text, parse_notification_result

logger = logging.getLogger(__name__)

INTERRUPTED_REASON = "上次运行中断（服务重启）"
_NOT_FOUND = "schedule job not found"
_ALREADY_RUNNING = "该定时任务正在运行"

Dispatcher = Callable[[ScheduleJob, Issue, str], Any]
RunDispatcher = Callable[[ScheduleJob, Issue, str], Any]
BaselineGuard = Callable[[ScheduleJob, list[Issue]], Any]
AssistantPrep = Callable[[ScheduleJob], Any]
AssistantSessionPrep = Callable[[ScheduleJob, Any], Any]


@dataclass
class AssistantRunResult:
    message: str = ""
    session_id: str = ""
    model: str = ""
    usage: TokenUsage | None = None


class ScheduleError(Exception):
    """Base error for schedule operations."""


class ScheduleJobNotFoundError(ScheduleError, LookupError):
    def __init__(self, message: str = _NOT_FOUND) -> None:
        super().__init__(message)


class ScheduleAlreadyRunningError(ScheduleError):
    """The job is still running on this instance (or persisted as running)."""

    def __init__(self, job: ScheduleJob) -> None:
        super().__init__(_ALREADY_RUNNING)
        self.job = job


class ScheduleNotDueError(ScheduleError):
    """Internal signal: the job is not due at the requested instant."""

    def __init__(self, job: ScheduleJob) -> None:
        super().__init__("schedule job is not due")
        self.job = job


class ScheduleRunError(ScheduleError):
    """A run failed; the finalized job record is attached for callers."""

    def __init__(self, cause: BaseException, job: ScheduleJob) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.job = job


def _is_zero(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def _norm(value: dt.datetime | None) -> dt.datetime | None:
    """Normalize to naive UTC, or None for zero time."""
    if _is_zero(value):
        return None
    assert value is not None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _maybe(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def next_run_at(job: ScheduleJob) -> tuple[dt.datetime | None, bool]:
    """Return (next_run_at, ok) for the timer; ok is False when disabled/invalid.

    A (None, True) result means the job has no timestamps at all and is due
    immediately.
    """
    if not job.enabled:
        return None, False
    anchor = _norm(job.last_run_at)
    enabled_at = _norm(job.enabled_at)
    if enabled_at is not None and (anchor is None or enabled_at > anchor):
        anchor = enabled_at
    if anchor is None:
        anchor = _norm(job.created_at)
    if anchor is None:
        return None, True
    cron = (job.cron or "").strip()
    if cron:
        anchor_aware = (
            anchor if anchor.tzinfo is not None else anchor.replace(tzinfo=dt.UTC)
        )
        try:
            nxt = cronexpr.next_after(cron, anchor_aware)
        except Exception:
            return None, False
        return _norm(nxt), True
    interval = max(30, int(job.interval_sec or 0))
    return anchor + dt.timedelta(seconds=interval), True


NextRunAt = next_run_at


def job_due(job: ScheduleJob, now: dt.datetime) -> bool:
    if job.last_status == "running":
        return False
    nxt, ok = next_run_at(job)
    if not ok:
        return False
    moment = _norm(now)
    if nxt is None:
        return True
    return moment is None or nxt <= moment


def join_block_reasons(blocked: dict[str, ScheduleJobBlocker]) -> str:
    seen: set[str] = set()
    parts: list[str] = []
    for repo_id in sorted(blocked):
        reason = (blocked[repo_id].reason or "").strip()
        if reason == "" or reason in seen:
            continue
        seen.add(reason)
        parts.append(reason)
    return "；".join(parts)


def merge_blockers(
    prev: list[ScheduleJobBlocker],
    blocked: dict[str, ScheduleJobBlocker],
    now: dt.datetime,
) -> list[ScheduleJobBlocker]:
    since: dict[str, dt.datetime] = {}
    for item in prev:
        moment = _norm(item.since)
        if item.repository_id != "" and moment is not None:
            since[item.repository_id] = moment
    out: list[ScheduleJobBlocker] = []
    for repo_id in sorted(blocked):
        item = copy.deepcopy(blocked[repo_id])
        if item.repository_id == "":
            item.repository_id = repo_id
        existing = since.get(item.repository_id)
        item.since = existing if existing is not None else _norm(now)
        out.append(item)
    out.sort(key=lambda blocker: blocker.repository_id)
    return out


class Service:
    """Scheduled job runner backed by MysqlStore repos."""

    def __init__(self, store: Any = None, sync: Any = None, dispatch: Dispatcher | None = None) -> None:
        self.store = store
        self.sync = sync
        self.dispatch: Dispatcher | None = dispatch
        self.run_dispatch: RunDispatcher | None = None
        self.guard: BaselineGuard | None = None
        self.assistant: AssistantPrep | None = None
        self.assistant_run: AssistantSessionPrep | None = None
        self._lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self._stop_event: asyncio.Event | None = None
        self._stopped = False
        self._started_at: dt.datetime | None = None
        self._running: dict[str, bool] = {}
        self._last_finished_at: dict[str, dt.datetime] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._job_tasks: set[asyncio.Task[Any]] = set()
        self._loose_tasks: set[asyncio.Task[Any]] = set()

    # --- configuration ---------------------------------------------------

    def set_baseline_guard(self, guard: BaselineGuard | None) -> None:
        self.guard = guard

    def set_assistant_prep(self, fn: AssistantPrep | None) -> None:
        self.assistant = fn

    def set_assistant_session_prep(self, fn: AssistantSessionPrep | None) -> None:
        self.assistant_run = fn

    def set_run_dispatcher(self, fn: RunDispatcher | None) -> None:
        self.run_dispatch = fn

    # --- lifecycle -------------------------------------------------------

    def start(self) -> None:
        self.start_after(None)

    def start_after(self, recovery_gate: Any = None) -> None:
        """Start the ticker now; defer interrupted-job recovery until the gate closes."""
        if self._stop_event is not None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError as err:
            raise RuntimeError(
                "schedule.Service.start_after requires a running event loop"
            ) from err
        self._stop_event = asyncio.Event()
        self._started_at = _now()
        stop = self._stop_event
        if recovery_gate is None:
            # Recovery runs synchronously before returning from StartAfter; keep the
            # task out of Stop's cancellation so an immediate Stop cannot lose the
            # recovery pass.
            self._spawn_loose(self._recover_interrupted_async())
        else:
            self._spawn_bg(self._recover_after_gate(recovery_gate, stop))
        self._spawn_bg(self._tick(stop))

    def stop(self) -> None:
        """End the ticker; a job already executing runs to completion."""
        if self._stop_event is None or self._stopped:
            return
        self._stopped = True
        self._stop_event.set()
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()

    def _track(
        self, bucket: set[asyncio.Task[Any]], coro: Awaitable[Any]
    ) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        bucket.add(task)

        def done(t: asyncio.Task[Any], *_args: Any) -> None:
            bucket.discard(t)
            if not t.cancelled():
                err = t.exception()
                if err is not None:
                    logger.warning("schedule task failed: %s", err)

        task.add_done_callback(done)
        return task

    def _spawn_bg(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        return self._track(self._bg_tasks, coro)

    def _spawn_loose(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        return self._track(self._loose_tasks, coro)

    def _spawn_job(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        return self._track(self._job_tasks, coro)

    async def _recover_after_gate(self, gate: Any, stop: asyncio.Event) -> None:
        gate_wait = asyncio.ensure_future(_wait_gate(gate))
        stop_wait = asyncio.ensure_future(stop.wait())
        try:
            done, pending = await asyncio.wait(
                {gate_wait, stop_wait}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if gate_wait in done and not stop.is_set():
                await self._recover_interrupted_async()
        except asyncio.CancelledError:
            gate_wait.cancel()
            stop_wait.cancel()
            raise

    async def _tick(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=15)
                return
            except TimeoutError:
                pass
            try:
                await self.run_due_jobs()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("schedule ticker failed")

    def _recover_interrupted_jobs_sync(self) -> None:
        # Only used when a caller drives recovery without a running loop.
        raise RuntimeError("use recover_interrupted_jobs()")

    async def recover_interrupted_jobs(self) -> None:
        await self._recover_interrupted_async()

    async def _recover_interrupted_async(self) -> None:
        if self.store is None:
            return
        for job in await self.store.catalog.schedule_jobs():
            if job.last_status != "running":
                continue
            job.last_status = "failed"
            job.last_error = INTERRUPTED_REASON
            logger.info(
                "schedule job %s trace=%s: %s",
                job.id,
                job.last_trace_id,
                INTERRUPTED_REASON,
            )
            await self._save_result(job)
        cutoff = self._started_at
        if _is_zero(cutoff):
            cutoff = _now()
        assert cutoff is not None
        try:
            await self.store.catalog.fail_running_schedule_job_executions(
                cutoff, INTERRUPTED_REASON
            )
        except Exception as err:
            logger.warning("schedule executions recover: %s", err)

    # --- due jobs --------------------------------------------------------

    async def run_due_jobs(self) -> None:
        await self.run_due_jobs_at(_now())

    async def run_due_jobs_at(self, now: dt.datetime) -> None:
        if self.store is None:
            return
        for job in await self.store.catalog.schedule_jobs():
            try:
                claimed = await self.claim_job(job.id, now)
            except (ScheduleAlreadyRunningError, ScheduleNotDueError):
                continue
            except Exception as err:
                logger.warning("schedule job %s: %s", job.id, err)
                continue
            self._execute_async(claimed, "timer")

    # --- claiming --------------------------------------------------------

    async def _claim(self, job_id: str) -> ScheduleJob:
        return await self.claim_job(job_id, None)

    async def claim_job(
        self, job_id: str, due_at: dt.datetime | None = None
    ) -> ScheduleJob:
        async with self._lock:
            assert self.store is not None
            job = await self.store.catalog.schedule_job(job_id)
            if job is None:
                raise ScheduleJobNotFoundError()
            if self._running.get(job_id) or job.last_status == "running":
                raise ScheduleAlreadyRunningError(job)
            moment = _norm(due_at)
            if moment is not None:
                candidate = copy.deepcopy(job)
                finished = self._last_finished_at.get(job_id)
                if (
                    (job.cron or "").strip() != ""
                    and finished is not None
                    and (
                        _norm(candidate.last_run_at) is None
                        or finished > (_norm(candidate.last_run_at) or finished)
                    )
                ):
                    candidate.last_run_at = finished
                if not job_due(candidate, moment):
                    raise ScheduleNotDueError(job)
            self._running[job_id] = True
            job.last_run_at = _now()
            job.last_status = "running"
            job.last_error = ""
            job.last_dispatched = 0
            job.last_pulled = 0
            job.last_assistant_message = ""
            job.notification_result = ""
            job.last_session_id = ""
            job.last_trace_id = se.new_trace_id()
            return await self._save_result(job)

    async def _release(self, job_id: str) -> None:
        async with self._lock:
            self._running.pop(job_id, None)
            self._last_finished_at[job_id] = _now()

    # --- public run entry points ----------------------------------------

    async def run_job(self, job_id: str) -> ScheduleJob:
        return await self._run_job(job_id, "timer")

    async def run_now(self, job_id: str) -> ScheduleJob:
        return await self._run_job(job_id, "manual_run")

    async def _run_job(self, job_id: str, trigger_origin: str) -> ScheduleJob:
        job = await self._claim(job_id)
        try:
            return await self._execute(job, trigger_origin)
        finally:
            await self._release(job_id)

    async def start_now(self, job_id: str) -> ScheduleJob:
        job = await self._claim(job_id)
        opened: asyncio.Future[str] | None = None
        done: asyncio.Event | None = None
        if job.skip_dispatch and self.assistant_run is not None:
            loop = asyncio.get_running_loop()
            opened = loop.create_future()
            done = asyncio.Event()
        self._execute_async_with_notify(job, "manual_run", opened, done)
        if opened is not None and done is not None:
            opened_task = asyncio.ensure_future(opened)
            done_task = asyncio.ensure_future(done.wait())
            finished, pending = await asyncio.wait(
                {opened_task, done_task},
                timeout=1.5,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if opened_task in finished and not opened_task.cancelled():
                session_id = opened_task.result()
                if session_id:
                    job.last_session_id = session_id
                    if se.schedule_job_uses_fixed_session(job):
                        job.fixed_session_id = session_id
            elif done_task in finished and self.store is not None:
                stored = await self.store.catalog.schedule_job(job_id)
                if stored is not None:
                    job = stored
        return job

    def _execute_async(self, job: ScheduleJob, trigger_origin: str) -> None:
        self._execute_async_with_notify(job, trigger_origin, None, None)

    def _execute_async_with_notify(
        self,
        job: ScheduleJob,
        trigger_origin: str,
        opened: asyncio.Future[str] | None,
        done: asyncio.Event | None,
    ) -> None:
        async def runner() -> None:
            try:
                await self._execute_with_opened(job, trigger_origin, opened)
            except ScheduleRunError as err:
                logger.warning(
                    "schedule job %s trace=%s: %s",
                    job.id,
                    job.last_trace_id,
                    err.cause,
                )
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning(
                    "schedule job %s trace=%s: %s",
                    job.id,
                    job.last_trace_id,
                    err,
                )
            finally:
                if done is not None:
                    done.set()
                await self._release(job.id)

        self._spawn_job(runner())

    # --- execution -------------------------------------------------------

    async def _execute(self, job: ScheduleJob, trigger_origin: str) -> ScheduleJob:
        return await self._execute_with_opened(job, trigger_origin, None)

    async def _execute_with_opened(
        self,
        job: ScheduleJob,
        trigger_origin: str,
        opened: asyncio.Future[str] | None,
    ) -> ScheduleJob:
        execution = await self._begin_execution(job, trigger_origin)
        return await self._execute_job(job, trigger_origin, execution, opened)

    async def _execute_job(
        self,
        job: ScheduleJob,
        trigger_origin: str,
        execution: ScheduleJobExecution,
        opened: asyncio.Future[str] | None,
    ) -> ScheduleJob:
        async def finish(
            result: ScheduleJob, cause: BaseException | None = None
        ) -> ScheduleJob:
            await self._finish_execution(execution, result)
            saved = await self._save_result(result)
            if cause is not None:
                raise ScheduleRunError(cause, saved)
            return saved

        if (self.assistant is not None or self.assistant_run is not None) and (
            (job.assistant_prompt or "").strip() != "" or job.shared_task_id != ""
        ):
            run, prep_err = await self._run_assistant(job, execution, opened)
            msg, session_id = run.message, run.session_id
            if session_id == "" and execution is not None:
                session_id = execution.session_id
            if execution is not None:
                se.record_execution_usage(execution, run.model, run.usage)
            job.last_session_id = session_id
            if session_id != "" and se.schedule_job_uses_fixed_session(job):
                job.fixed_session_id = session_id
            job.notification_result = notification_text(msg, 18000)
            _, plain, _ = parse_notification_result(msg)
            job.last_assistant_message = notification_text(plain, 1200)
            if prep_err is not None:
                job.last_status = "failed"
                job.last_error = str(prep_err)
                job.last_pulled = 0
                job.blockers = []
                return await finish(job, prep_err)

        if not workflow_domain.schedule_job_dispatches_sop(job):
            job.last_pulled = 0
            job.last_dispatched = 0
            job.last_status = "success"
            job.last_error = ""
            job.blockers = []
            return await finish(job)

        async with self._dispatch_lock:
            matched = await self.matching_issues(job)
            job.last_pulled = len(matched)
            eligible = await self.eligible_issues(job, matched)
            blocked: dict[str, ScheduleJobBlocker] = {}
            if self.guard is not None and len(eligible) > 0:
                try:
                    blocked = await _maybe(self.guard(job, eligible)) or {}
                except Exception as err:
                    job.last_status = "failed"
                    job.last_error = str(err)
                    job.last_dispatched = 0
                    job.blockers = []
                    return await finish(job, err)
            dispatched = 0
            limit = workflow_domain.schedule_job_dispatch_limit(job)
            for issue in eligible:
                if dispatched >= limit:
                    break
                if await issue_blocked(self.store, issue, blocked):
                    continue
                try:
                    run_id = await self._dispatch_issue(job, issue, trigger_origin)
                except Exception as err:
                    text = str(err)
                    if "已经跑过" in text or "澄清未达标" in text:
                        continue
                    job.last_status = "failed"
                    job.last_error = text
                    job.last_dispatched = dispatched
                    job.blockers = []
                    return await finish(job, err)
                if execution is not None:
                    execution.runs.append(
                        ScheduleJobExecutionRun(
                            issue_id=issue.id,
                            issue_title=issue.title,
                            run_id=run_id or "",
                        )
                    )
                dispatched += 1
            job.last_dispatched = dispatched
            if len(blocked) > 0:
                job.last_status = "waiting"
                job.last_error = join_block_reasons(blocked)
                job.blockers = merge_blockers(job.blockers, blocked, _now())
                return await finish(job)
            job.last_status = "success"
            job.last_error = ""
            job.blockers = []
            return await finish(job)

    async def _run_assistant(
        self,
        job: ScheduleJob,
        execution: ScheduleJobExecution | None,
        opened: asyncio.Future[str] | None,
    ) -> tuple[AssistantRunResult, BaseException | None]:
        if self.assistant_run is not None:
            async def report(session_id: str) -> None:
                await self._record_opened_session(job, execution, session_id)
                if opened is not None and not opened.done() and session_id:
                    opened.set_result(session_id)

            try:
                result = await _maybe(self.assistant_run(job, report))
            except Exception as err:
                return AssistantRunResult(), err
            if isinstance(result, AssistantRunResult):
                return result, None
            if result is None:
                return AssistantRunResult(), None
            return result, None
        assert self.assistant is not None
        try:
            message = await _maybe(self.assistant(job))
        except Exception as err:
            return AssistantRunResult(), err
        return AssistantRunResult(message=message or ""), None

    async def _record_opened_session(
        self,
        job: ScheduleJob,
        execution: ScheduleJobExecution | None,
        session_id: str,
    ) -> None:
        if session_id == "":
            return
        if execution is not None and execution.session_id != session_id:
            execution.session_id = session_id
            try:
                assert self.store is not None
                await self.store.catalog.put_schedule_job_execution(execution)
            except Exception as err:
                logger.warning(
                    "schedule job %s trace=%s: record session: %s",
                    job.id,
                    execution.trace_id,
                    err,
                )
        try:
            assert self.store is not None
            await self.store.catalog.save_schedule_job_run_session(
                job.id, job.last_run_at, session_id
            )
        except Exception as err:
            logger.warning(
                "schedule job %s trace=%s: record session: %s",
                job.id,
                job.last_trace_id,
                err,
            )

    async def _dispatch_issue(
        self, job: ScheduleJob, issue: Issue, trigger_origin: str
    ) -> str:
        if self.run_dispatch is not None:
            result = await _maybe(self.run_dispatch(job, issue, trigger_origin))
            if isinstance(result, tuple):
                run_id, err = result[0], result[1] if len(result) > 1 else None
                if err is not None:
                    if isinstance(err, BaseException):
                        raise err
                    raise ScheduleError(str(err))
                return run_id or ""
            return result or ""
        if self.dispatch is None:
            raise ScheduleError("schedule dispatcher is not configured")
        await _maybe(self.dispatch(job, issue, trigger_origin))
        return ""

    async def _begin_execution(
        self, job: ScheduleJob, trigger_origin: str
    ) -> ScheduleJobExecution:
        trace_id = job.last_trace_id or se.new_trace_id()
        started = _norm(job.last_run_at) or _now()
        execution = ScheduleJobExecution(
            id=se.schedule_job_execution_id(trace_id),
            job_id=job.id,
            job_name=job.name,
            job_kind=se.schedule_job_kind(job),
            project_id=job.project_id,
            trace_id=trace_id,
            trigger_origin=trigger_origin,
            status="running",
            started_at=started,
        )
        try:
            assert self.store is not None
            await self.store.catalog.put_schedule_job_execution(execution)
        except Exception as err:
            logger.warning(
                "schedule job %s trace=%s: record execution: %s",
                job.id,
                trace_id,
                err,
            )
        return execution

    async def _finish_execution(
        self, execution: ScheduleJobExecution | None, result: ScheduleJob
    ) -> None:
        if execution is None:
            return
        finished = _now()
        execution.status = result.last_status
        execution.error = result.last_error
        execution.pulled = result.last_pulled
        execution.dispatched = result.last_dispatched
        execution.assistant_message = result.last_assistant_message
        execution.session_id = result.last_session_id
        execution.finished_at = finished
        started = _norm(execution.started_at)
        if started is not None:
            execution.duration_ms = int((finished - started).total_seconds() * 1000)
        try:
            assert self.store is not None
            await self.store.catalog.put_schedule_job_execution(execution)
        except Exception as err:
            logger.warning(
                "schedule job %s trace=%s: record execution: %s",
                execution.job_id,
                execution.trace_id,
                err,
            )

    # --- issue selection -------------------------------------------------

    async def matching_issues(self, job: ScheduleJob) -> list[Issue]:
        out: list[Issue] = []
        assert self.store is not None
        for issue in await self.store.issues.issues():
            if job.project_id != "" and issue.project_id != job.project_id:
                continue
            if not workflow_domain.schedule_job_matches_issue_status(
                job, issue.status
            ):
                continue
            if not workflow_domain.schedule_job_matches_issue_source(
                job, issue.source
            ):
                continue
            out.append(issue)
        return out

    async def eligible_issues(
        self, job: ScheduleJob, matched: list[Issue]
    ) -> list[Issue]:
        eligible: list[Issue] = []
        assert self.store is not None
        for issue in matched:
            if workflow_domain.schedule_job_resolve_workflow(job, issue) == "":
                continue
            if (
                await self.store.issues.issue_has_task(issue.id)
                or issue_domain.issue_delivery_locked(issue)
                or issue_domain.issue_gongfeng_closed(issue)
                or issue.status in ("done", "closed", "cancelled")
                or issue.automation_state == "ignored"
            ):
                continue
            if len(await self.store.issues.unmet_issue_prerequisites(issue)) > 0:
                continue
            eligible.append(issue)
        return eligible

    async def _save_result(self, result: ScheduleJob) -> ScheduleJob:
        assert self.store is not None
        try:
            if result.last_status == "running":
                await self.store.catalog.put_schedule_job(result)
            else:
                await self.store.catalog.save_schedule_job_result(result)
        except Exception as err:
            logger.warning(
                "schedule job %s trace=%s: save %s result: %s",
                result.id,
                result.last_trace_id,
                result.last_status,
                err,
            )
        stored = await self.store.catalog.schedule_job(result.id)
        return stored if stored is not None else result


async def issue_repository_ids(store: Any, issue: Issue) -> list[str]:
    ids = issue_domain.issue_effective_repository_ids(issue)
    if ids:
        return list(ids)
    if store is not None:
        project = await store.projects.project(issue.project_id)
        if project is not None:
            default_repo = (project.default_repository_id or "").strip()
            if default_repo != "":
                return [default_repo]
    return []


async def issue_blocked(
    store: Any, issue: Issue, blocked: dict[str, ScheduleJobBlocker] | None
) -> bool:
    if not blocked:
        return False
    for repo_id in await issue_repository_ids(store, issue):
        if repo_id in blocked:
            return True
    return False


async def _wait_gate(gate: Any) -> None:
    if gate is None:
        return
    if isinstance(gate, asyncio.Event):
        await gate.wait()
        return
    wait = getattr(gate, "wait", None)
    if callable(wait):
        result = wait()
        if inspect.isawaitable(result):
            await result
        return
    if inspect.isawaitable(gate):
        await gate


__all__ = [
    "INTERRUPTED_REASON",
    "AssistantRunResult",
    "NextRunAt",
    "ScheduleAlreadyRunningError",
    "ScheduleError",
    "ScheduleJobNotFoundError",
    "ScheduleNotDueError",
    "ScheduleRunError",
    "Service",
    "issue_blocked",
    "issue_repository_ids",
    "job_due",
    "join_block_reasons",
    "merge_blockers",
    "next_run_at",
]