"""Runner CLI runtime connectivity test endpoint."""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.requests import Request

from . import auth_context as ac
from . import gin_helpers as gh
from .feature_model import (
    ASSISTANT_ENGINE_CODEBUDDY,
    assistant_cli_engines,
    assistant_engine_credential,
    assistant_engine_missing_key,
)
from .runs_helpers import (
    runner_online,
    runner_supports,
    runner_supports_provider,
    runner_uses_local_login,
    subrepo,
)

RUNNER_RUNTIME_TEST_TIMEOUT = 30.0


async def _decode_object(request: Request) -> dict[str, Any] | None:
    raw = await gh.decode(request)
    return raw if isinstance(raw, dict) else None


def _assistant_of(handler: Any) -> Any:
    assistant = getattr(handler, "assistant", None)
    if assistant is not None:
        return assistant
    server = getattr(handler, "server", None)
    if server is None:
        return None
    handlers = getattr(server, "handlers", None) or {}
    if isinstance(handlers, dict) and handlers.get("assistant") is not None:
        return handlers["assistant"]
    return getattr(server, "assistant", None)


async def _test_runner_cli(
    handler: Any, runner_id: str, provider: str, runner_login: bool, user: Any
) -> None:
    target = _assistant_of(handler)
    for name in ("test_runner_cli", "testRunnerCLI"):
        method = getattr(target, name, None)
        if callable(method):
            await gh.await_maybe(method(runner_id, provider, runner_login, user))
            return
    try:
        from hhcortex.httpapi import assistant as assistant_module

        fn = getattr(assistant_module, "test_runner_cli", None)
        if callable(fn):
            await gh.await_maybe(fn(handler.server, runner_id, provider, runner_login, user))
            return
    except Exception:
        pass
    raise RuntimeError("testRunnerCLI is not available")


class RunnerRuntimeCheckMixin:
    async def runner_runtime_test(self, request: Request) -> Any:
        current = await ac.request_user(request, True, self.server)
        if current is None:
            return gh.json_response({"error": "请先登录后测试执行机器"}, 401)
        try:
            body = await _decode_object(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if body is None:
            return gh.json_response({"error": "invalid request body"}, 400)
        runner_id = str(body.get("runnerId") or "").strip()
        provider = str(body.get("provider") or "").strip()
        if provider != ASSISTANT_ENGINE_CODEBUDDY and provider not in assistant_cli_engines():
            return gh.json_response({"error": "不支持的 CLI"}, 400)
        runners = subrepo(self, "runners")
        runner = None
        if runners is not None:
            runner = await gh.await_maybe(runners.runner(runner_id))
        if runner is None:
            return gh.json_response({"error": "执行机器不存在"}, 404)
        if int(getattr(runner, "owner_user_id", 0) or 0) != int(getattr(current, "id", 0) or 0):
            return gh.json_response({"error": "只能测试自己绑定的执行机器"}, 403)
        if not runner_online(runner):
            return gh.json_response({"error": "执行机器离线，请启动 Runner 后重试"}, 409)
        if not runner_supports(
            runner, "runner_supports_cli_settings", "RunnerVersionCLISettings", "0.10.2"
        ):
            from hhcortex.domain import constants

            return gh.json_response(
                {"error": f"执行机器需升级至 {constants.RunnerVersionCLISettings} 才能测试 CLI"}, 409
            )
        if not runner_supports_provider(runner, provider):
            return gh.json_response({"error": "该 CLI 未安装或已停用"}, 409)
        users = subrepo(self, "users")
        user = None
        if users is not None:
            user = await gh.await_maybe(users.user(int(getattr(current, "id", 0) or 0)))
        if user is None:
            return gh.json_response({"error": "请先登录后测试执行机器"}, 401)
        runner_login = runner_uses_local_login(runner, provider)
        key = assistant_engine_credential(user, provider)
        if key == "" and not runner_login:
            return gh.json_response({"error": assistant_engine_missing_key(provider)}, 400)
        try:
            await asyncio.wait_for(
                _test_runner_cli(self, str(runner.id), provider, runner_login, user),
                timeout=RUNNER_RUNTIME_TEST_TIMEOUT,
            )
        except Exception as exc:
            status, message = _generation_failure(exc, request)
            if status == 504:
                message = "CLI 测试超时，请检查执行机器和模型服务的连接"
            elif "执行机器未安装 CLI" in str(exc):
                message = "执行机器未安装该 CLI"
            elif _failure_generic(exc, request):
                message = "CLI 测试失败，请检查执行机器上的 CLI、认证和模型服务配置"
            return gh.json_response({"error": message}, status)
        return gh.json_response({"ok": True}, 200)


def _generation_failure(err: BaseException, request: Request) -> tuple[int, str]:
    try:
        from .assistant_failure import assistant_generation_failure

        return assistant_generation_failure(err, request, "deadline" if isinstance(err, TimeoutError) else "")
    except Exception:
        return 502, "CLI 测试失败，请检查执行机器上的 CLI、认证和模型服务配置"


def _failure_generic(err: BaseException, request: Request) -> bool:
    try:
        from .assistant_failure import (
            assistant_failure_generic,
            classify_assistant_failure,
        )

        failure = classify_assistant_failure(err, request)
        code = getattr(failure, "code", None)
        if code is None and isinstance(failure, dict):
            code = failure.get("code")
        return bool(assistant_failure_generic(str(code or "")))
    except Exception:
        return False


__all__ = ["RunnerRuntimeCheckMixin"]