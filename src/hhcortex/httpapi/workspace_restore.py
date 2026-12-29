"""Workspace restore, status and activity endpoints.

Routes registered here:

* ``POST /api/runs/:id/workspace/restore``
* ``GET /api/runs/:id/workspace/restore``
* ``POST /api/runs/:id/workspace/use``
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .run_access import workbench_project_allowed
from .run_workspace_edit import (
    RunWorkspaceEditMixin,
    runner_workspace_run_id,
    workspace_run_ident,
)
from .runs_helpers import (
    engine_of,
    error_response,
    path_param,
    sorted_map,
    store_of,
    subrepo,
    wire_time,
)

RESTORE_IDLE_TIMEOUT_SECONDS = 3600
RUNNER_WORKSPACE_GONE_MESSAGE = "执行机器 Daemon 已卸载，工作区已随之删除；重新连接执行机器也无法恢复此工作区"


# ---------------------------------------------------------------------------
# Duck-typed collaborator helpers


async def call_first(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    return default


async def engine_invoke(
    handler: Any,
    names: tuple[str, ...],
    variants: tuple[tuple[Any, ...], ...] = (),
    *,
    default: Any = None,
) -> Any:
    """Call the first available engine method, trying argument shapes in order."""
    engine = engine_of(handler)
    if engine is None:
        return default
    for name in names:
        method = getattr(engine, name, None)
        if not callable(method):
            continue
        last_error: TypeError | None = None
        for args in variants:
            try:
                return await gh.await_maybe(method(*args))
            except TypeError as exc:
                last_error = exc
                continue
        if last_error is not None:
            raise last_error
    return default


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        if isinstance(obj, dict):
            if name in obj:
                return obj[name]
            continue
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def _is_zero_time(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, datetime):
        return value.year <= 1
    if isinstance(value, str):
        return value in ("", "0001-01-01T00:00:00Z", "0001-01-01T00:00:00+00:00")
    return False


def _non_zero_time(value: Any) -> bool:
    return not _is_zero_time(value)


def _project_id(run: Any) -> str:
    ctx = getattr(run, "execution_context", None)
    if ctx is None and isinstance(run, dict):
        ctx = run.get("executionContext") or run.get("execution_context")
    if isinstance(ctx, dict):
        return str(ctx.get("projectId") or ctx.get("project_id") or "")
    return str(getattr(ctx, "project_id", "") or "")


def _run_is_personal(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_personal_workspace

        return bool(run_is_personal_workspace(run))
    except Exception:
        return getattr(run, "kind", "") == "workspace" and _project_id(run) == ""


def _workspace_cleaned_at(run: Any) -> Any:
    if isinstance(run, dict):
        return run.get("workspaceCleanedAt", run.get("workspace_cleaned_at"))
    return getattr(run, "workspace_cleaned_at", None)


async def find_run_state(handler: Any, run_id: str) -> Any:
    runs = subrepo(handler, "runs")
    value = await call_first(runs, ("run_state", "RunState"), run_id, default=None)
    if value is None:
        value = await call_first(store_of(handler), ("run_state", "RunState"), run_id, default=None)
    return value


async def find_run_header(handler: Any, run_id: str) -> Any:
    runs = subrepo(handler, "runs")
    value = await call_first(runs, ("run_header", "RunHeader"), run_id, default=None)
    if value is None:
        value = await call_first(store_of(handler), ("run_header", "RunHeader"), run_id, default=None)
    return value


async def project_run_user(handler: Any, request: Request, project: str) -> tuple[int, Response | None]:
    """Resolve the project run user: 401 without login, 403 without access."""
    server = getattr(handler, "server", None)
    user = await ac.request_user(request, True, server)
    if user is None:
        return 0, error_response("请先登录", 401)
    user_id = int(getattr(user, "id", 0) or 0)
    if project == "" or not await workbench_project_allowed(request, server if server is not None else handler, project, user_id):
        return 0, error_response("无权访问任务项目", 403)
    return user_id, None


async def workspace_edit_allowed(handler: Any, request: Request, run: Any, user_id: int) -> bool:
    method = getattr(handler, "workspace_edit_allowed", None)
    if callable(method):
        return bool(await gh.await_maybe(method(request, run, user_id)))
    if _run_is_personal(run):
        ctx = getattr(run, "execution_context", None)
        return user_id > 0 and user_id == int(getattr(ctx, "responsible_user_id", 0) or 0)
    if await ac.is_platform_admin(request, getattr(handler, "server", None)):
        return True
    projects = subrepo(handler, "projects")
    project_id = _project_id(run)
    project = await gh.await_maybe(projects.project(project_id)) if projects is not None and project_id else None
    if project is None:
        return False
    owner_id = int(getattr(project, "owner_id", 0) or 0)
    members = getattr(project, "members", None) or []
    if owner_id == user_id or (owner_id == 0 and len(members) == 0):
        return True
    for member in members:
        if int(getattr(member, "user_id", 0) or 0) == user_id and str(
            getattr(member, "role", "") or ""
        ).lower() != "viewer":
            return True
    return False


async def workspace_owner_access(handler: Any, request: Request, run: Any) -> tuple[int, int, str]:
    method = getattr(handler, "workspace_owner_access", None)
    if callable(method):
        return await gh.await_maybe(method(request, run))
    user = await ac.request_user(request, True, getattr(handler, "server", None))
    if user is None:
        return 0, 401, "请先登录"
    user_id = int(getattr(user, "id", 0) or 0)
    run_id = str(getattr(run, "id", "") or "")
    main_bot = str(getattr(getattr(request, "state", None), "main_bot_workspace_run", "") or "")
    if run_id == "" or (main_bot != run_id and not await workspace_edit_allowed(handler, request, run, user_id)):
        return 0, 403, "无权编辑该任务工作区"
    if workspace_run_ident(run) != run_id:
        return 0, 409, "子 LOOP 的共享工作区仅支持浏览"
    return user_id, 0, ""


async def workspace_owner(handler: Any, run: Any) -> tuple[Any, bool]:
    """Return the workspace owner for a run."""
    run_id = str(getattr(run, "id", "") or "")
    ident = workspace_run_ident(run)
    if ident == run_id:
        return run, True
    runner_id = await engine_invoke(
        handler,
        ("run_execution_runner", "RunExecutionRunner"),
        ((run,), (run_id,)),
        default="",
    )
    if runner_workspace_run_id(run) == run_id and str(runner_id or "") != "":
        return run, True
    owner = await find_run_header(handler, ident)
    if owner is None or str(getattr(owner, "id", "") or "") == "":
        return None, False
    if _run_is_personal(owner):
        return None, False
    if _project_id(owner) != _project_id(run):
        return None, False
    if workspace_run_ident(owner) != str(getattr(owner, "id", "") or ""):
        return None, False
    return owner, True


def _probe_request(owner: Any) -> Any:
    ctx = getattr(owner, "execution_context", None)
    layout = str(getattr(ctx, "runner_workspace_layout", "") or "")
    try:
        from hhcortex.domain.constants import RunnerWorkspaceOperationInfo
        from hhcortex.domain.models import RunnerWorkspaceRequest

        return RunnerWorkspaceRequest(
            run_id=str(getattr(owner, "id", "") or ""),
            run_status=str(getattr(owner, "status", "") or ""),
            workspace_layout=layout,
            operation=RunnerWorkspaceOperationInfo,
        )
    except Exception:
        return {
            "run_id": str(getattr(owner, "id", "") or ""),
            "run_status": str(getattr(owner, "status", "") or ""),
            "workspace_layout": layout,
            "operation": "info",
        }


def _exception_chain(err: BaseException):
    seen: set[int] = set()
    stack: list[BaseException] = [err]
    while stack:
        current = stack.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        cause = getattr(current, "__cause__", None)
        context = getattr(current, "__context__", None)
        if cause is not None:
            stack.append(cause)
        if context is not None:
            stack.append(context)


def is_workspace_in_use(err: BaseException) -> bool:
    try:
        from hhcortex.repo.errors import WorkspaceInUseError
    except Exception:
        WorkspaceInUseError = None  # type: ignore[assignment,misc]
    for item in _exception_chain(err):
        if WorkspaceInUseError is not None and isinstance(item, WorkspaceInUseError):
            return True
        if type(item).__name__ == "WorkspaceInUseError":
            return True
    return False


def _is_not_exist(err: BaseException) -> bool:
    for item in _exception_chain(err):
        if isinstance(item, FileNotFoundError):
            return True
        if getattr(item, "errno", None) == 2:
            return True
    return False


def respond_workspace_error(err: BaseException) -> Response:
    """Map workspace errors to HTTP responses: 404 for missing, otherwise 400."""
    status = 404 if _is_not_exist(err) else 400
    return error_response(str(err), status)


async def probe_runner_workspace(handler: Any, request: Request, owner: Any, runner_id: str) -> tuple[int, str]:
    runners = subrepo(handler, "runners")
    runner = await call_first(runners, ("runner", "Runner"), runner_id, default=None)
    if runner is None:
        return 410, RUNNER_WORKSPACE_GONE_MESSAGE
    controls = getattr(handler, "runner_controls", None)
    if controls is None:
        server = getattr(handler, "server", None)
        controls = getattr(server, "runner_controls", None) if server is not None else None
    if controls is None:
        return 503, "远程工作区通道未配置"
    req = _probe_request(owner)
    request_workspace = getattr(controls, "request_workspace", None) or getattr(controls, "requestWorkspace", None)
    if not callable(request_workspace):
        return 503, "远程工作区通道未配置"
    try:
        response = await asyncio.wait_for(_invoke_variants(request_workspace, ((runner_id, req), (request, runner_id, req))), timeout=12.0)
    except TimeoutError:
        return 409, "远程工作区读取超时"
    except Exception:
        return 409, "远程执行机器当前离线或工作区通道不可用"
    status = int(_attr(response, "status", default=0) or 0)
    err_text = str(_attr(response, "error", default="") or "")
    payload = _attr(response, "payload", default=None)
    if status == 404 and _non_zero_time(_workspace_cleaned_at(owner)):
        return 0, ""
    if err_text:
        if status < 400 or status > 599:
            status = 400
        return status, err_text
    if not payload:
        return 502, "远程执行机器返回了空响应"
    return 0, ""


async def _invoke_variants(method: Any, variants: tuple[tuple[Any, ...], ...]) -> Any:
    last_error: TypeError | None = None
    for args in variants:
        try:
            return await gh.await_maybe(method(*args))
        except TypeError as exc:
            last_error = exc
            continue
    if last_error is not None:
        raise last_error
    return None


def restore_state_wire(state: Any) -> dict[str, Any]:
    """Canonical WorkspaceRestoreStatus JSON order: status, startedAt, error."""
    if state is None:
        return {"status": ""}
    to_wire = getattr(state, "to_wire", None)
    raw = to_wire() if callable(to_wire) else state
    if not isinstance(raw, dict):
        raw = {
            "status": getattr(raw, "status", ""),
            "startedAt": getattr(raw, "started_at", None),
            "error": getattr(raw, "error", ""),
        }
    out: dict[str, Any] = {"status": str(raw.get("status") or "")}
    started = raw.get("startedAt", raw.get("started_at"))
    if started is not None and not _is_zero_time(started):
        out["startedAt"] = wire_time(started)
    err_text = str(raw.get("error") or "")
    if err_text:
        out["error"] = err_text
    return out


async def _meta_saved_at(meta: Any) -> Any:
    if isinstance(meta, tuple):
        meta = meta[0] if meta else None
    if meta is None:
        return None
    if isinstance(meta, dict):
        return meta.get("savedAt", meta.get("saved_at"))
    return getattr(meta, "saved_at", None)


def _restore_state_attr(state: Any, name: str, default: Any = "") -> Any:
    if isinstance(state, dict):
        return state.get(name, default)
    return getattr(state, name, default)


async def prepare_workspace_restore(handler: Any, request: Request, run_id: str) -> Response | None:
    """Prepare a workspace restore and return a Response when handled."""
    prefer = gh.header(request, "prefer", "")
    if "respond-async" not in prefer:
        try:
            await engine_invoke(
                handler,
                ("restore_conversation_workspace_if_needed", "RestoreConversationWorkspaceIfNeeded"),
                ((request, run_id), (run_id,)),
            )
        except Exception as exc:
            return gh.respond(exc)
        return None
    try:
        state = await engine_invoke(
            handler,
            ("start_workspace_restore", "StartWorkspaceRestore"),
            ((run_id,),),
        )
    except Exception as exc:
        if is_workspace_in_use(exc):
            body = sorted_map({"code": "workspace_busy", "error": str(exc), "retryAfterMs": 1000})
            return gh.json_response(body, 409, {"Retry-After": "1"})
        return respond_workspace_error(exc)
    status = str(_restore_state_attr(state, "status", "") or "")
    if status == "restoring":
        body = sorted_map({"workspaceRestore": restore_state_wire(state), "retryAfterMs": 1000})
        return gh.json_response(body, 202, {"Preference-Applied": "respond-async", "Retry-After": "1"})
    if status == "failed":
        body = sorted_map({"error": str(_restore_state_attr(state, "error", "") or ""), "workspaceRestore": restore_state_wire(state)})
        return gh.json_response(body, 409)
    return None


async def touch_workspace_use(handler: Any, run_id: str) -> None:
    now = datetime.now(UTC)
    store = store_of(handler)
    candidates = [
        getattr(store, "workspace_checkpoints", None) if store is not None else None,
        subrepo(handler, "runs"),
        store,
    ]
    for target in candidates:
        if target is None:
            continue
        method = getattr(target, "touch_workspace_use", None) or getattr(target, "TouchWorkspaceUse", None)
        if callable(method):
            await gh.await_maybe(method(run_id, now))
            return
    raise RuntimeError("workspace storage unavailable")


class WorkspaceRestoreMixin(RunWorkspaceEditMixin):
    """Workspace restore, restore-status and activity handlers."""

    async def workspace_restore(self, request: Request) -> Response:
        run_id = path_param(request, "id")
        run = await find_run_header(self, run_id)
        if run is None or str(getattr(run, "id", "") or "") == "":
            return error_response("运行不存在", 404)
        owner, ok = await workspace_owner(self, run)
        if not ok or owner is None:
            return error_response("共享工作区所属运行已不可用", 410)
        _uid, status, message = await workspace_owner_access(self, request, owner)
        if status != 0:
            return error_response(message, status)
        runner_id = await engine_invoke(
            self,
            ("run_execution_runner", "RunExecutionRunner"),
            ((owner,), (str(getattr(owner, "id", "") or ""),)),
            default="",
        )
        if str(runner_id or "") != "":
            probe_status, reason = await probe_runner_workspace(self, request, owner, str(runner_id))
            if probe_status != 0:
                return error_response(reason, probe_status)
        owner_id = str(getattr(owner, "id", "") or "")
        if "respond-async" in gh.header(request, "prefer", "") and _non_zero_time(_workspace_cleaned_at(owner)):
            meta = await engine_invoke(
                self,
                ("conversation_workspace_status", "ConversationWorkspaceStatus"),
                ((owner_id,),),
                default=None,
            )
            saved_at = await _meta_saved_at(meta)
            if _is_zero_time(saved_at):
                return error_response("没有已保存的工作区快照，无法恢复", 409)
            handled = await prepare_workspace_restore(self, request, owner_id)
            if handled is not None:
                return handled
            return gh.json_response({"idleTimeoutSeconds": RESTORE_IDLE_TIMEOUT_SECONDS, "restored": True})
        try:
            token = await engine_invoke(
                self,
                ("begin_conversation_workspace_use", "BeginConversationWorkspaceUse"),
                ((owner_id,),),
            )
        except Exception as exc:
            return error_response(str(exc), 409)
        try:
            await engine_invoke(
                self,
                ("prepare_conversation_workspace", "PrepareConversationWorkspace"),
                ((request, owner_id, token), (owner_id, token)),
            )
        except Exception as exc:
            end_token = token
            save_ctx = request
            try:
                await engine_invoke(
                    self,
                    ("end_conversation_workspace_use", "EndConversationWorkspaceUse"),
                    ((save_ctx, owner_id, end_token), (owner_id, end_token)),
                )
            except Exception:
                pass
            return error_response(str(exc), 409)
        try:
            await engine_invoke(
                self,
                ("end_conversation_workspace_use", "EndConversationWorkspaceUse"),
                ((request, owner_id, token), (owner_id, token)),
            )
        except Exception:
            pass
        return gh.json_response({"idleTimeoutSeconds": RESTORE_IDLE_TIMEOUT_SECONDS, "restored": True})

    async def workspace_restore_status(self, request: Request) -> Response:
        run_id = path_param(request, "id")
        run = await find_run_state(self, run_id)
        if run is None:
            return error_response("运行不存在", 404)
        _uid, denied = await project_run_user(self, request, _project_id(run))
        if denied is not None:
            return denied
        owner, ok = await workspace_owner(self, run)
        if not ok or owner is None:
            return error_response("共享工作区所属运行已不可用", 410)
        owner_id = str(getattr(owner, "id", "") or "")
        try:
            state = await engine_invoke(
                self,
                ("workspace_restore_status", "WorkspaceRestoreStatus"),
                ((owner_id,),),
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(restore_state_wire(state))

    async def workspace_activity(self, request: Request) -> Response:
        run_id = path_param(request, "id")
        run = await find_run_state(self, run_id)
        if run is None:
            return error_response("运行不存在", 404)
        _uid, denied = await project_run_user(self, request, _project_id(run))
        if denied is not None:
            return denied
        owner, ok = await workspace_owner(self, run)
        if not ok or owner is None:
            return error_response("共享工作区所属运行已不可用", 410)
        owner_id = str(getattr(owner, "id", "") or "")
        try:
            await touch_workspace_use(self, owner_id)
        except Exception as exc:
            return error_response(str(exc), 409)
        return gh.json_response({"idleTimeoutSeconds": RESTORE_IDLE_TIMEOUT_SECONDS})


def register_routes(server: Any) -> None:
    from .workspace_preparation import runs_handler

    handler = runs_handler(server)
    server.post("/api/runs/:id/workspace/restore", handler.workspace_restore)
    server.get("/api/runs/:id/workspace/restore", handler.workspace_restore_status)
    server.post("/api/runs/:id/workspace/use", handler.workspace_activity)


__all__ = [
    "RESTORE_IDLE_TIMEOUT_SECONDS",
    "RUNNER_WORKSPACE_GONE_MESSAGE",
    "WorkspaceRestoreMixin",
    "engine_invoke",
    "find_run_header",
    "find_run_state",
    "is_workspace_in_use",
    "prepare_workspace_restore",
    "probe_runner_workspace",
    "project_run_user",
    "register_routes",
    "respond_workspace_error",
    "restore_state_wire",
    "touch_workspace_use",
    "workspace_owner",
    "workspace_owner_access",
]