"""Workspace preparation status and preparation endpoints.

Routes registered here:

* ``GET /api/runs/:id/workspace/preparation``
* ``POST /api/runs/:id/workspace/preparation``

The combined run-domain handler instance is shared on ``server.handlers["runs"]``
and exposes the workspace restore/activity routes registered by
``workspace_restore.py`` as well.
"""

from __future__ import annotations

import contextlib
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .runs_helpers import error_response, path_param, sorted_map
from .server import HandlerBase
from .workspace_restore import (
    WorkspaceRestoreMixin,
    engine_invoke,
    find_run_state,
    is_workspace_in_use,
    project_run_user,
)

PREPARATION_TIMEOUT_SECONDS = 15 * 60
WORKSPACE_BUSY_MESSAGE = "工作区正在使用或保存，稍后自动重试"


async def unwrap_prepared_result(result: Any) -> Any:
    """Unwrap engine (value, err) tuples and raise non-nil errors."""
    if isinstance(result, tuple) and len(result) == 2 and (
        result[1] is None or isinstance(result[1], BaseException)
    ):
        value, err = result
        if err is not None:
            raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        return value
    return result


def _prep_attr(state: Any, name: str, default: Any = "") -> Any:
    if isinstance(state, dict):
        return state.get(name, default)
    return getattr(state, name, default)


def _non_zero(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value not in ("", "0001-01-01T00:00:00Z", "0001-01-01T00:00:00+00:00")
    return getattr(value, "year", 1) > 1


def public_preparation_wire(state: Any) -> dict[str, Any]:
    """PublicWorkspacePreparationStatus wire shape (internal fields stripped)."""
    status = str(_prep_attr(state, "status", "") or "")
    step_name = str(_prep_attr(state, "step_name", _prep_attr(state, "stepName", "")) or "")
    error_text = str(_prep_attr(state, "error", "") or "")
    raw_steps = _prep_attr(state, "steps", None) or []
    steps: list[dict[str, Any]] = []
    for step in raw_steps:
        if not isinstance(step, dict):
            to_wire = getattr(step, "to_wire", None)
            if callable(to_wire):
                step = to_wire()
            else:
                step = {
                    "nodeId": getattr(step, "node_id", ""),
                    "name": getattr(step, "name", ""),
                    "status": getattr(step, "status", ""),
                    "error": getattr(step, "error", ""),
                    "finishedAt": getattr(step, "finished_at", ""),
                }
        out_step: dict[str, Any] = {
            "nodeId": str(step.get("nodeId") or ""),
            "name": str(step.get("name") or ""),
            "status": str(step.get("status") or ""),
        }
        step_error = str(step.get("error") or "")
        if step_error:
            out_step["error"] = step_error
        finished_at = step.get("finishedAt")
        if _non_zero(finished_at):
            out_step["finishedAt"] = finished_at
        steps.append(out_step)
    out: dict[str, Any] = {"status": status}
    if step_name:
        out["stepName"] = step_name
    if error_text:
        out["error"] = error_text
    out["steps"] = steps
    updated_at = _prep_attr(state, "updated_at", _prep_attr(state, "updatedAt", ""))
    if _non_zero(updated_at):
        out["updatedAt"] = updated_at
    return out


def _failed_prep_wire(state: Any, error_text: str) -> dict[str, Any]:
    if state is None:
        state = {"status": "", "steps": []}
    elif isinstance(state, dict):
        state = dict(state)
        state["status"] = "failed"
        state["error"] = error_text
    else:
        state = {
            "status": "failed",
            "step_name": getattr(state, "step_name", ""),
            "error": error_text,
            "steps": getattr(state, "steps", None) or [],
            "updated_at": getattr(state, "updated_at", ""),
        }
    out = public_preparation_wire(state)
    out["status"] = "failed"
    out["error"] = error_text
    return out


async def _workspace_token(handler: Any, request: Request, run_id: str) -> str:
    try:
        method = getattr(getattr(handler, "engine", None), "conversation_workspace_token", None)
        if callable(method):
            for args in ((request, run_id), (request,), (run_id,)):
                try:
                    value = await gh.await_maybe(method(*args))
                except TypeError:
                    continue
                if value:
                    return str(value)
    except Exception:
        return ""
    state = getattr(request, "state", None)
    tokens = getattr(state, "conversation_workspace_tokens", None) if state is not None else None
    if isinstance(tokens, dict):
        return str(tokens.get(run_id) or "")
    attr = getattr(state, "conversation_workspace_token", "") if state is not None else ""
    return str(attr or "")


async def with_prepared_workspace(handler: Any, request: Request, run_id: str) -> Any:
    """Acquire a workspace lease, prepare it and ensure readiness."""
    from hhcortex.engine.conversation_workspace import with_conversation_workspace_token

    token = await _workspace_token(handler, request, run_id)
    owned_token = False
    if token == "":
        token = await engine_invoke(
            handler,
            ("begin_conversation_workspace_use", "BeginConversationWorkspaceUse"),
            ((run_id,),),
        )
        owned_token = True
    ctx = with_conversation_workspace_token(request, str(token or ""), run_id)
    try:
        await unwrap_prepared_result(
            await engine_invoke(
                handler,
                ("prepare_conversation_workspace", "PrepareConversationWorkspace"),
                ((ctx, run_id, str(token or "")), (run_id, str(token or ""))),
            )
        )
        return await unwrap_prepared_result(
            await engine_invoke(
                handler,
                ("ensure_workspace_ready", "EnsureWorkspaceReady"),
                ((ctx, run_id), (run_id,)),
            )
        )
    finally:
        if owned_token:
            with contextlib.suppress(Exception):
                await engine_invoke(
                    handler,
                    ("end_conversation_workspace_use", "EndConversationWorkspaceUse"),
                    ((ctx, run_id, str(token or "")), (run_id, str(token or ""))),
                )


async def prepare_workspace_for_run(handler: Any, request: Request, run_id: str, launch: Any) -> Any:
    """Prepare a workspace for callers supplying a launch callback.

    Prepares the conversation workspace before the run-row writer transaction
    (shell progress events update the run and must not nest inside that lock)
    and then awaits ``launch()`` while holding the lease.
    """
    from hhcortex.engine.conversation_workspace import with_conversation_workspace_token

    token = await _workspace_token(handler, request, run_id)
    owned_token = False
    if token == "":
        token = await engine_invoke(
            handler,
            ("begin_conversation_workspace_use", "BeginConversationWorkspaceUse"),
            ((run_id,),),
        )
        owned_token = True
    token_text = str(token or "")
    ctx = with_conversation_workspace_token(request, token_text, run_id)
    try:
        await unwrap_prepared_result(
            await engine_invoke(
                handler,
                ("prepare_conversation_workspace", "PrepareConversationWorkspace"),
                ((ctx, run_id, token_text), (run_id, token_text)),
            )
        )
        await unwrap_prepared_result(
            await engine_invoke(
                handler,
                ("ensure_workspace_ready", "EnsureWorkspaceReady"),
                ((ctx, run_id), (run_id,)),
            )
        )
        return await gh.await_maybe(launch())
    finally:
        if owned_token:
            with contextlib.suppress(Exception):
                await engine_invoke(
                    handler,
                    ("end_conversation_workspace_use", "EndConversationWorkspaceUse"),
                    ((ctx, run_id, token_text), (run_id, token_text)),
                )


class WorkspacePreparationMixin:
    async def workspace_preparation(self, request: Request) -> Response:
        run_id = path_param(request, "id")
        run = await find_run_state(self, run_id)
        if run is None:
            return error_response("运行不存在", 404)
        if request.method.upper() == "GET":
            ctx = getattr(run, "execution_context", None)
            project_id = str(getattr(ctx, "project_id", "") or "")
            _uid, denied = await project_run_user(self, request, project_id)
            if denied is not None:
                return denied
            try:
                state = await unwrap_prepared_result(
                    await engine_invoke(
                        self,
                        ("workspace_preparation_status", "WorkspacePreparationStatus"),
                        ((request, run_id), (run_id,)),
                    )
                )
            except Exception as exc:
                body = sorted_map({"status": "unprepared", "error": str(exc), "steps": []})
                return gh.json_response(body, 409)
            return gh.json_response(public_preparation_wire(state))
        # POST requires edit access (workspaceEditActor -> workspaceEditAccess).
        actor = getattr(self, "workspace_edit_actor", None)
        if callable(actor):
            _run, _user, denied = await gh.await_maybe(actor(request))
            if denied is not None:
                return denied
        try:
            state = await with_prepared_workspace(self, request, run_id)
        except Exception as exc:
            if is_workspace_in_use(exc):
                body = sorted_map(
                    {
                        "status": "busy",
                        "code": "workspace_busy",
                        "retryAfterMs": 2000,
                        "error": WORKSPACE_BUSY_MESSAGE,
                        "steps": [],
                    }
                )
                return gh.json_response(body, 409, {"Retry-After": "2"})
            current = None
            with contextlib.suppress(Exception):
                current = await unwrap_prepared_result(
                    await engine_invoke(
                        self,
                        ("workspace_preparation_status", "WorkspacePreparationStatus"),
                        ((request, run_id), (run_id,)),
                    )
                )
            return gh.json_response(_failed_prep_wire(current, str(exc)), 409)
        return gh.json_response(public_preparation_wire(state))


class RunsHandlers(WorkspacePreparationMixin, WorkspaceRestoreMixin, HandlerBase):
    """Shared run-domain handler covering owned workspace preparation/restore routes."""


def runs_handler(server: Any) -> RunsHandlers:
    handler = server.handlers.get("runs")
    if handler is None:
        handler = getattr(server, "runs", None)
    if handler is None or not callable(getattr(handler, "workspace_preparation", None)):
        handler = RunsHandlers(server)
    server.handlers["runs"] = handler
    server.runs = handler
    return handler


def register_routes(server: Any) -> None:
    handler = runs_handler(server)
    server.get("/api/runs/:id/workspace/preparation", handler.workspace_preparation)
    server.post("/api/runs/:id/workspace/preparation", handler.workspace_preparation)


__all__ = [
    "PREPARATION_TIMEOUT_SECONDS",
    "RunsHandlers",
    "WorkspacePreparationMixin",
    "prepare_workspace_for_run",
    "public_preparation_wire",
    "register_routes",
    "runs_handler",
    "unwrap_prepared_result",
    "with_prepared_workspace",
]