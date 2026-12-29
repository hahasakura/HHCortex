"""SOP designer runner model helpers."""

from __future__ import annotations

from typing import Any

from .assistant_models import AssistantModelCatalog


def _option_id(option: Any) -> str:
    return str(option.get("id", "") if isinstance(option, dict) else getattr(option, "id", "") or "")


def _set_option(option: Any, key: str, camel: str, value: Any) -> None:
    if isinstance(option, dict):
        option[camel] = value
    else:
        setattr(option, key, value)


def _get_option(option: Any, key: str, camel: str, default: Any = None) -> Any:
    if isinstance(option, dict):
        return option.get(camel, option.get(key, default))
    return getattr(option, camel, getattr(option, key, default))


def _supports_runner_login(engine: str) -> bool:
    try:
        from .assistant_engines import assistant_supports_runner_login

        return bool(assistant_supports_runner_login(engine))
    except Exception:
        return engine in ("codex", "claude-code", "opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode")


def designer_model_unavailable(option: Any, has_models: bool) -> str:
    configured = bool(_get_option(option, "configured", "configured", False))
    server_missing = bool(_get_option(option, "serverMissing", "serverMissing", False))
    installable = bool(_get_option(option, "serverInstallable", "serverInstallable", False))
    engine = _option_id(option)
    if server_missing and installable and configured:
        return "平台执行环境尚未安装该 CLI，可在 AI 工作台安装，或连接支持账号登录的执行机器。"
    if server_missing and not installable and configured:
        return "平台执行环境未安装该 CLI，请联系管理员或连接支持账号登录的执行机器。"
    if configured and not has_models:
        return "当前凭据未返回具体模型，请测试连接或添加模型。"
    if _supports_runner_login(engine):
        return "当前没有已配置个人模型或可用于此项目的本机账号登录。"
    return "该 CLI 在编排助手中需要个人 API Key 和模型目录。安装 CLI 后仍需配置凭据。"


def _runner_login_catalog(user: Any, project_id: str, engine: str, runner: Any) -> list[Any]:
    fn = getattr(user, "runner_login_models", None)
    if callable(fn):
        try:
            return list(fn(project_id, engine, runner) or [])
        except Exception:
            return []
    return []


async def _call(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    from .assistant_preferences import repo_call

    return await repo_call(handler, names, *args, default=default)


async def add_sop_designer_runner_models(
    handler: Any, ctx: Any, user: Any, project_id: str, catalog: AssistantModelCatalog
) -> None:
    user_id = int(getattr(user, "id", 0) or 0)
    defaults = await _call(
        handler, ("resolve_conversation_runner_defaults", "ResolveConversationRunnerDefaults"), user_id, project_id
    )
    preferred = getattr(getattr(defaults, "runner", None), "id", "") if defaults is not None else ""
    runners_raw = await _call(handler, ("runners", "Runners"), default=[]) or []
    runners: list[Any] = []
    for runner in runners_raw:
        if int(getattr(runner, "owner_user_id", 0) or 0) != user_id:
            continue
        allowed = await _call(
            handler,
            ("can_use_conversation_runner", "CanUseConversationRunner"),
            runner,
            project_id,
            user_id,
            default=False,
        )
        if allowed:
            runners.append(runner)
    if preferred:
        index = next((i for i, r in enumerate(runners) if getattr(r, "id", "") == preferred), -1)
        if index > 0:
            runners[0], runners[index] = runners[index], runners[0]
    for option in catalog.engines:
        engine = _option_id(option)
        has_models = any(m.engine == engine or m.id.startswith(engine + ":") for m in catalog.models)
        configured = bool(_get_option(option, "configured", "configured", False))
        server_missing = bool(_get_option(option, "serverMissing", "serverMissing", False))
        if configured and has_models and not server_missing:
            continue
        reason = designer_model_unavailable(option, has_models)
        _set_option(option, "unavailable_reason", "unavailableReason", reason)
        if _supports_runner_login(engine):
            await _add_runner_option(handler, ctx, user, option, runners, catalog)
        current_reason = str(_get_option(option, "unavailableReason", "unavailableReason", "") or "")
        _set_option(option, "configured", "configured", current_reason == "")


async def _add_runner_option(
    handler: Any, ctx: Any, user: Any, option: Any, runners: list[Any], catalog: AssistantModelCatalog
) -> None:
    engine = _option_id(option)
    for runner in runners:
        uses_login = getattr(runner, "uses_local_login", None)
        if callable(uses_login) and not uses_login(engine):
            continue
        supports_provider = getattr(runner, "supports_provider", None)
        if callable(supports_provider) and not supports_provider(engine):
            continue
        if getattr(runner, "status", "") != "online":
            _set_option(option, "unavailable_reason", "unavailableReason", "本机执行机器离线，请启动 Runner 后刷新模型。")
            continue
        if not getattr(runner, "supports_cli_settings", lambda: True)() or not getattr(
            runner, "supports_conversation_cli", lambda: True
        )():
            _set_option(
                option,
                "unavailable_reason",
                "unavailableReason",
                "本机执行机器版本过旧，请升级 Runner 后刷新模型。",
            )
            continue
        runtimes = getattr(runner, "runtimes", None) or []
        runtime_online = any(
            getattr(item, "provider", "") == engine and getattr(item, "status", "") == "online"
            for item in runtimes
        )
        if not runtime_online:
            _set_option(
                option,
                "unavailable_reason",
                "unavailableReason",
                "执行机器上的所选 CLI 当前不可用，请检查安装与登录。",
            )
            continue
        login_models = getattr(runner, "login_models", None) or {}
        saved = login_models.get(engine, []) if isinstance(login_models, dict) else []
        if engine == "agy":
            try:
                from .feature_model import assistant_engine_custom_models

                saved = assistant_engine_custom_models(user, engine)
            except Exception:
                saved = []
        items = _runner_login_catalog(user, getattr(user, "project_id", ""), engine, runner)
        if not items:
            items = list(saved or [])
        if not items:
            _set_option(
                option,
                "unavailable_reason",
                "unavailableReason",
                "本机账号模型不可用。",
            )
            continue
        catalog.models = [
            m for m in catalog.models if not (m.engine == engine or m.id.startswith(engine + ":"))
        ]
        for item in items:
            ident = str(getattr(item, "id", "") or (item.get("id", "") if isinstance(item, dict) else ""))
            if ident.startswith(engine + ":"):
                ident = ident[len(engine) + 1 :]
            name = str(
                getattr(item, "name", "") or (item.get("name", "") if isinstance(item, dict) else "") or ident
            )
            from .assistant_models import assistant_listed_model

            model = assistant_listed_model(ident, name, "")
            model.engine = engine
            catalog.models.append(model)
        _set_option(
            option,
            "execution_target",
            "executionTarget",
            {"pool": "runner", "runnerId": getattr(runner, "id", "")},
        )
        _set_option(
            option,
            "execution_machine",
            "executionMachine",
            getattr(runner, "name", "") or getattr(runner, "id", ""),
        )
        _set_option(option, "unavailable_reason", "unavailableReason", "")
        return


class AssistantDesignerModelsMixin:
    """Designer model helper mixin."""

    async def add_sop_designer_runner_models(
        self, ctx: Any, user: Any, project_id: str, catalog: AssistantModelCatalog
    ) -> None:
        await add_sop_designer_runner_models(self, ctx, user, project_id, catalog)

    addSOPDesignerRunnerModels = add_sop_designer_runner_models


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "AssistantDesignerModelsMixin",
    "add_sop_designer_runner_models",
    "designer_model_unavailable",
    "register_routes",
]