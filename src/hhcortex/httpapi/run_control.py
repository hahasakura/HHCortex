"""Run control state endpoint."""

from __future__ import annotations

import dataclasses
from typing import Any

from starlette.requests import Request

from . import gin_helpers as gh
from .run_access import RunAccessMixin
from .runs_helpers import path_param, run_historical_group, run_is_workspace, sorted_map, subrepo


@dataclasses.dataclass
class AssistantControlScope:
    run_id: str = ""
    session_id: str = ""
    generation_id: str = ""
    message_index: int = 0

    @property
    def runId(self) -> str:
        return self.run_id

    @property
    def sessionId(self) -> str:
        return self.session_id

    @property
    def generationId(self) -> str:
        return self.generation_id

    @property
    def messageIndex(self) -> int:
        return self.message_index


def assistant_control_scope_from(ctx: Any) -> AssistantControlScope:
    if ctx is None:
        return AssistantControlScope()
    if isinstance(ctx, AssistantControlScope):
        return ctx
    if isinstance(ctx, dict):
        candidate = ctx.get("assistantControlScope") or ctx.get("assistant_control_scope")
        if isinstance(candidate, AssistantControlScope):
            return candidate
        if isinstance(candidate, dict):
            return AssistantControlScope(
                run_id=str(candidate.get("runId") or candidate.get("run_id") or ""),
                session_id=str(candidate.get("sessionId") or candidate.get("session_id") or ""),
                generation_id=str(candidate.get("generationId") or candidate.get("generation_id") or ""),
                message_index=int(candidate.get("messageIndex") or candidate.get("message_index") or 0),
            )
        return AssistantControlScope()
    candidate = getattr(ctx, "assistant_control_scope", None) or getattr(ctx, "control_scope", None)
    if isinstance(candidate, dict):
        return assistant_control_scope_from({"assistantControlScope": candidate})
    if isinstance(candidate, AssistantControlScope):
        return candidate
    return AssistantControlScope()


def run_control_payload(run: Any) -> dict[str, Any]:
    mode, reason = "sop", ""
    actions: list[str] = []
    if run_is_workspace(run):
        mode = "workspace"
        reason = "对话工作区按需使用，不执行 LOOP 节点"
    elif run_historical_group(run):
        reason = "历史角色协作记录，没有可继续的 LOOP 节点"
    else:
        nodes = getattr(run, "nodes", None) or {}
        nodes_iter = nodes.values() if isinstance(nodes, dict) else nodes
        for node in nodes_iter:
            if node is not None and getattr(node, "status", "") == "waiting_approval":
                actions.extend(["runs_approve", "runs_reject"])
                reason = "有节点等待人工审批"
                break
        if getattr(run, "pause_requested", False):
            actions.append("runs_resume")
            reason = "LOOP 已暂停"
    snapshot = getattr(run, "workflow_snapshot", None)
    execution_ctx = getattr(run, "execution_context", None)
    return sorted_map(
        {
            "runId": getattr(run, "id", ""),
            "projectId": getattr(execution_ctx, "project_id", "") if execution_ctx is not None else "",
            "mode": mode,
            "status": getattr(run, "status", ""),
            "pauseRequested": bool(getattr(run, "pause_requested", False)),
            "waitingReason": reason,
            "allowedActions": actions,
            "acceptance": getattr(snapshot, "group_completion", None) if snapshot is not None else None,
            "notice": "节点执行完成不等于测试通过或用户验收；以实际记录为准",
        }
    )


class RunControlMixin(RunAccessMixin):
    async def run_control(self, request: Request) -> Any:
        runs = subrepo(self, "runs")
        run = await gh.await_maybe(runs.run_state(path_param(request, "id"))) if runs is not None else None
        if run is None:
            return gh.json_response({"error": "任务不存在"}, 404)
        execution_ctx = getattr(run, "execution_context", None)
        _user_id, denied = await self.project_run_user(
            request, getattr(execution_ctx, "project_id", "") if execution_ctx is not None else ""
        )
        if denied is not None:
            return denied
        return gh.json_response(run_control_payload(run))

    async def reject_non_sop_control(self, request: Request, run_id: str) -> Any:
        """Returns a 409 Response when an id belongs to a non-SOP run, else None."""
        runs = subrepo(self, "runs")
        run = await gh.await_maybe(runs.run_state(run_id)) if runs is not None else None
        if run is None or (not run_is_workspace(run) and not run_historical_group(run)):
            return None
        execution_ctx = getattr(run, "execution_context", None)
        _user_id, denied = await self.project_run_user(
            request, getattr(execution_ctx, "project_id", "") if execution_ctx is not None else ""
        )
        if denied is not None:
            return denied
        return gh.json_response(
            {
                "code": "NON_SOP_RUN",
                "error": "该记录不执行 LOOP 节点，请使用普通对话工作区或新建 LOOP 运行",
                "control": run_control_payload(run),
            },
            409,
        )


def register_routes(server: Any) -> None:
    from .runs import runs_handler

    handler = runs_handler(server)
    server.get("/api/runs/:id/control", handler.run_control)


__all__ = [
    "AssistantControlScope",
    "RunControlMixin",
    "assistant_control_scope_from",
    "register_routes",
    "run_control_payload",
]