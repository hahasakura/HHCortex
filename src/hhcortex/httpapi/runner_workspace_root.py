"""Runner workspace root settings endpoint."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from starlette.requests import Request

from . import auth_context as ac
from . import gin_helpers as gh
from .runs_helpers import path_param, runner_supports, subrepo


def _workspace_error_status(status: int) -> int:
    if status < 400 or status > 599:
        return 400
    return status


def _is_abs_path(path: str) -> bool:
    if not path:
        return False
    if path.startswith("/"):
        return True
    return os.path.isabs(path)


class RunnerWorkspaceRootMixin:
    async def runner_workspace_root(self, request: Request) -> Any:
        headers = {"Cache-Control": "no-store"}
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401, headers)
        runners = subrepo(self, "runners")
        runner = None
        if runners is not None:
            runner = await gh.await_maybe(runners.runner(path_param(request, "id").strip()))
        if runner is None:
            return gh.json_response({"error": "执行机器不存在"}, 404, headers)
        owner = int(getattr(runner, "owner_user_id", 0) or 0)
        user_id = int(getattr(user, "id", 0) or 0)
        if owner == 0 or owner != user_id:
            return gh.json_response({"error": "只能管理自己绑定的执行机器的工作区根目录"}, 403, headers)
        if not runner_supports(
            runner,
            "runner_supports_workspace_root_settings",
            "RunnerVersionWorkspaceRootSettings",
            "0.13.3",
        ):
            return gh.json_response(
                {
                    "error": "在线设置工作区根目录需要 Runner "
                    + _workspace_root_version()
                    + " 或更新版本",
                    "code": "runner_workspace_root_upgrade_required",
                },
                409,
                headers,
            )
        controls = getattr(self, "runner_controls", None)
        if str(getattr(runner, "status", "") or "") != "online" or controls is None:
            return gh.json_response({"error": "执行机器暂未连接，请稍后重试"}, 503, headers)

        from hhcortex.domain.models import RunnerWorkspaceRequest, RunnerWorkspaceRootSettings

        request_obj = RunnerWorkspaceRequest(
            operation="workspace_root_settings",
            workspace_root_owner_id=user_id,
        )
        if request.method.upper() == "PUT":
            try:
                body = await gh.decode(request, None)
            except gh.HTTPError as exc:
                return gh.respond(exc)
            if not isinstance(body, dict):
                return gh.json_response({"error": "invalid body"}, 400, headers)
            request_obj.workspace_root_settings = RunnerWorkspaceRootSettings.from_wire(body)

        try:
            response = await asyncio.wait_for(
                gh.await_maybe(controls.request_workspace(str(runner.id), request_obj)),
                timeout=15.0,
            )
        except TimeoutError:
            return gh.json_response({"error": "执行机器处理工作区根目录设置超时"}, 504, headers)
        except Exception:
            return gh.json_response({"error": "暂时无法连接执行机器，请稍后重试"}, 503, headers)
        err_text = str(getattr(response, "error", "") or "")
        if err_text != "":
            status = _workspace_error_status(int(getattr(response, "status", 0) or 0))
            return gh.json_response({"error": err_text}, status, headers)
        payload = getattr(response, "payload", None)
        parsed: Any = None
        if isinstance(payload, (bytes, bytearray)):
            try:
                parsed = json.loads(bytes(payload).decode("utf-8"))
            except Exception:
                parsed = None
        elif isinstance(payload, str):
            try:
                parsed = json.loads(payload)
            except Exception:
                parsed = None
        elif isinstance(payload, dict):
            parsed = payload
        path = ""
        if isinstance(parsed, dict):
            path = str(parsed.get("path") or "")
        if (
            int(getattr(response, "status", 0) or 0) != 200
            or parsed is None
            or not _is_abs_path(path)
        ):
            return gh.json_response({"error": "执行机器返回了无效的工作区根目录"}, 502, headers)
        return gh.json_response({"path": path}, 200, headers)


def _workspace_root_version() -> str:
    try:
        from hhcortex.domain import constants

        return str(constants.RunnerVersionWorkspaceRootSettings)
    except Exception:
        return "0.13.3"


__all__ = ["RunnerWorkspaceRootMixin"]