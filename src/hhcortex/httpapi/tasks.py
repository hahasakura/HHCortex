"""Task list/detail handlers and periodic task-state synchronization."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import time as time_module
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import project_access as pa
from .business_permissions import maybe_ok, repo_call, server_of
from .server import HandlerBase

SYNC_TASKS_INTERVAL = 2.0


def task_status_from_run(run_status: str) -> str:
    return {
        "queued": "queued",
        "running": "running",
        "waiting": "running",
        "succeeded": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    }.get(str(run_status or ""), "")


def _tracker_closed(issue: Any) -> bool:
    try:
        from hhcortex.domain.issue import issue_tracker_closed

        return bool(issue_tracker_closed(issue))
    except Exception:
        ref = getattr(issue, "external_ref", None)
        if ref is None or str(getattr(issue, "source", "") or "") not in (
            "gongfeng",
            "tapd",
            "github",
        ):
            return False
        state = str(getattr(ref, "external_state", "") or "").strip().lower()
        return state in ("closed", "已关闭")


def _delivery_locked(issue: Any) -> bool:
    try:
        from hhcortex.domain.issue import issue_delivery_locked

        return bool(issue_delivery_locked(issue))
    except Exception:
        return str(getattr(issue, "delivery_state", "") or "").strip().lower() == "merged"


def issue_status_from_latest_task(issue: Any, task_status: str) -> str:
    status = str(getattr(issue, "status", "") or "")
    if status.casefold() == "closed":
        return "closed"
    if _tracker_closed(issue):
        return "closed"
    if _delivery_locked(issue):
        return "done"
    if task_status == "running":
        return "in_progress"
    if task_status == "completed":
        return "done" if status == "done" else "in_review"
    if task_status == "failed":
        return "blocked"
    if task_status == "cancelled":
        return "done" if status == "done" else "cancelled"
    return status


def _created_key(task: Any) -> dt.datetime:
    value = getattr(task, "created_at", None)
    if value is None:
        return dt.datetime.min
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def latest_task_by_issue(tasks: list[Any]) -> dict[str, Any]:
    latest: dict[str, Any] = {}
    for task in tasks:
        issue_id = str(getattr(task, "issue_id", "") or "")
        if issue_id == "":
            continue
        prev = latest.get(issue_id)
        if prev is None:
            latest[issue_id] = task
            continue
        created = _created_key(task)
        previous_created = _created_key(prev)
        task_id = str(getattr(task, "id", "") or "")
        prev_id = str(getattr(prev, "id", "") or "")
        if created > previous_created or (created == previous_created and task_id > prev_id):
            latest[issue_id] = task
    return latest


def _public_task(task: Any) -> Any:
    try:
        from hhcortex.domain.project import public_repository_context

        context = public_repository_context(getattr(task, "repository", None))
    except Exception:
        context = getattr(task, "repository", None)
    duplicated = copy.copy(task)
    duplicated.repository = context
    return duplicated


def _run_has_active_node(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_has_active_node

        return bool(run_has_active_node(run))
    except Exception:
        method = getattr(run, "has_active_node", None)
        if callable(method):
            return bool(method())
        nodes = getattr(run, "nodes", None)
        items = nodes.values() if isinstance(nodes, dict) else (nodes or [])
        for node in items:
            if node is not None and getattr(node, "status", None) in ("running", "pending_input"):
                return True
        return False


def _run_project_id(run: Any, issue_project_id: str = "") -> str:
    try:
        from hhcortex.domain.project import run_project_id

        return run_project_id(run, issue_project_id)
    except Exception:
        context = getattr(run, "execution_context", None)
        project_id = str(getattr(context, "project_id", "") or "").strip()
        if project_id != "":
            return project_id
        return (issue_project_id or "").strip()


def _execution_blocked_reason(issue: Any) -> str:
    try:
        from hhcortex.domain.issue import issue_execution_blocked_reason

        return str(issue_execution_blocked_reason(issue) or "")
    except Exception:
        return ""


class TasksHandlers(HandlerBase):
    """tasksHandlers: task reads plus throttled state synchronization."""

    def __init__(self, server: Any, /, **dependencies: Any) -> None:
        super().__init__(server, **dependencies)
        self.sync_tasks_lock = asyncio.Lock()
        self.sync_tasks_at = 0.0

    async def tasks(self, request: Request) -> Response:
        await self.sync_tasks()
        items = list(
            await repo_call(self, "tasks", ("tasks", "Tasks"), default=[]) or []
        )
        allowed_projects, restricted = await pa.visible_project_id_set(request, server_of(self))
        if restricted:
            user = await ac.request_user(request, True, server_of(self))
            authenticated = user is not None
            uid = int(getattr(user, "id", 0) or 0) if user is not None else 0
            issue_projects: dict[str, str] = {}
            issues = list(
                await repo_call(self, "issues", ("issues", "Issues"), default=[]) or []
            )
            for issue in issues:
                issue_projects[str(getattr(issue, "id", "") or "")] = str(
                    getattr(issue, "project_id", "") or ""
                )
            run_headers: dict[str, Any] | None = None
            visible: list[Any] = []
            allowed = allowed_projects or set()
            for task in items:
                issue_id = str(getattr(task, "issue_id", "") or "")
                project_id = issue_projects.get(issue_id, "")
                run_id = str(getattr(task, "run_id", "") or "")
                if project_id != "":
                    if project_id not in allowed:
                        continue
                elif run_id != "":
                    if run_headers is None:
                        run_headers = {}
                        try:
                            runs = await repo_call(
                                self,
                                "runs",
                                ("run_summaries_for", "RunSummariesFor"),
                                _empty_analytics_filter(),
                                "",
                                default=None,
                            )
                        except Exception:
                            runs = None
                        for run in list(runs or []):
                            run_headers[str(getattr(run, "id", "") or "")] = run
                    run = run_headers.get(run_id)
                    if run is None or str(getattr(run, "id", "") or "") == "":
                        continue
                    project = _run_project_id(run, "")
                    if project != "":
                        if project not in allowed:
                            continue
                    else:
                        context = getattr(run, "execution_context", None)
                        responsible = int(
                            getattr(context, "responsible_user_id", 0) or 0
                        )
                        if not authenticated or uid <= 0 or responsible != uid:
                            continue
                else:
                    continue
                visible.append(_public_task(task))
            return gh.json_response(visible, 200)
        return gh.json_response([_public_task(task) for task in items], 200)

    async def task(self, request: Request) -> Response:
        await self.sync_tasks()
        task_id = str(request.path_params.get("id", "") or "")
        value = await repo_call(self, "tasks", ("task", "Task"), task_id, default=None)
        task, found = await maybe_ok(value)
        if not found or task is None:
            return gh.json_response({"error": "task not found"}, 404)
        issue_id = str(getattr(task, "issue_id", "") or "")
        issue = await repo_call(self, "issues", ("issue", "Issue"), issue_id, default=None)
        issue_obj, issue_found = await maybe_ok(issue)
        if issue_found and issue_obj is not None and str(
            getattr(issue_obj, "project_id", "") or ""
        ).strip() != "":
            denied = await pa.require_project_reader(
                request, server_of(self), str(getattr(issue_obj, "project_id", "") or "")
            )
            if denied is not None:
                return denied
        else:
            _, restricted = await pa.visible_project_id_set(request, server_of(self))
            if restricted:
                allowed = False
                run_id = str(getattr(task, "run_id", "") or "")
                if run_id != "":
                    run_error: Exception | None = None
                    try:
                        run = await repo_call(
                            self, "runs", ("run_header", "RunHeader"), run_id, default=None
                        )
                    except Exception as exc:
                        run_error = exc
                        run = None
                    if run_error is None and run is not None and str(
                        getattr(run, "id", "") or ""
                    ) != "":
                        project = _run_project_id(run, "")
                        if project != "":
                            denied = await pa.require_project_reader(
                                request, server_of(self), project
                            )
                            if denied is not None:
                                return denied
                            allowed = True
                        else:
                            user = await ac.request_user(request, True, server_of(self))
                            uid = int(getattr(user, "id", 0) or 0) if user is not None else 0
                            context = getattr(run, "execution_context", None)
                            responsible = int(
                                getattr(context, "responsible_user_id", 0) or 0
                            )
                            if user is not None and uid > 0 and responsible == uid:
                                allowed = True
                if not allowed:
                    return gh.json_response(
                        {"error": "只有项目成员、项目 Owner 或平台管理员可以查看该项目的内容"}, 403
                    )
        return gh.json_response(_public_task(task), 200)

    async def settle_issue_tasks(self, issue_id: str) -> None:
        items = list(
            await repo_call(self, "tasks", ("tasks", "Tasks"), default=[]) or []
        )
        for task in items:
            if str(getattr(task, "issue_id", "") or "") != issue_id:
                continue
            run_id = str(getattr(task, "run_id", "") or "").strip()
            if run_id == "":
                continue
            try:
                run = await repo_call(
                    self, "runs", ("run_view", "RunView"), run_id, default=None
                )
            except Exception:
                continue
            if run is None or _run_has_active_node(run):
                continue
            status = task_status_from_run(str(getattr(run, "status", "") or ""))
            if status not in ("completed", "failed", "cancelled"):
                continue
            if status == str(getattr(task, "status", "") or ""):
                continue
            try:
                await repo_call(
                    self,
                    "tasks",
                    ("update_task_status", "UpdateTaskStatus"),
                    task,
                    status,
                    default=None,
                )
            except Exception:
                pass

    settleIssueTasks = settle_issue_tasks

    async def sync_tasks(self) -> None:
        lock = getattr(self, "sync_tasks_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self.sync_tasks_lock = lock
        async with lock:
            now = time_module.monotonic()
            last = getattr(self, "sync_tasks_at", 0.0) or 0.0
            if last > 0 and now - last < SYNC_TASKS_INTERVAL:
                return
            self.sync_tasks_at = now
            statuses = await repo_call(
                self, "runs", ("run_statuses", "RunStatuses"), default={}
            ) or {}
            active_runs = await repo_call(
                self, "runs", ("runs_with_active_nodes", "RunsWithActiveNodes"), default={}
            ) or {}
            items = list(
                await repo_call(self, "tasks", ("tasks", "Tasks"), default=[]) or []
            )
            for task in items:
                run_id = str(getattr(task, "run_id", "") or "")
                if run_id not in statuses:
                    if run_id.strip() != "" and str(getattr(task, "status", "") or "") in (
                        "queued",
                        "dispatched",
                        "running",
                    ):
                        try:
                            await repo_call(
                                self,
                                "tasks",
                                ("update_task_status", "UpdateTaskStatus"),
                                task,
                                "cancelled",
                                default=None,
                            )
                        except Exception:
                            pass
                        task.status = "cancelled"
                    continue
                status = task_status_from_run(str(statuses.get(run_id, "") or ""))
                if active_runs.get(run_id) and status in ("failed", "cancelled"):
                    status = "running"
                if status == "" or status == str(getattr(task, "status", "") or ""):
                    continue
                try:
                    await repo_call(
                        self,
                        "tasks",
                        ("update_task_status", "UpdateTaskStatus"),
                        task,
                        status,
                        default=None,
                    )
                except Exception:
                    pass
                task.status = status
            await self.sync_issues_to_latest_task(latest_task_by_issue(items))

    syncTasks = sync_tasks

    async def sync_issues_to_latest_task(self, latest: dict[str, Any]) -> None:
        issues = list(
            await repo_call(self, "issues", ("issues", "Issues"), default=[]) or []
        )
        for issue in issues:
            issue_id = str(getattr(issue, "id", "") or "")
            task = latest.get(issue_id)
            if task is None:
                continue
            task_id = str(getattr(task, "id", "") or "")
            task_status = str(getattr(task, "status", "") or "")
            next_status = issue_status_from_latest_task(issue, task_status)
            if (
                task_id == str(getattr(issue, "latest_task_id", "") or "")
                and next_status == str(getattr(issue, "status", "") or "")
            ):
                continue

            async def patch(current: Any, *, _task_id: str = task_id, _status: str = task_status) -> None:
                current.latest_task_id = _task_id
                current.status = issue_status_from_latest_task(current, _status)

            try:
                await repo_call(
                    self,
                    "issues",
                    ("patch_issue", "PatchIssue"),
                    issue_id,
                    patch,
                    default=None,
                )
            except Exception:
                pass


def _empty_analytics_filter() -> Any:
    from hhcortex.domain.models import AnalyticsFilter

    return AnalyticsFilter()


async def reject_blocked_issue_run_response(
    deps: Any, request: Request | None, run_id: str
) -> Response | None:
    store = getattr(deps, "store", None)
    if store is None:
        store = getattr(deps, "repo", None)
    if store is None:
        server = getattr(deps, "server", None)
        if server is not None:
            store = getattr(server, "store", None) or getattr(server, "repo", None)
    if store is None:
        return None
    run = await ac._call(getattr(store, "runs", None), ("run_view", "RunView"), run_id, default=None)
    if run is None:
        return None
    context = getattr(run, "execution_context", None)
    issue_id = str(getattr(context, "issue_id", "") or "").strip()
    if issue_id == "":
        return None
    issue = await ac._call(getattr(store, "issues", None), ("issue", "Issue"), issue_id, default=None)
    if issue is None:
        return None
    reason = _execution_blocked_reason(issue)
    if reason == "":
        return None
    return gh.json_response({"error": reason}, 409)


async def reject_blocked_issue_run(deps: Any, request: Any, run_id: str) -> bool:
    response = await reject_blocked_issue_run_response(deps, request, run_id)
    if response is None:
        return False
    if request is not None:
        state = getattr(request, "state", None)
        if state is not None:
            try:
                state.blocked_response = response
            except Exception:
                pass
    return True


def tasks_handlers(server: Any) -> TasksHandlers:
    handlers = getattr(server, "handlers", None)
    existing = handlers.get("tasks") if isinstance(handlers, dict) else None
    if existing is None:
        existing = getattr(server, "tasks", None)
    if not isinstance(existing, TasksHandlers):
        existing = TasksHandlers(server)
    if isinstance(handlers, dict):
        handlers["tasks"] = existing
    try:
        server.tasks = existing
    except Exception:
        pass
    return existing


def register_routes(server: Any) -> None:
    handler = tasks_handlers(server)
    server.get("/api/tasks", handler.tasks)
    server.get("/api/tasks/:id", handler.task)


__all__ = [
    "SYNC_TASKS_INTERVAL",
    "TasksHandlers",
    "issue_status_from_latest_task",
    "latest_task_by_issue",
    "register_routes",
    "reject_blocked_issue_run",
    "reject_blocked_issue_run_response",
    "task_status_from_run",
    "tasks_handlers",
]