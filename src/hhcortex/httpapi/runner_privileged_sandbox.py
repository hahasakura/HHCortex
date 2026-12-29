"""Privileged Docker sandbox settings endpoints."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request

from . import auth_context as ac
from . import gin_helpers as gh
from .runs_helpers import path_param, subrepo


async def _decode_privileged_sandbox_setting(request: Request) -> tuple[bool, Any]:
    try:
        body = await gh.decode(request, None)
    except gh.HTTPError as exc:
        return False, gh.respond(exc)
    if not isinstance(body, dict) or not isinstance(body.get("allowed"), bool):
        return False, gh.json_response({"error": "allowed 需为布尔值"}, 400)
    return body["allowed"], None


class RunnerPrivilegedSandboxMixin:
    async def platform_runner_privileged_sandbox_set(self, request: Request) -> Any:
        denied = await ac.platform_admin_write(request, self.server)
        if denied is not None:
            return denied
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "只有平台管理员可以执行该操作"}, 403)
        allowed, error = await _decode_privileged_sandbox_setting(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        setter = getattr(runners, "set_platform_runner_privileged_sandbox", None)
        if runners is None or not callable(setter):
            return gh.json_response({"error": "execution is disabled"}, 503)
        try:
            await gh.await_maybe(setter(allowed, int(getattr(user, "id", 0) or 0)))
        except Exception as exc:
            return gh.respond(exc)
        return gh.empty_response(204)

    async def runner_privileged_sandbox_set(self, request: Request) -> Any:
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        origin_error = await ac.require_write_origin(request)
        if origin_error is not None:
            return origin_error
        runners = subrepo(self, "runners")
        runner = None
        if runners is not None:
            runner = await gh.await_maybe(runners.runner(path_param(request, "id").strip()))
        if runner is None:
            return gh.json_response({"error": "执行机器不存在"}, 404)
        owner = int(getattr(runner, "owner_user_id", 0) or 0)
        user_id = int(getattr(user, "id", 0) or 0)
        if owner == 0 or owner != user_id:
            return gh.json_response({"error": "只能设置自己绑定的执行机器"}, 403)
        if not _supports_privileged_sandbox_settings(runner):
            return gh.json_response({"error": "请先升级 Runner 后再配置特权 Docker 沙箱"}, 409)
        allowed, error = await _decode_privileged_sandbox_setting(request)
        if error is not None:
            return error
        setter = getattr(runners, "set_runner_privileged_sandbox", None)
        if not callable(setter):
            return gh.json_response({"error": "execution is disabled"}, 503)
        try:
            await gh.await_maybe(setter(str(getattr(runner, "id", "") or ""), user_id, allowed))
        except Exception as exc:
            if getattr(exc, "__class__", type(exc)).__name__ == "RunnerNotFoundError":
                return gh.json_response({"error": "执行机器不存在"}, 404)
            return gh.respond(exc)
        return gh.empty_response(204)

    async def runner_privileged_sandbox_setting(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        getter = getattr(runners, "runner_privileged_sandbox", None)
        try:
            allowed = await gh.await_maybe(getter(runner)) if callable(getter) else False
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response({"allowed": bool(allowed)}, 200, {"Cache-Control": "no-store"})


def _supports_privileged_sandbox_settings(runner: Any) -> bool:
    try:
        from hhcortex.domain import runner as runner_mod

        fn = getattr(runner_mod, "runner_supports_privileged_sandbox_settings", None)
        if callable(fn):
            return bool(fn(runner))
    except Exception:
        pass
    method = getattr(runner, "supports_privileged_sandbox_settings", None)
    if callable(method):
        return bool(method())
    try:
        from hhcortex.domain import constants
        from hhcortex.domain import runner as runner_mod

        return bool(
            runner_mod.version_at_least(
                getattr(runner, "runner_version", ""), str(constants.RunnerVersionPrivilegedSandbox)
            )
        )
    except Exception:
        return False


__all__ = ["RunnerPrivilegedSandboxMixin"]