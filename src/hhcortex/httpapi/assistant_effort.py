"""Assistant model reasoning effort validation."""

from __future__ import annotations

from typing import Any

from .assistant_models import assistant_model_efforts_in, assistant_model_engine


def assistant_model_efforts(ctx: Any, user: Any, model: str) -> list[str]:
    engine, _ident = assistant_model_engine(model)
    if engine in ("codebuddy", "cursor"):
        return assistant_model_efforts_in(model, _custom_models(user, engine))
    base_url = _engine_base_url(user, engine)
    if engine == "kimi" and base_url:
        return []
    catalog = _discovered_models(ctx, user, engine)
    return assistant_model_efforts_for_base_url(model, catalog, base_url)


def _custom_models(user: Any, engine: str) -> list[Any]:
    try:
        from .assistant_models import assistant_engine_custom_models

        return assistant_engine_custom_models(user, engine)
    except Exception:
        return []


def _engine_base_url(user: Any, engine: str) -> str:
    creds = getattr(user, "agent_cli_credentials", None) or getattr(user, "AgentCLICredentials", None) or {}
    if isinstance(creds, dict):
        item = creds.get(engine)
    else:
        item = getattr(creds, engine, None)
    if isinstance(item, dict):
        return str(item.get("base_url", item.get("baseUrl", "")) or "")
    return str(getattr(item, "base_url", getattr(item, "baseUrl", "")) or "")


def _discovered_models(ctx: Any, user: Any, engine: str) -> list[Any]:
    try:
        from .assistant_models import assistant_discovered_models_for

        result = assistant_discovered_models_for(ctx, user, engine)
        return list(getattr(result, "models", []) or [])
    except Exception:
        return []


def assistant_model_efforts_for_base_url(model: str, catalog: list[Any], base_url: str) -> list[str]:
    engine, ident = assistant_model_engine(model)
    if base_url and engine == "kimi":
        return []
    if engine == "dsh":
        try:
            from hhcortex.runtime import agentcli as rt_agentcli

            levels = rt_agentcli.dsh_gateway_model_efforts(base_url, ident)
        except Exception:
            levels = None
        if levels is not None:
            for item in catalog or []:
                if _model_id(item) != ident:
                    continue
                allowed = _reasoning_efforts(item)
                if allowed is None:
                    allowed = getattr(item, "discovered_reasoning_efforts", None)
                if allowed is not None:
                    return [level for level in levels if level in allowed]
            return list(levels)
    return assistant_model_efforts_in(model, catalog)


def _model_id(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("id", "") or "")
    return str(getattr(item, "id", "") or "")


def _reasoning_efforts(item: Any) -> list[str] | None:
    if isinstance(item, dict):
        value = item.get("reasoning_efforts", item.get("reasoningEfforts"))
    else:
        value = getattr(item, "reasoning_efforts", getattr(item, "reasoningEfforts", None))
    if value is None:
        return None
    return list(value)


def validate_assistant_model_effort(model: str, effort: str, efforts: list[str]) -> None:
    if effort in efforts:
        return
    if not efforts:
        raise ValueError(f"模型 {model} 仅支持默认思考强度")
    joined = "、".join(efforts)
    raise ValueError(f"模型 {model} 不支持思考强度 {_go_quote(effort)}，可选：默认、{joined}")


def _go_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def validate_assistant_effort(ctx: Any, user: Any, model: str, effort: str) -> None:
    if effort == "":
        return
    validate_assistant_model_effort(model, effort, assistant_model_efforts(ctx, user, model))


def assistant_cursor_catalog(user: Any) -> list[Any]:
    creds = getattr(user, "agent_cli_credentials", None) or getattr(user, "AgentCLICredentials", None) or {}
    item = creds.get("cursor") if isinstance(creds, dict) else getattr(creds, "cursor", None)
    if isinstance(item, dict):
        return list(item.get("models", []) or [])
    return list(getattr(item, "models", []) or [])


class AssistantEffortMixin:
    async def resolve_assistant_turn_model(self, ctx: Any, user: Any, model: str, effort: str, runner: Any) -> str:
        engine, _ident = assistant_model_engine(model)
        runner_id = str(getattr(runner, "id", "") or "")
        if runner_id and _runner_separate_login(engine):
            if effort == "":
                return model
            login_models = getattr(runner, "login_models", None) or {}
            if isinstance(login_models, dict):
                catalog = login_models.get(engine) or []
            else:
                catalog = getattr(login_models, engine, [])
            validate_assistant_model_effort(model, effort, assistant_model_efforts_in(model, catalog))
            return model
        if not runner_id or engine != "antigravity":
            validate_assistant_effort(ctx, user, model, effort)
            return model
        if effort == "":
            return model
        validate_assistant_effort(ctx, user, model, effort)
        return model


def _runner_separate_login(engine: str) -> bool:
    return engine in ("claude", "claude-code", "codex", "cursor", "kimi", "dsh")


def register_routes(server: Any) -> None:
    """No HTTP routes owned by this module; kept for domain registry compatibility."""


__all__ = [
    "AssistantEffortMixin",
    "assistant_cursor_catalog",
    "assistant_model_efforts",
    "assistant_model_efforts_for_base_url",
    "register_routes",
    "validate_assistant_effort",
    "validate_assistant_model_effort",
]