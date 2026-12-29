"""Runner CLI maintenance status and update endpoint."""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .runs_helpers import path_param, runner_online, runner_supports, subrepo


class RunnerMaintenanceMixin:
    async def runner_maintenance(self, request: Request) -> Any:
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        runners = subrepo(self, "runners")
        runner = None
        if runners is not None:
            runner = await gh.await_maybe(runners.runner(path_param(request, "id").strip()))
        if runner is None:
            return gh.json_response({"error": "执行机器不存在"}, 404)
        if int(getattr(runner, "owner_user_id", 0) or 0) != int(getattr(user, "id", 0) or 0):
            return gh.json_response({"error": "只能更新自己绑定的执行机器"}, 403)
        controls = getattr(self, "runner_controls", None)
        if not runner_online(runner) or controls is None:
            return gh.json_response({"error": "执行机器暂未连接，请稍后重试"}, 503)
        if not runner_supports(
            runner, "runner_supports_cli_settings", "RunnerVersionCLISettings", "0.10.2"
        ):
            return gh.json_response(
                {
                    "error": "网页更新需要 Runner "
                    + _cli_settings_version()
                    + " 或以上版本，请先在执行机器上升级"
                },
                409,
            )
        method = request.method.upper()
        provider = gh.query(request, "provider").strip()
        status_only = gh.query(request, "status") == "1"
        apply = method == "POST"
        if provider != "":
            can_update = False
            for runtime in getattr(runner, "runtimes", None) or []:
                if getattr(runtime, "provider", "") != provider:
                    continue
                if _runtime_supports_cli_update(runtime) or status_only:
                    can_update = True
                    break
            if not can_update:
                return gh.json_response({"error": "请在执行机器上使用该 CLI 原来的安装方式更新"}, 409)

        from hhcortex.domain.models import RunnerMaintenanceRequest, RunnerWorkspaceRequest

        input_obj = RunnerMaintenanceRequest(
            provider=provider, apply=apply, status_only=status_only
        )
        try:
            response = await asyncio.wait_for(
                gh.await_maybe(
                    controls.request_workspace(
                        str(runner.id),
                        RunnerWorkspaceRequest(operation="maintenance", maintenance=input_obj),
                    )
                ),
                timeout=20.0,
            )
        except Exception:
            return gh.json_response({"error": "暂时无法连接 Runner，请稍后重试"}, 503)
        err_text = str(getattr(response, "error", "") or "")
        if err_text != "":
            status = int(getattr(response, "status", 0) or 0)
            if status < 400 or status > 599:
                status = 502
            return gh.json_response({"error": err_text}, status)
        status_code = 202 if apply else 200
        payload = getattr(response, "payload", None)
        if payload is None:
            data = b""
        elif isinstance(payload, (bytes, bytearray)):
            data = bytes(payload)
        elif isinstance(payload, str):
            data = payload.encode("utf-8")
        else:
            data = gh.go_json_marshal(payload).encode("utf-8")
        return Response(
            content=data,
            status_code=status_code,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )


def _cli_settings_version() -> str:
    try:
        from hhcortex.domain import constants

        return str(constants.RunnerVersionCLISettings)
    except Exception:
        return "0.10.2"


def _runtime_supports_cli_update(runtime: Any) -> bool:
    try:
        from hhcortex.domain import runner as runner_mod

        fn = getattr(runner_mod, "runner_runtime_supports_cli_update", None)
        if callable(fn):
            return bool(fn(runtime))
    except Exception:
        pass
    method = getattr(runtime, "supports_cli_update", None)
    if callable(method):
        try:
            return bool(method())
        except Exception:
            return False
    return False


__all__ = ["RunnerMaintenanceMixin"]