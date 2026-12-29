"""Runner account model catalog endpoints."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

from starlette.requests import Request

from . import auth_context as ac
from . import gin_helpers as gh
from .runs_helpers import path_param, runner_online, runner_uses_local_login, subrepo


def cli_model_probe_result(
    *,
    models: list[Any] | None = None,
    source: str = "",
    connected: bool = False,
    error: str = "",
    code: str = "",
) -> dict[str, Any]:
    """Serialize a CLI model probe result with stable field order."""
    out: dict[str, Any] = {"models": models if models is not None else None}
    if source != "":
        out["source"] = source
    if connected:
        out["connected"] = True
    if error != "":
        out["error"] = error
    if code != "":
        out["code"] = code
    return out


def runner_has_separate_login_models(provider: str) -> bool:
    return provider in ("codex", "claude-code")


def _model_id(model: Any) -> str:
    if isinstance(model, dict):
        return str(model.get("id") or "")
    return str(getattr(model, "id", "") or "")


def _model_attr(model: Any, name: str, default: Any = None) -> Any:
    if isinstance(model, dict):
        if name in model:
            return model[name]
        camel = _snake_to_camel(name)
        return model.get(camel, default)
    return getattr(model, name, default)


def _snake_to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(part.capitalize() for part in parts[1:])


def _set_model_attr(model: Any, name: str, value: Any) -> None:
    if isinstance(model, dict):
        model[_snake_to_camel(name)] = value
    else:
        setattr(model, name, value)


def _efforts_in_catalog(model_id: str, catalog: list[Any], runner_login: bool) -> list[str]:
    """Ordered effort options supported by the assistant model catalog."""
    try:
        from hhcortex.domain import user as domain_user

        levels = getattr(domain_user, "ExecutorEffortLevels", {}) or {}
    except Exception:
        levels = {}
    try:
        from .assistant_models import assistant_model_engine

        engine, ident = assistant_model_engine(model_id)
    except Exception:
        engine, _, ident = model_id.partition(":")
    supported = list(levels.get(engine, ["low", "medium", "high"]))
    if engine == "cursor":
        try:
            from hhcortex.runtime import cursor_models

            fn = getattr(cursor_models, "cursor_model_efforts", None)
            if callable(fn):
                supported = list(fn(ident, catalog))
        except Exception:
            pass
    elif engine == "agy":
        try:
            from hhcortex.runtime import agy_models

            efforts = agy_models.agy_model_efforts(ident)
            if efforts is not None:
                supported = list(efforts)
        except Exception:
            pass
    for item in catalog or []:
        if _model_id(item) != ident:
            continue
        configured = _model_attr(item, "reasoning_efforts", None)
        if configured is None:
            configured = _model_attr(item, "discovered_reasoning_efforts", None)
        item_efforts = _model_attr(item, "efforts", None) or {}
        if runner_login and engine == "agy" and item_efforts:
            try:
                from hhcortex.runtime import agy_models

                account_levels = list(agy_models.agy_account_model_efforts(ident) or [])
            except Exception:
                account_levels = []
            supported = [level for level in account_levels if item_efforts.get(level, "") != ""]
            if configured is None:
                return supported
        if configured is None:
            continue
        advertised = list(configured)
        if engine in ("kimi", "dsh"):
            advertised = [
                "none" if level == "off" else "thinking" if level == "on" else level
                for level in advertised
            ]
        return [level for level in supported if level in advertised]
    return supported or ["low", "medium", "high"]


def runner_login_models_with_efforts(provider: str, models: list[Any] | None) -> list[Any]:
    if not models:
        return []
    from .feature_model import ASSISTANT_DEFAULT_MODEL, assistant_valid_engine_model

    kept: list[Any] = []
    for model in models:
        ident = _model_id(model)
        if (
            ident == ASSISTANT_DEFAULT_MODEL
            or ident == provider + ":" + ASSISTANT_DEFAULT_MODEL
            or not assistant_valid_engine_model(ident)
        ):
            continue
        kept.append(model)
    if provider == "agy":
        try:
            from hhcortex.runtime import agy_models

            kept = list(agy_models.fold_agy_account_models(kept))
        except Exception:
            pass
    for model in kept:
        engine, _sep, ident = (provider + ":" + _model_id(model)).partition(":")
        # Ensure assistant_model_engine handles provider:model properly.
        full = engine + ":" + ident
        del full
        levels = list(
            _efforts_in_catalog(provider + ":" + _model_id(model), kept, True)
        )
        configured = _model_attr(model, "reasoning_efforts", None)
        if configured is not None:
            _set_model_attr(model, "reasoning_efforts", levels)
        else:
            _set_model_attr(model, "discovered_reasoning_efforts", levels)
    return kept


def runner_view_for_user(runner: Any, user_id: int) -> Any:
    """Return a copy of ``runner`` with owner-only fields stripped for others."""
    try:
        from hhcortex.domain.runner import public_runner

        view = public_runner(runner)
        if view is runner:
            view = copy.copy(runner)
    except Exception:
        view = copy.copy(runner)
    view = copy.deepcopy(view)
    owner = int(getattr(runner, "owner_user_id", 0) or 0)
    if int(user_id or 0) > 0 and owner == int(user_id):
        login_models = getattr(view, "login_models", None) or {}
        expanded: dict[str, list[Any]] = {}
        for provider, models in login_models.items():
            expanded[str(provider)] = runner_login_models_with_efforts(str(provider), list(models or []))
        view.login_models = expanded
        return view
    view.shared_project_ids = []
    view.login_models = {}
    view.labels = []
    for runtime in getattr(view, "runtimes", None) or []:
        if hasattr(runtime, "binary_path"):
            runtime.binary_path = ""
        if hasattr(runtime, "auth_mode"):
            runtime.auth_mode = "personal"
    return view


async def _runner_model_owner(handler: Any, request: Request) -> tuple[Any, Any]:
    user = await ac.request_user(request, True, handler.server)
    if user is None or int(getattr(user, "id", 0) or 0) <= 0:
        return None, gh.json_response(cli_model_probe_result(error="请先登录后管理账号模型"), 401)
    runners = subrepo(handler, "runners")
    runner = None
    if runners is not None:
        runner = await gh.await_maybe(runners.runner(path_param(request, "id").strip()))
    if runner is None:
        return None, gh.json_response(cli_model_probe_result(error="执行机器不存在"), 404)
    if int(getattr(runner, "owner_user_id", 0) or 0) != int(getattr(user, "id", 0) or 0):
        return None, gh.json_response(
            cli_model_probe_result(error="只能管理自己绑定的执行机器的账号模型"), 403
        )
    return runner, None


def _decode_object(raw: Any) -> dict[str, Any] | None:
    return raw if isinstance(raw, dict) else None


class RunnerModelsMixin:
    async def probe_runner_models(self, request: Request) -> Any:
        headers = {"Cache-Control": "private, no-store"}
        runner, error = await _runner_model_owner(self, request)
        if error is not None:
            error.headers["cache-control"] = "private, no-store"
            return error
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as exc:
            resp = gh.respond(exc)
            resp.headers["cache-control"] = "private, no-store"
            return resp
        body = _decode_object(raw)
        if body is None:
            resp = gh.json_response(
                cli_model_probe_result(error="invalid request body"), 400
            )
            resp.headers["cache-control"] = "private, no-store"
            return resp
        provider = str(body.get("provider") or "").strip()
        use_saved = bool(body.get("useSaved", False))
        if not runner_uses_local_login(runner, provider):
            return gh.json_response(
                cli_model_probe_result(error="请先为该 CLI 启用账号登录"), 409, headers
            )
        saved: list[Any] = []
        if use_saved:
            saved = list((getattr(runner, "login_models", None) or {}).get(provider) or [])
            if provider == "agy":
                stored = None
                users = subrepo(self, "users")
                if users is not None:
                    stored = await gh.await_maybe(users.user(getattr(runner, "owner_user_id", 0)))
                if stored is not None:
                    from .feature_model import assistant_engine_custom_models

                    saved = list(assistant_engine_custom_models(stored, provider) or [])
        status, result = await runner_login_model_catalog(
            request, getattr(self, "runner_controls", None), runner, provider, saved
        )
        return gh.json_response(result, status, headers)

    async def save_runner_login_models(self, request: Request) -> Any:
        runner, error = await _runner_model_owner(self, request)
        if error is not None:
            return error
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        body = _decode_object(raw)
        if body is None:
            return gh.json_response({"error": "invalid request body"}, 400)
        provider = str(body.get("provider") or "").strip()
        models_raw = body.get("models")
        if not runner_has_separate_login_models(provider) or models_raw is None or not isinstance(models_raw, list):
            return gh.json_response({"error": "请提供 Codex 或 Claude Code 的账号模型目录"}, 400)
        if not runner_uses_local_login(runner, provider):
            return gh.json_response({"error": "请先为该 CLI 启用账号登录"}, 409)
        from hhcortex.domain.models import CLIModel

        try:
            cli_models = [
                item if isinstance(item, CLIModel) else CLIModel.from_wire(item)
                for item in models_raw
            ]
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        runners = subrepo(self, "runners")
        try:
            await gh.await_maybe(
                runners.set_runner_login_models(
                    runner.id, runner.owner_user_id, provider, cli_models
                )
            )
        except Exception as exc:
            name = type(exc).__name__
            if name == "RunnerNotFoundError":
                return gh.json_response({"error": "执行机器不存在"}, 404)
            if _is_app_error(exc):
                return gh.respond(exc)
            return gh.json_response({"error": "保存账号模型目录失败"}, 500)
        reloaded = None
        if runners is not None:
            reloaded = await gh.await_maybe(runners.runner(runner.id))
        return gh.json_response(
            runner_view_for_user(reloaded or runner, int(getattr(runner, "owner_user_id", 0) or 0))
        )


async def runner_login_model_catalog(
    request: Any,
    controls: Any,
    runner: Any,
    provider: str,
    saved: list[Any] | None,
) -> tuple[int, dict[str, Any]]:
    models = runner_login_models_with_efforts(provider, saved)
    if models:
        return 200, cli_model_probe_result(models=models, source="saved")
    supports_provider = False
    try:
        provider_fn = None
        for rt in getattr(runner, "runtimes", None) or []:
            if str(getattr(rt, "provider", "") or "").lower() == provider.lower():
                if str(getattr(rt, "status", "") or "") != "disabled":
                    supports_provider = True
                break
        del provider_fn
    except Exception:
        supports_provider = False
    if not runner_online(runner) or not supports_provider or controls is None:
        return 503, cli_model_probe_result(error="执行机器或所选 CLI 当前不可用")
    if not _supports_cli_settings(runner):
        from hhcortex.domain import constants

        return 409, cli_model_probe_result(
            error=f"获取账号模型需要 Runner {constants.RunnerVersionCLISettings} 或以上版本"
        )
    from hhcortex.domain.models import CLIModel, RunnerWorkspaceRequest

    try:
        response = await asyncio.wait_for(
            gh.await_maybe(
                controls.request_workspace(
                    str(runner.id),
                    RunnerWorkspaceRequest(operation="login_models", model_provider=provider),
                )
            ),
            timeout=20.0,
        )
    except Exception:
        return 503, cli_model_probe_result(error="无法连接执行机器，请稍后重试")
    if str(getattr(response, "error", "") or "") != "":
        return 502, cli_model_probe_result(error=str(response.error))
    payload = getattr(response, "payload", None)
    try:
        if isinstance(payload, (bytes, bytearray)):
            raw_models = json.loads(bytes(payload).decode("utf-8"))
        elif isinstance(payload, str):
            raw_models = json.loads(payload)
        elif isinstance(payload, list):
            raw_models = payload
        else:
            raw_models = None
        if not isinstance(raw_models, list):
            raise TypeError("invalid model list")
        parsed = [
            item if isinstance(item, CLIModel) else CLIModel.from_wire(item)
            for item in raw_models
        ]
    except Exception:
        return 502, cli_model_probe_result(error="执行机器返回了无效的模型列表")
    parsed = runner_login_models_with_efforts(provider, parsed)
    if not parsed:
        return 200, cli_model_probe_result(error="账号没有返回可用模型，可以手动添加模型")
    return 200, cli_model_probe_result(models=parsed, source="runner")


def _supports_cli_settings(runner: Any) -> bool:
    try:
        from hhcortex.domain import runner as runner_mod

        return bool(runner_mod.runner_supports_cli_settings(runner))
    except Exception:
        return False


def _is_app_error(exc: BaseException) -> bool:
    return type(exc).__name__ in ("AppError", "DomainError") or hasattr(exc, "kind")


__all__ = [
    "RunnerModelsMixin",
    "cli_model_probe_result",
    "runner_has_separate_login_models",
    "runner_login_model_catalog",
    "runner_login_models_with_efforts",
    "runner_view_for_user",
]