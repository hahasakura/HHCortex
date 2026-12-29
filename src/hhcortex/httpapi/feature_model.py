"""Assistant CLI model normalization and feature default resolution."""

from __future__ import annotations

import os
from typing import Any

ASSISTANT_ENGINE_CODEBUDDY = "codebuddy"
ASSISTANT_ENGINE_CODEX = "codex"
ASSISTANT_ENGINE_CLAUDE = "claude-code"
ASSISTANT_DEFAULT_MODEL = "default"

FEATURE_MODEL_ERROR = "请选择有效的 CLI 模型"
FEATURE_CREDENTIALS_ERROR = "请先在个人配置中配置至少一个 CLI 的凭据"

_AGENT_CLI_LABELS = {
    "opencode": "OpenCode",
    "cursor": "Cursor CLI",
    "agy": "Antigravity",
    "kimi": "Kimi Code",
    "pi": "Pi",
    "dsh": "DeepSeek Harness",
    "zcode": "ZCode",
}

_BUILTIN_FIRST_MODELS = {
    "codex": ("gpt-6.1-sol", "GPT-6.1 Sol"),
    "claude-code": ("claude-fable-5-1", "Claude Fable 5.1"),
    "kimi": ("k3.1-pro", "K3.1 Pro"),
    "dsh": ("deepseek-flash", "DeepSeek V4.1 Flash"),
    "zcode": ("glm-5.3", "GLM-5.3"),
}


def _make_error(message: str) -> Exception:
    try:
        from hhcortex.domain.user import DomainError

        return DomainError(message)
    except Exception:
        return ValueError(message)


def _agent_cli_kinds() -> list[str]:
    try:
        from hhcortex.domain.user import AgentCLIExecutorKinds

        return list(AgentCLIExecutorKinds)
    except Exception:
        return list(_AGENT_CLI_LABELS.keys())


def assistant_cli_engines() -> list[str]:
    return [ASSISTANT_ENGINE_CODEX, ASSISTANT_ENGINE_CLAUDE, *_agent_cli_kinds()]


def assistant_model_engine(model_id: str) -> tuple[str, str]:
    value = (model_id or "").strip()
    prefix = ASSISTANT_ENGINE_CODEBUDDY + ":"
    if value.startswith(prefix):
        return ASSISTANT_ENGINE_CODEBUDDY, value[len(prefix):].strip()
    for engine in assistant_cli_engines():
        prefix = engine + ":"
        if value.startswith(prefix):
            return engine, value[len(prefix):].strip()
    return ASSISTANT_ENGINE_CODEBUDDY, value


def assistant_model_has_engine_prefix(model_id: str) -> bool:
    value = (model_id or "").strip()
    for engine in [ASSISTANT_ENGINE_CODEBUDDY, *assistant_cli_engines()]:
        if value.startswith(engine + ":"):
            return True
    return False


def assistant_valid_engine_model(model: str) -> bool:
    if model == "" or len(model.encode("utf-8")) > 128 or model.startswith("-"):
        return False
    for ch in model:
        code = ord(ch)
        if code <= 0x20 or code == 0x7F or ch in "\"'`\\":
            return False
    return True


def assistant_engine_label(engine: str) -> str:
    if engine == ASSISTANT_ENGINE_CODEX:
        return "Codex"
    if engine == ASSISTANT_ENGINE_CLAUDE:
        return "Claude Code"
    if engine in (ASSISTANT_ENGINE_CODEBUDDY, ""):
        return "CodeBuddy"
    return _AGENT_CLI_LABELS.get(engine, engine)


def _cred_attr(credential: Any, name: str, default: Any = None) -> Any:
    if credential is None:
        return default
    if isinstance(credential, dict):
        return credential.get(name, default)
    return getattr(credential, name, default)


def assistant_engine_credential(user: Any, engine: str) -> tuple[str, str]:
    if engine == ASSISTANT_ENGINE_CODEX:
        return (
            (getattr(user, "codex_api_key", "") or "").strip(),
            (getattr(user, "codex_base_url", "") or "").strip(),
        )
    if engine == ASSISTANT_ENGINE_CLAUDE:
        return (
            (getattr(user, "claude_code_api_key", "") or "").strip(),
            (getattr(user, "claude_code_base_url", "") or "").strip(),
        )
    if engine == ASSISTANT_ENGINE_CODEBUDDY:
        return (
            (getattr(user, "code_buddy_api_key", "") or "").strip(),
            (getattr(user, "code_buddy_base_url", "") or "").strip(),
        )
    credentials = getattr(user, "agent_cli_credentials", None) or {}
    cred = credentials.get(engine) if isinstance(credentials, dict) else None
    api_key = (_cred_attr(cred, "api_key", "") or "").strip()
    base_url = ""
    if engine in _agent_cli_kinds() and engine != "cursor":
        base_url = (_cred_attr(cred, "base_url", "") or "").strip()
    return api_key, base_url


def assistant_engine_credential_field(engine: str) -> str:
    if engine == ASSISTANT_ENGINE_CODEBUDDY:
        return "codeBuddyApiKey"
    if engine == ASSISTANT_ENGINE_CODEX:
        return "codexApiKey"
    if engine == ASSISTANT_ENGINE_CLAUDE:
        return "claudeCodeApiKey"
    return "agentCli." + engine


def assistant_engine_options(user: Any, sponsored: bool = False) -> list[dict[str, Any]]:
    engines = [ASSISTANT_ENGINE_CODEBUDDY, *assistant_cli_engines()]
    out: list[dict[str, Any]] = []
    for engine in engines:
        key, _base = assistant_engine_credential(user, engine)
        out.append(
            {
                "id": engine,
                "name": assistant_engine_label(engine),
                "configured": key != "" or (engine == ASSISTANT_ENGINE_CODEBUDDY and bool(sponsored)),
                "personal": key != "",
                "credential": assistant_engine_credential_field(engine),
            }
        )
    return out


def assistant_engine_missing_key(engine: str) -> str:
    label = assistant_engine_label(engine)
    return f"请先在个人配置中配置 {label} API Key 后再使用 {label} 模型"


def code_buddy_is_default_model(model_id: str) -> bool:
    return model_id == ASSISTANT_DEFAULT_MODEL or model_id == "default-model"


def assistant_fixed_catalog() -> dict[str, Any]:
    default_id = os.environ.get("AGENTFLOW_ASSISTANT_MODEL", "").strip()
    if default_id == "":
        default_id = ASSISTANT_DEFAULT_MODEL
    default_name = default_id
    if default_id == ASSISTANT_DEFAULT_MODEL:
        default_name = "CLI 默认模型"
    models: list[dict[str, Any]] = [{"id": default_id, "name": default_name}]
    seen = {default_id}
    for raw in os.environ.get("AGENTFLOW_ASSISTANT_MODELS", "").split(","):
        item = raw.strip()
        if item != "" and item not in seen:
            models.append({"id": item, "name": item})
            seen.add(item)
    return {"default": default_id, "models": models}


def assistant_engine_custom_models(user: Any, engine: str) -> list[Any]:
    if engine == ASSISTANT_ENGINE_CODEBUDDY:
        return list(getattr(user, "code_buddy_models", None) or [])
    if engine == ASSISTANT_ENGINE_CODEX:
        return list(getattr(user, "codex_models", None) or [])
    if engine == ASSISTANT_ENGINE_CLAUDE:
        return list(getattr(user, "claude_code_models", None) or [])
    credentials = getattr(user, "agent_cli_credentials", None) or {}
    cred = credentials.get(engine) if isinstance(credentials, dict) else None
    models = _cred_attr(cred, "models", None) or []
    return list(models)


def _model_field(model: Any, name: str, default: Any = None) -> Any:
    if isinstance(model, dict):
        return model.get(name, default)
    return getattr(model, name, default)


def assistant_saved_models(user: Any, engine: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for model in assistant_engine_custom_models(user, engine):
        model_id = _model_field(model, "id", "") or ""
        if model_id != ASSISTANT_DEFAULT_MODEL and assistant_valid_engine_model(model_id):
            out.append(
                {
                    "id": model_id,
                    "name": _model_field(model, "name", "") or "",
                    "efforts": list(_model_field(model, "efforts", None) or []),
                    "defaultEffort": _model_field(model, "default_effort", "") or "",
                    "reasoningEfforts": list(_model_field(model, "reasoning_efforts", None) or []),
                    "discoveredReasoningEfforts": list(
                        _model_field(model, "discovered_reasoning_efforts", None) or []
                    ),
                }
            )
    return out


def assistant_engine_builtin_models(engine: str) -> list[dict[str, str]]:
    if engine == ASSISTANT_ENGINE_CODEBUDDY:
        catalog = assistant_fixed_catalog()
        return [m for m in catalog["models"] if not code_buddy_is_default_model(m["id"])]
    first = _BUILTIN_FIRST_MODELS.get(engine)
    if first is not None:
        return [{"id": first[0], "name": first[1]}]
    return []


def normalize_feature_model(requested: str) -> str:
    value = (requested or "").strip()
    if value == "":
        return ASSISTANT_DEFAULT_MODEL
    engine, model = assistant_model_engine(value)
    if not assistant_valid_engine_model(model):
        raise _make_error(FEATURE_MODEL_ERROR)
    if engine == ASSISTANT_ENGINE_CODEBUDDY and not assistant_model_has_engine_prefix(value):
        return model
    return engine + ":" + model


def assistant_model_unspecified(model: str) -> bool:
    value = (model or "").strip()
    return value == "" or value == ASSISTANT_DEFAULT_MODEL


def personal_default_model(user: Any) -> str:
    defaults = getattr(user, "assistant_defaults", None)
    engine = getattr(defaults, "executor", "") or ""
    if engine != "":
        key, _base = assistant_engine_credential(user, engine)
        if key != "":
            return feature_default_model(user, engine)
    return ""


def resolve_feature_model(user: Any, requested: str) -> str:
    model = normalize_feature_model(requested)
    if model == ASSISTANT_DEFAULT_MODEL:
        preferred = personal_default_model(user)
        if preferred != "":
            return preferred
        for option in assistant_engine_options(user, False):
            if option.get("configured"):
                return feature_default_model(user, option["id"])
        raise _make_error(FEATURE_CREDENTIALS_ERROR)
    engine, model_id = assistant_model_engine(model)
    key, _base = assistant_engine_credential(user, engine)
    if key == "":
        raise _make_error(assistant_engine_missing_key(engine))
    if model_id == ASSISTANT_DEFAULT_MODEL or (
        engine == ASSISTANT_ENGINE_CODEBUDDY and code_buddy_is_default_model(model_id)
    ):
        return feature_default_model(user, engine)
    return model


def feature_default_model(user: Any, engine: str) -> str:
    defaults = getattr(user, "assistant_defaults", None)
    if (
        getattr(defaults, "executor", "") == engine
        and (getattr(defaults, "model", "") or "") != ""
    ):
        return engine + ":" + getattr(defaults, "model", "")
    if engine == ASSISTANT_ENGINE_CODEBUDDY:
        return engine + ":" + assistant_fixed_catalog()["default"]
    saved = assistant_saved_models(user, engine)
    if saved:
        return engine + ":" + saved[0]["id"]
    builtin = assistant_engine_builtin_models(engine)
    if builtin:
        return engine + ":" + builtin[0]["id"]
    return engine + ":" + ASSISTANT_DEFAULT_MODEL


__all__ = [
    "ASSISTANT_DEFAULT_MODEL",
    "ASSISTANT_ENGINE_CLAUDE",
    "ASSISTANT_ENGINE_CODEBUDDY",
    "ASSISTANT_ENGINE_CODEX",
    "FEATURE_CREDENTIALS_ERROR",
    "FEATURE_MODEL_ERROR",
    "assistant_cli_engines",
    "assistant_engine_builtin_models",
    "assistant_engine_credential",
    "assistant_engine_label",
    "assistant_engine_missing_key",
    "assistant_engine_options",
    "assistant_fixed_catalog",
    "assistant_model_engine",
    "assistant_model_has_engine_prefix",
    "assistant_model_unspecified",
    "assistant_saved_models",
    "assistant_valid_engine_model",
    "code_buddy_is_default_model",
    "feature_default_model",
    "normalize_feature_model",
    "personal_default_model",
    "resolve_feature_model",
]
