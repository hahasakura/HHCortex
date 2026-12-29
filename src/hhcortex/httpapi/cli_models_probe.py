"""CLI model probing endpoint."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from types import SimpleNamespace
from typing import Any, ClassVar

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import feature_model as fm
from . import gin_helpers as gh
from .codebuddy_enterprise_models import (
    ERR_INVALID_CLI_BASE_URL,
    CodeBuddyEnterpriseCatalogUnavailable,
    discover_enterprise_code_buddy_models,
)
from .server import HandlerBase

ASSISTANT_ANTHROPIC_API_BASE = "https://api.anthropic.com"
NO_STORE_HEADERS = {"Cache-Control": "private, no-store"}
RUNNER_RUNTIME_TEST_TIMEOUT = 30.0
_GO_INT64_RE = re.compile(r"^[+-]?[0-9]+$")


class _ProbeContext:
    """Minimal deadline-carrying context for discovery hooks."""

    def __init__(self, timeout_seconds: float) -> None:
        self.deadline = time.monotonic() + float(timeout_seconds)

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def deadline_exceeded(self) -> bool:
        return self.remaining_seconds() <= 0.0


class AssistantCLIRequest:
    """Connectivity-check request for an assistant CLI model probe."""

    _ALIASES: ClassVar[dict[str, str]] = {
        "systemPrompt": "system_prompt",
        "reviewOnly": "review_only",
        "reportOnly": "report_only",
        "remoteBinary": "remote_binary",
        "runnerLogin": "runner_login",
        "sessionId": "session_id",
        "sessionRoot": "session_root",
        "imagePaths": "image_paths",
        "imageInput": "image_input",
        "mcpConfig": "mcp_config",
        "onUsage": "on_usage",
        "userId": "user_id",
    }

    def __init__(self, provider: str, model: str) -> None:
        self.workspace = False
        self.execute: Any = None
        self.remote_binary = False
        self.runner_login = False
        self.prompt = "Respond with OK."
        self.model = model
        self.effort = ""
        self.session_id = ""
        self.system_prompt = "You are a connectivity check. Reply in plain text. Do not use tools."
        self.image_paths: list[str] = []
        self.image_input = False
        self.executor = provider
        self.session_root = ""
        self.resume = False
        self.user_id = 0
        self.report_only = False
        self.review_only = True
        self.native = False
        self.mcp_config = ""
        self.settings = ""
        self.on_usage: Any = None

    def __getitem__(self, key: str) -> Any:
        return getattr(self, self._ALIASES.get(key, key))

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, self._ALIASES.get(key, key), default)


def assistant_connectivity_request(provider: str, model: str) -> AssistantCLIRequest:
    return AssistantCLIRequest(provider, model)


# --- Configurable hooks ---


def _default_resolve_assistant_engine_bin(engine: str) -> str:
    from .assistant_engine_cli import resolve_assistant_engine_bin

    return resolve_assistant_engine_bin(engine)


def _default_discover_cli_models(ctx: Any, environment: str, api_key: str) -> Any:
    from . import assistant_models

    fn = getattr(assistant_models, "discover_cli_models", assistant_models.discover_code_buddy_models)
    return fn(ctx, environment, api_key)


def _default_cursor_agent_models(ctx: Any, api_key: str) -> Any:
    from . import assistant_engines

    return assistant_engines.cursor_agent_models(ctx, api_key)


def _default_assistant_engine_discover(
    ctx: Any, engine: str, anthropic: bool, api_key: str, base_url: str
) -> Any:
    from . import assistant_engines

    return assistant_engines.assistant_engine_discover(ctx, engine, anthropic, api_key, base_url)


def _default_run_assistant_cli(ctx: Any, request: Any, user: Any, on_event: Any) -> Any:
    from . import assistant_engine_cli

    fn = getattr(assistant_engine_cli, "run_assistant_cli", None)
    if callable(fn):
        return fn(ctx, request, user, on_event)
    raise RuntimeError("assistant CLI runtime is not available")


def _default_discover_gemini_models(ctx: Any, key: str, base_url: str) -> Any:
    del ctx
    from hhcortex.domain import user as user_domain

    normalized = user_domain.normalize_antigravity_gemini_base_url(base_url)
    if normalized == "":
        normalized = user_domain.GeminiAPIBaseURL
    from . import assistant_engines

    return assistant_engines.discover_gemini_models_with_client(key, normalized)


resolve_assistant_engine_bin: Any = _default_resolve_assistant_engine_bin
discover_cli_models: Any = _default_discover_cli_models
cursor_agent_models: Any = _default_cursor_agent_models
assistant_engine_discover: Any = _default_assistant_engine_discover
run_assistant_cli: Any = _default_run_assistant_cli
discover_gemini_models: Any = _default_discover_gemini_models


# ---------------------------------------------------------------------------
# Wire helpers


def _result(
    *,
    models: list[Any] | None = None,
    source: str = "",
    connected: bool = False,
    error: str = "",
    code: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {"models": models}
    if source:
        out["source"] = source
    if connected:
        out["connected"] = True
    if error:
        out["error"] = error
    if code:
        out["code"] = code
    return out


def _json_result(payload: Any, status_code: int = 200, *, cache: bool = False) -> Response:
    headers = NO_STORE_HEADERS if cache else None
    return gh.json_response(payload, status_code, headers=headers)


def _empty_probe_result(error: str) -> dict[str, Any]:
    return _result(error=error)


def _parse_go_int64(raw: Any) -> int | None:
    if not isinstance(raw, str) or _GO_INT64_RE.match(raw) is None:
        return None
    value = int(raw, 10)
    if value < -(1 << 63) or value > (1 << 63) - 1:
        return None
    return value


def _json_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "null"


def _decode_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise gh.HTTPError(
            400,
            f"json: cannot unmarshal {_json_kind(value)} into Go struct field .{key} of type string",
        )
    return value


def _decode_optional_string(data: dict[str, Any], key: str) -> str | None:
    if key not in data or data.get(key) is None:
        return None
    value = data.get(key)
    if not isinstance(value, str):
        raise gh.HTTPError(
            400,
            f"json: cannot unmarshal {_json_kind(value)} into Go struct field .{key} of type string",
        )
    return value


def _decode_bool(data: dict[str, Any], key: str) -> bool:
    value = data.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise gh.HTTPError(
            400,
            f"json: cannot unmarshal {_json_kind(value)} into Go struct field .{key} of type bool",
        )
    return value


def _decode_failure(exc: gh.HTTPError) -> Response:
    return gh.json_response({"error": exc.message}, exc.status)


async def _decode_request(request: Request) -> tuple[dict[str, Any] | None, Response | None]:
    try:
        raw = await gh.decode(request)
    except gh.HTTPError as exc:
        return None, _decode_failure(exc)
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, gh.json_response(
            {"error": f"json: cannot unmarshal {_json_kind(raw)} into Go value of type struct"},
            400,
        )
    try:
        return {
            "engine": _decode_string(raw, "engine"),
            "apiKey": _decode_string(raw, "apiKey"),
            "baseUrl": _decode_optional_string(raw, "baseUrl"),
            "protocol": _decode_optional_string(raw, "protocol"),
            "environment": _decode_optional_string(raw, "environment"),
            "connectOnly": _decode_bool(raw, "connectOnly"),
            "claudeCodeAuthMode": _decode_string(raw, "claudeCodeAuthMode"),
        }, None
    except gh.HTTPError as exc:
        return None, _decode_failure(exc)


# ---------------------------------------------------------------------------
# Model helpers


def _model_field(model: Any, snake: str, camel: str, default: Any = None) -> Any:
    if isinstance(model, dict):
        if snake in model:
            return model.get(snake)
        return model.get(camel, default)
    value = getattr(model, snake, None)
    if value is None:
        value = getattr(model, camel, default)
    return value


def _model_id(model: Any) -> str:
    return str(_model_field(model, "id", "id", "") or "")


def _cli_models_of(models: Any) -> list[Any]:
    from .assistant_models import cli_models_of

    return cli_models_of(list(models or []))


_EFFORT_LEGACY = ["low", "medium", "high"]
_EFFORT_LOW_HIGH_MAX = ["low", "high", "max"]
_EFFORT_OFF_LOW_HIGH_MAX = ["none", "low", "high", "max"]
_EFFORT_XHIGH = ["low", "medium", "high", "xhigh"]
_EFFORT_MAX = ["low", "medium", "high", "xhigh", "max"]
_EFFORT_MAX_WITHOUT_XHIGH = ["low", "medium", "high", "max"]
_EFFORT_ULTRA = ["low", "medium", "high", "xhigh", "max", "ultra"]

# Builtin executor model list used by CLI model probing.
BUILTIN_EXECUTOR_MODELS: dict[str, list[tuple[str, str, list[str]]]] = {
    "codex": [
        ("gpt-6.1-sol", "GPT-6.1 Sol", _EFFORT_ULTRA),
        ("gpt-6.1-terra", "GPT-6.1 Terra", _EFFORT_ULTRA),
        ("gpt-6.2-sol", "GPT-6.2 Sol", _EFFORT_ULTRA),
        ("gpt-6.2-astra", "GPT-6.2 Astra", _EFFORT_ULTRA),
        ("gpt-6-astra", "GPT-6 Astra", _EFFORT_ULTRA),
        ("gpt-6-sol", "GPT-6 Sol", _EFFORT_ULTRA),
        ("gpt-6-luna", "GPT-6 Luna", _EFFORT_MAX),
        ("gpt-5.6-sol", "GPT-5.6 Sol", _EFFORT_ULTRA),
        ("gpt-5.6-terra", "GPT-5.6 Terra", _EFFORT_ULTRA),
        ("gpt-5.6-luna", "GPT-5.6 Luna", _EFFORT_MAX),
        ("gpt-5.5", "GPT-5.5", _EFFORT_XHIGH),
    ],
    "claude-code": [
        ("claude-fable-5-1", "Claude Fable 5.1", _EFFORT_MAX),
        ("claude-fable-5-2", "Claude Fable 5.2", _EFFORT_MAX),
        ("claude-fable-5", "Claude Fable 5", _EFFORT_MAX),
        ("claude-opus-5-5", "Claude Opus 5.5", _EFFORT_MAX),
        ("claude-opus-5", "Claude Opus 5", _EFFORT_MAX),
        ("claude-opus-4-8", "Claude Opus 4.8", _EFFORT_MAX),
        ("claude-opus-4-7", "Claude Opus 4.7", _EFFORT_MAX),
        ("claude-opus-4-6", "Claude Opus 4.6", _EFFORT_MAX_WITHOUT_XHIGH),
        ("claude-sonnet-5-5", "Claude Sonnet 5.5", _EFFORT_MAX),
        ("claude-sonnet-5", "Claude Sonnet 5", _EFFORT_MAX),
        ("claude-sonnet-4-6", "Claude Sonnet 4.6", _EFFORT_MAX_WITHOUT_XHIGH),
        ("claude-sonnet-4-5", "Claude Sonnet 4.5", _EFFORT_LEGACY),
        ("claude-haiku-5-5", "Claude Haiku 5.5", _EFFORT_MAX),
        ("claude-haiku-4-5", "Claude Haiku 4.5", _EFFORT_LEGACY),
    ],
    "kimi": [
        ("k3.1-pro", "K3.1 Pro", _EFFORT_LOW_HIGH_MAX),
        ("k3.1-pro-highspeed", "K3.1 Pro Highspeed", _EFFORT_LOW_HIGH_MAX),
        ("k3", "K3", _EFFORT_OFF_LOW_HIGH_MAX),
        ("k3-256k", "K3 256K", _EFFORT_OFF_LOW_HIGH_MAX),
        ("kimi-for-coding", "K2.8 Preview", _EFFORT_OFF_LOW_HIGH_MAX),
        ("kimi-for-coding-highspeed", "K2.7 Code Highspeed", ["none", "thinking"]),
    ],
    "dsh": [
        ("deepseek-flash", "DeepSeek V4.1 Flash", ["none", "low", "high", "max"]),
        ("deepseek-v4-pro", "DeepSeek V4 Pro", ["none", "low", "high", "max"]),
    ],
    "zcode": [
        ("glm-5.3", "GLM-5.3", _EFFORT_LOW_HIGH_MAX),
        ("glm-5.3-flash", "GLM-5.3 Flash", _EFFORT_LOW_HIGH_MAX),
    ],
}

# Legacy CodeBuddy / custom Claude effort table from assistantModelEffortsInCatalog.
_LEGACY_EFFORT_MODELS: dict[str, list[str]] = {
    "hy4std": ["high"],
    "hy4-preview-ioa": ["high"],
    "glm-5.3-ioa": ["low", "high", "max"],
    "glm-5.3-flash-ioa": ["low", "high", "max"],
    "glm-5.3-flashx": ["low", "high", "max"],
    "kimi-k3.1-pro": ["low", "high", "max"],
    "kimi-k2.8-preview": ["low", "high", "max"],
    "deepseek-v4.1-flash": ["low", "medium", "high", "xhigh", "max"],
    "gpt-6-astra": ["low", "medium", "high", "xhigh", "max"],
    "gpt-5.6-sol": ["low", "medium", "high", "xhigh", "max"],
    "gpt-5.6-terra": ["low", "medium", "high", "xhigh", "max"],
    "gpt-5.6-luna": ["low", "medium", "high", "xhigh", "max"],
    "claude-sonnet-5": ["low", "medium", "high", "xhigh", "max"],
    "claude-sonnet-5-1m": ["low", "medium", "high", "xhigh", "max"],
    "claude-opus-5": ["low", "medium", "high", "xhigh", "max"],
    "claude-opus-5.5": ["low", "medium", "high", "xhigh", "max"],
    "claude-haiku-5.5": ["low", "medium", "high", "xhigh", "max"],
    "minimax-m3.1-flash": ["low", "medium", "high", "xhigh", "max"],
    "gpt-6.1-sol": ["low", "medium", "high", "xhigh"],
    "gpt-6-sol": ["low", "medium", "high", "xhigh"],
    "gpt-6-luna": ["low", "medium", "high", "xhigh"],
}


def _is_agent_cli_engine(engine: str) -> bool:
    try:
        from hhcortex.domain import user as user_domain

        return bool(user_domain.is_agent_cli_kind(engine))
    except Exception:
        return engine in ("opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode")


def _executor_effort_levels(engine: str) -> list[str]:
    try:
        from hhcortex.domain import user as user_domain

        levels = user_domain.ExecutorEffortLevels.get(engine)
        if levels is not None:
            return list(levels)
    except Exception:
        return []
    return []


def _runtime_agy_model_efforts(ident: str) -> list[str]:
    try:
        from hhcortex.runtime import agy_models as rt_agy

        return list(rt_agy.agy_model_efforts(ident) or [])
    except Exception:
        return []


def _runtime_agy_account_model_efforts(ident: str) -> list[str]:
    try:
        from hhcortex.runtime import agy_models as rt_agy

        return list(rt_agy.agy_account_model_efforts(ident) or [])
    except Exception:
        return []


def _runtime_cursor_model_efforts(ident: str, catalog: list[Any]) -> list[str]:
    try:
        from hhcortex.runtime import cursor_models as rt_cursor

        return list(rt_cursor.cursor_model_efforts(ident, catalog) or [])
    except Exception:
        return []


def assistant_model_efforts_in_catalog(
    model_id: str, catalog: list[Any] | None, runner_login: bool = False
) -> list[str]:
    """Ordered effort options supported by the assistant model catalog."""
    engine, ident = fm.assistant_model_engine(model_id)
    supported = _executor_effort_levels(engine)
    builtins = BUILTIN_EXECUTOR_MODELS.get(engine, [])
    builtin = next((i for i, item in enumerate(builtins) if item[0] == ident), -1)
    if engine == "cursor":
        supported = _runtime_cursor_model_efforts(ident, list(catalog or []))
    elif engine == "agy":
        supported = _runtime_agy_model_efforts(ident)
    elif engine == "kimi" and builtin >= 0:
        supported = list(builtins[builtin][2])
    for item in catalog or []:
        if _model_id(item) != ident:
            continue
        configured = _model_field(item, "reasoning_efforts", "reasoningEfforts")
        if configured is None:
            configured = _model_field(
                item, "discovered_reasoning_efforts", "discoveredReasoningEfforts"
            )
        if runner_login and engine == "agy" and len(item_efforts(item)) > 0:
            supported = []
            efforts = item_efforts(item)
            for level in _runtime_agy_account_model_efforts(ident):
                if _effort_entry(efforts, level) != "":
                    supported.append(level)
            if configured is None:
                return list(supported)
        if configured is None:
            continue
        advertised = list(configured)
        if engine in ("kimi", "dsh"):
            advertised = [
                "none" if level == "off" else "thinking" if level == "on" else level
                for level in advertised
            ]
        return [level for level in supported if level in advertised]
    if builtin >= 0:
        return list(builtins[builtin][2])
    if _is_agent_cli_engine(engine):
        if len(builtins) > 0:
            return []
        return list(supported)
    if engine == "codex":
        return ["low", "medium", "high"]
    return list(_LEGACY_EFFORT_MODELS.get(ident, ["low", "medium", "high"]))


def item_efforts(item: Any) -> dict[str, str]:
    value = _model_field(item, "efforts", "Efforts")
    if isinstance(value, dict):
        return value
    return {}


def _effort_entry(efforts: dict[str, str], level: str) -> str:
    value = efforts.get(level, "")
    return str(value or "")


def _assistant_model_efforts_for_base_url(
    model_id: str, catalog: list[Any] | None, base_url: str
) -> list[str]:
    engine, ident = fm.assistant_model_engine(model_id)
    if base_url != "" and engine == "kimi":
        return []
    if engine == "dsh":
        try:
            from hhcortex.runtime import agent_cli as rt_agent_cli

            levels = rt_agent_cli.dsh_gateway_model_efforts(base_url, ident)
        except Exception:
            levels = None
        if levels is not None:
            for item in catalog or []:
                if _model_id(item) != ident:
                    continue
                allowed = _model_field(item, "reasoning_efforts", "reasoningEfforts")
                # Older probes saved an empty discovery for this gateway model.
                if allowed is None:
                    discovered = _model_field(
                        item, "discovered_reasoning_efforts", "discoveredReasoningEfforts"
                    )
                    if discovered is not None and len(discovered) > 0:
                        allowed = discovered
                if allowed is not None:
                    return [level for level in levels if level in allowed]
            return list(levels)
    return assistant_model_efforts_in_catalog(model_id, catalog)


assistant_model_efforts_for_base_url = _assistant_model_efforts_for_base_url


def cli_models_with_efforts(engine: str, models: list[Any], base_url: str) -> list[Any]:
    out = list(models or [])
    for model in out:
        ident = _model_id(model)
        full_id = ident if engine == "codebuddy" else engine + ":" + ident
        levels = list(_assistant_model_efforts_for_base_url(full_id, out, base_url))
        if isinstance(model, dict):
            model["discovered_reasoning_efforts"] = levels
        else:
            model.discovered_reasoning_efforts = levels
    return out


def code_buddy_discovered_models(ids: Any) -> list[Any]:
    from .assistant_models import AssistantDiscoveredModel

    out: list[Any] = []
    for raw in ids or []:
        model_id = str(raw or "")
        if not fm.code_buddy_is_default_model(model_id) and fm.assistant_valid_engine_model(model_id):
            out.append(AssistantDiscoveredModel(id=model_id))
    return out


def _default_builtin_models(engine: str) -> list[Any]:
    from . import assistant_engines

    return assistant_engines.assistant_engine_builtin_models(engine)


def _assistant_http_status(text: str) -> int:
    from .assistant_engine_cli import assistant_http_status

    return assistant_http_status(text)


def _rejection_message(credential: Any, status: int) -> str:
    from hhcortex.runtime.codebuddy_credential_error import code_buddy_credential_rejection_message

    return code_buddy_credential_rejection_message(credential, status)


def _credential(api_key: str, base_url: str, environment: str) -> SimpleNamespace:
    return SimpleNamespace(
        api_key=api_key,
        base_url=base_url,
        internet_environment=environment,
    )


def _is_credential_rejected(exc: BaseException) -> bool:
    from .assistant_engine_cli import AssistantCredentialError

    if isinstance(exc, AssistantCredentialError):
        return True
    if getattr(exc, "code", "") == "credential_rejected":
        return True
    return type(exc).__name__ in ("AssistantCredentialError", "CredentialRejectedError")


def _is_cli_missing(exc: BaseException) -> bool:
    from .assistant_engine_cli import AssistantCLIMissingError

    if isinstance(exc, AssistantCLIMissingError):
        return True
    return type(exc).__name__ in ("AssistantCLIMissingError", "assistantCLIMissingError")


def _is_unavailable(exc: BaseException) -> bool:
    if isinstance(exc, CodeBuddyEnterpriseCatalogUnavailable):
        return True
    return type(exc).__name__ in (
        "CodeBuddyEnterpriseCatalogUnavailable",
        "codeBuddyEnterpriseCatalogUnavailable",
    )


# ---------------------------------------------------------------------------
# Probe routines


async def probe_enterprise_code_buddy_models(ctx: Any, credential: Any) -> dict[str, Any]:
    if credential.api_key == "":
        return _empty_probe_result("请先填写 CodeBuddy API Key")
    try:
        models = await gh.await_maybe(
            discover_enterprise_code_buddy_models(ctx, credential.api_key, credential.base_url)
        )
    except Exception as exc:
        if _is_unavailable(exc):
            return _result(code="enterprise_catalog_unavailable", error=str(exc))
        status = _assistant_http_status(str(exc))
        if status in (401, 403):
            return _result(code="credential_rejected", error=_rejection_message(credential, status))
        return _empty_probe_result(str(exc))
    listed = list(models or [])
    if len(listed) == 0:
        return _empty_probe_result("CodeBuddy 企业服务没有返回可用模型，可以手动添加模型")
    return _result(
        models=cli_models_with_efforts("codebuddy", _cli_models_of(listed), ""),
        source="enterprise",
    )


async def _wait_with_timeout(value: Any, timeout: float) -> Any:
    if inspect.isawaitable(value):
        return await asyncio.wait_for(value, timeout=timeout)
    return value


async def probe_code_buddy_connection(ctx: Any, user_id: int, credential: Any) -> dict[str, Any]:
    if credential.api_key == "":
        return _empty_probe_result("请先填写 CodeBuddy API Key")
    from hhcortex.domain import user as user_domain
    from hhcortex.domain.models import User

    user = User(
        id=user_id,
        code_buddy_internet_environment=credential.internet_environment,
        code_buddy_api_key=credential.api_key,
        code_buddy_base_url=credential.base_url,
    )
    request = assistant_connectivity_request("codebuddy", "codebuddy:default")
    call_ctx = _ProbeContext(RUNNER_RUNTIME_TEST_TIMEOUT)
    timed_out = False
    error: BaseException | None = None
    try:
        raw = run_assistant_cli(call_ctx, request, user, None)
        raw = await _wait_with_timeout(gh.await_maybe(raw), RUNNER_RUNTIME_TEST_TIMEOUT)
        if isinstance(raw, tuple):
            if len(raw) >= 3:
                failure = raw[2]
            elif len(raw) == 2 and (raw[1] is None or isinstance(raw[1], BaseException)):
                failure = raw[1]
            else:
                failure = None
            if failure is not None:
                if isinstance(failure, BaseException):
                    raise failure
                raise RuntimeError(str(failure))
    except BaseException as exc:
        error = exc
        if (
            isinstance(exc, (TimeoutError, asyncio.TimeoutError))
            or call_ctx.deadline_exceeded()
            or getattr(exc, "code", "") in ("deadline_exceeded", "timeout")
        ):
            timed_out = True
    if error is None:
        if user_domain.code_buddy_uses_enterprise_endpoint(credential.internet_environment):
            return _result(connected=True, source="enterprise")
        return _result(connected=True, source="official")
    if _is_credential_rejected(error):
        return _result(code="credential_rejected", error=str(error))
    if _is_cli_missing(error):
        return _empty_probe_result(str(error))
    if timed_out:
        return _empty_probe_result("CodeBuddy 连接测试超时，请检查网络后重试")
    return _empty_probe_result("无法验证 CodeBuddy 连接，请检查 CLI、网络和密钥后重试")


async def _probe_cursor_models(ctx: Any, api_key: str) -> dict[str, Any]:
    if api_key == "":
        return _empty_probe_result("请先填写 " + fm.assistant_engine_label("cursor") + " API Key")
    try:
        models = await gh.await_maybe(cursor_agent_models(ctx, api_key))
    except Exception as exc:
        if _is_cli_missing(exc):
            builtin = _cli_models_of(_default_builtin_models("cursor"))
            return _result(
                models=cli_models_with_efforts("cursor", builtin, ""),
                source="builtin",
            )
        return _empty_probe_result("获取模型列表失败：" + str(exc))
    listed = list(models or [])
    if len(listed) == 0:
        return _empty_probe_result("Cursor CLI 没有返回可用模型，可以手动添加模型")
    return _result(
        models=cli_models_with_efforts("cursor", _cli_models_of(listed), ""),
        source="official",
    )


async def _probe_general_models(
    ctx: Any, engine: str, api_key: str, base_url: str, protocol: str
) -> dict[str, Any]:
    configured_base_url = base_url
    source = "remote"
    anthropic = engine == "claude-code" or protocol == "messages"
    if base_url == "":
        source = "official"
        if engine == "codex":
            base_url = "https://api.openai.com/v1"
        elif engine == "claude-code":
            base_url = ASSISTANT_ANTHROPIC_API_BASE
        elif engine == "kimi":
            base_url, anthropic = "https://api.kimi.com/coding/v1", False
        elif engine == "dsh":
            base_url, anthropic = "https://api.deepseek.com", False
        elif engine == "zcode":
            base_url, anthropic = "https://open.bigmodel.cn/api/coding/paas/v4", False
    error: BaseException | None = None
    models: list[Any] = []
    if engine == "agy" and protocol == "gemini":
        try:
            models = list(await gh.await_maybe(discover_gemini_models(ctx, api_key, base_url)) or [])
        except Exception as exc:
            error = exc
    elif base_url != "":
        try:
            models = list(
                await gh.await_maybe(
                    assistant_engine_discover(ctx, engine, anthropic, api_key, base_url)
                )
                or []
            )
        except Exception as exc:
            error = exc
    else:
        return _empty_probe_result("请先在个人配置中填写模型服务的 Base URL")
    if error is not None:
        status = _assistant_http_status(str(error))
        if engine == "codebuddy" and status in (401, 403):
            return _result(
                code="credential_rejected",
                error=_rejection_message(_credential("", base_url, ""), status),
            )
        return _empty_probe_result("获取模型列表失败：" + str(error))
    if len(models) == 0:
        return _result(connected=True, error="服务没有返回可用模型，可以手动添加模型")
    return _result(
        models=cli_models_with_efforts(engine, _cli_models_of(models), configured_base_url),
        source=source,
        connected=True,
    )


# ---------------------------------------------------------------------------
# Handler


class CLIModelsProbeHandlers(HandlerBase):
    """Handles ``POST /api/users/:id/cli-models/probe``."""

    async def probe(self, request: Request) -> Response:
        raw_id = (request.path_params or {}).get("id", "")
        user_id = _parse_go_int64(raw_id)
        if user_id is None or user_id <= 0:
            return _json_result(_empty_probe_result("valid user id is required"), 400)
        current = await ac.request_user(request, False, self.server)
        if current is None or int(getattr(current, "id", 0) or 0) != user_id:
            return _json_result(_empty_probe_result("只能使用当前登录用户的凭据获取模型"), 403)
        req, decode_error = await _decode_request(request)
        if decode_error is not None:
            return decode_error
        assert req is not None
        engine = req["engine"].strip()
        if engine != "codebuddy" and engine not in fm.assistant_cli_engines():
            return _json_result(_empty_probe_result("不支持的 CLI：" + engine), 400)
        if req["baseUrl"] is not None:
            from hhcortex.domain.user import valid_cli_base_url

            if not valid_cli_base_url(req["baseUrl"]):
                return _json_result(_empty_probe_result(ERR_INVALID_CLI_BASE_URL), 200)
        api_key = req["apiKey"].strip()
        base_url = ""
        protocol = ""
        environment = ""
        store = getattr(self.server, "store", None)
        users_repo = getattr(store, "users", None) if store is not None else None
        if users_repo is not None:
            stored = await gh.await_maybe(users_repo.user(user_id))
            if stored is not None:
                stored_key, stored_url = fm.assistant_engine_credential(stored, engine)
                if api_key == "":
                    api_key = stored_key
                from . import assistant_engines

                base_url = stored_url
                protocol = assistant_engines.assistant_engine_protocol(stored, engine)
                environment = str(getattr(stored, "code_buddy_internet_environment", "") or "")
        if req["baseUrl"] is not None:
            base_url = req["baseUrl"].strip()
        if req["protocol"] is not None:
            try:
                from hhcortex.runtime import agent_cli as rt_agent_cli

                if rt_agent_cli.is_agent_cli(engine):
                    protocol = rt_agent_cli.agent_cli_protocol(engine, req["protocol"])
            except Exception:
                from hhcortex.domain import user as user_domain

                if user_domain.is_agent_cli_kind(engine):
                    protocol = user_domain.normalize_agent_cli_protocol(engine, req["protocol"])
        from hhcortex.domain import user as user_domain

        if engine == "claude-code" and req["claudeCodeAuthMode"] != "":
            try:
                api_key = user_domain.normalize_claude_code_credential(
                    api_key, req["claudeCodeAuthMode"]
                )
            except Exception as exc:
                return _json_result(_empty_probe_result(str(exc)), 200, cache=True)
        if engine == "codebuddy" and req["environment"] is not None:
            selected, ok = user_domain.normalize_code_buddy_internet_environment(req["environment"])
            if not ok:
                return _json_result(
                    _empty_probe_result("请选择有效的 CodeBuddy 网络环境"), 400, cache=True
                )
            changed = user_domain.code_buddy_uses_enterprise_endpoint(
                environment
            ) != user_domain.code_buddy_uses_enterprise_endpoint(selected)
            if req["baseUrl"] is None and changed:
                base_url = ""
            environment = selected
        configured_base_url = base_url
        enterprise = engine == "codebuddy" and user_domain.code_buddy_uses_enterprise_endpoint(
            environment
        )
        if enterprise and base_url == "":
            return _json_result(
                _empty_probe_result(str(user_domain.err_code_buddy_enterprise_endpoint_required)),
                200,
                cache=True,
            )
        if engine == "codebuddy" and (base_url == "" or enterprise):
            credential = _credential(api_key, base_url, environment)
            if req["connectOnly"]:
                result = await probe_code_buddy_connection(
                    _ProbeContext(RUNNER_RUNTIME_TEST_TIMEOUT), user_id, credential
                )
                return _json_result(result, 200, cache=True)
            if enterprise:
                result = await probe_enterprise_code_buddy_models(
                    _ProbeContext(15.0), credential
                )
                return _json_result(result, 200, cache=True)
            ctx = _ProbeContext(15.0)
            try:
                discovered = await gh.await_maybe(discover_cli_models(ctx, environment, api_key))
            except Exception:
                discovered = None
            models = _cli_models_of(code_buddy_discovered_models(discovered))
            if len(models) == 0:
                try:
                    resolve_assistant_engine_bin(engine)
                except Exception as exc:
                    if _is_cli_missing(exc):
                        return _json_result(_empty_probe_result(str(exc)), 200, cache=True)
                return _json_result(
                    _empty_probe_result("CodeBuddy CLI 没有返回模型，请检查 CLI 和个人凭据"),
                    200,
                    cache=True,
                )
            source = "builtin" if api_key == "" else "official"
            return _json_result(
                _result(models=cli_models_with_efforts(engine, models, ""), source=source),
                200,
                cache=True,
            )
        if engine == "cursor":
            result = await _probe_cursor_models(_ProbeContext(30.0), api_key)
            return _json_result(result, 200, cache=True)
        if configured_base_url == "" and api_key == "":
            builtin = _cli_models_of(_default_builtin_models(engine))
            return _json_result(
                _result(
                    models=cli_models_with_efforts(engine, builtin, ""),
                    source="builtin",
                ),
                200,
                cache=True,
            )
        if api_key == "":
            return _json_result(
                _empty_probe_result(
                    "请先填写 " + fm.assistant_engine_label(engine) + " API Key"
                ),
                200,
                cache=True,
            )
        result = await _probe_general_models(
            _ProbeContext(10.0), engine, api_key, base_url, protocol
        )
        return _json_result(result, 200, cache=True)

    async def probe_cli_models(self, request: Request) -> Response:
        return await self.probe(request)


def get_cli_models_probe_handlers(server: Any) -> CLIModelsProbeHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("cli_models_probe")
    if existing is None:
        existing = CLIModelsProbeHandlers(server)
        handlers["cli_models_probe"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_cli_models_probe_handlers(server)
    server.post("/api/users/:id/cli-models/probe", h.probe)


__all__ = [
    "ASSISTANT_ANTHROPIC_API_BASE",
    "BUILTIN_EXECUTOR_MODELS",
    "AssistantCLIRequest",
    "CLIModelsProbeHandlers",
    "assistant_connectivity_request",
    "assistant_model_efforts_for_base_url",
    "assistant_model_efforts_in_catalog",
    "cli_models_with_efforts",
    "code_buddy_discovered_models",
    "get_cli_models_probe_handlers",
    "item_efforts",
    "probe_code_buddy_connection",
    "probe_enterprise_code_buddy_models",
    "register_routes",
]