"""Assistant CLI engine discovery and model resolution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import feature_model as fm
from .assistant_models import (
    AssistantDiscoveredModel,
    AssistantModelDiscovery,
    assistant_model_efforts_for_base_url,
    assistant_model_family,
    cli_models_of,
)
from .assistant_sponsor import AssistantModel, AssistantSponsorMixin, assistant_sponsored_model_for

ASSISTANT_ENGINE_CODEBUDDY = "codebuddy"
ASSISTANT_ENGINE_CODEX = "codex"
ASSISTANT_ENGINE_CLAUDE = "claude-code"
ASSISTANT_DEFAULT_MODEL = "default"
ASSISTANT_ANTHROPIC_API_BASE = "https://api.anthropic.com"

ASSISTANT_DISCOVERY_TTL = 10 * 60.0
ASSISTANT_DISCOVERY_FAILURE_TTL = 60.0
ASSISTANT_DISCOVERY_TIMEOUT = 4.0
ASSISTANT_MODEL_PAGE_LIMIT = 1000
ASSISTANT_MODEL_LIST_MAX_BYTES = 4 << 20
ASSISTANT_DISCOVERY_SAFETY_MAX_MODELS = 10000
ASSISTANT_DISCOVERY_MAX_PAGES = 100
CODE_BUDDY_ENTERPRISE_MODEL_LIMIT = 100

_CURSOR_MODEL_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*) - (.+)$")
_logger = logging.getLogger(__name__)


class AssistantModelListAuthError(Exception):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class CodeBuddyEnterpriseCatalogUnavailable(Exception):
    """Enterprise CodeBuddy catalog could not be queried right now."""

    def __init__(self, error: Any) -> None:
        self.error = error
        super().__init__(str(error))


codeBuddyEnterpriseCatalogUnavailable = CodeBuddyEnterpriseCatalogUnavailable


def _is_agent_cli(kind: str) -> bool:
    try:
        from hhcortex.domain import user as user_domain

        return bool(user_domain.is_agent_cli_kind(kind))
    except Exception:
        return kind in ("opencode", "cursor", "agy", "kimi", "pi", "dsh", "zcode")


def _uses_enterprise_endpoint(environment: str) -> bool:
    try:
        from hhcortex.domain import user as user_domain

        return bool(user_domain.code_buddy_uses_enterprise_endpoint(environment))
    except Exception:
        return (environment or "").strip().lower() in ("cloud-hosted", "self-hosted")


def assistant_cli_engines() -> list[str]:
    return fm.assistant_cli_engines()


def assistant_model_engine(model_id: str) -> tuple[str, str]:
    return fm.assistant_model_engine(model_id)


def assistant_model_has_engine_prefix(model_id: str) -> bool:
    return fm.assistant_model_has_engine_prefix(model_id)


def assistant_valid_engine_model(model: str) -> bool:
    return fm.assistant_valid_engine_model(model)


def assistant_engine_label(engine: str) -> str:
    return fm.assistant_engine_label(engine)


def assistant_engine_credential(user: Any, engine: str) -> tuple[str, str]:
    return fm.assistant_engine_credential(user, engine)


def assistant_engine_credential_field(engine: str) -> str:
    return fm.assistant_engine_credential_field(engine)


def assistant_engine_options(user: Any, sponsored: bool = False) -> list[dict[str, Any]]:
    return fm.assistant_engine_options(user, sponsored)


def assistant_engine_missing_key(engine: str) -> str:
    return fm.assistant_engine_missing_key(engine)


def assistant_engine_protocol(user: Any, engine: str) -> str:
    environment = getattr(user, "code_buddy_internet_environment", "") or ""
    if engine == ASSISTANT_ENGINE_CODEBUDDY and _uses_enterprise_endpoint(environment):
        return environment.strip().lower()
    if not _is_agent_cli(engine):
        return ""
    credentials = getattr(user, "agent_cli_credentials", None) or {}
    cred = credentials.get(engine) if isinstance(credentials, dict) else None
    if isinstance(cred, dict):
        protocol = str(cred.get("protocol", "") or "")
    else:
        protocol = str(getattr(cred, "protocol", "") or "")
    try:
        from hhcortex.runtime import agent_cli as rt_agent_cli

        return rt_agent_cli.agent_cli_protocol(engine, protocol)
    except Exception:
        from hhcortex.domain import user as user_domain

        return user_domain.normalize_agent_cli_protocol(engine, protocol)


def assistant_engine_anthropic_models(engine: str, protocol: str) -> bool:
    return engine == ASSISTANT_ENGINE_CLAUDE or protocol == "messages"


def antigravity_uses_custom_endpoint(user: Any) -> bool:
    _key, base_url = assistant_engine_credential(user, "agy")
    return base_url != "" or assistant_engine_protocol(user, "agy") == "chat"


def assistant_engine_custom_models(user: Any, engine: str) -> list[Any]:
    return fm.assistant_engine_custom_models(user, engine)


_CODEX_BUILTINS = [
    ("gpt-6.1-sol", "GPT-6.1 Sol"),
    ("gpt-6.1-terra", "GPT-6.1 Terra"),
    ("gpt-6.2-sol", "GPT-6.2 Sol"),
    ("gpt-6.2-astra", "GPT-6.2 Astra"),
    ("gpt-6-astra", "GPT-6 Astra"),
    ("gpt-6-sol", "GPT-6 Sol"),
    ("gpt-6-luna", "GPT-6 Luna"),
    ("gpt-5.6-sol", "GPT-5.6 Sol"),
    ("gpt-5.6-terra", "GPT-5.6 Terra"),
    ("gpt-5.6-luna", "GPT-5.6 Luna"),
    ("gpt-5.5", "GPT-5.5"),
]

_CLAUDE_BUILTINS = [
    ("claude-fable-5-1", "Claude Fable 5.1"),
    ("claude-fable-5-2", "Claude Fable 5.2"),
    ("claude-fable-5", "Claude Fable 5"),
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-opus-5", "Claude Opus 5"),
    ("claude-opus-4-8", "Claude Opus 4.8"),
    ("claude-opus-4-7", "Claude Opus 4.7"),
    ("claude-opus-4-6", "Claude Opus 4.6"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-sonnet-5", "Claude Sonnet 5"),
    ("claude-sonnet-4-6", "Claude Sonnet 4.6"),
    ("claude-sonnet-4-5", "Claude Sonnet 4.5"),
    ("claude-haiku-5-5", "Claude Haiku 5.5"),
    ("claude-haiku-4-5", "Claude Haiku 4.5"),
]

_KIMI_BUILTINS = [
    ("k3.1-pro", "K3.1 Pro"),
    ("k3.1-pro-highspeed", "K3.1 Pro Highspeed"),
    ("k3", "K3"),
    ("k3-256k", "K3 256K"),
    ("kimi-for-coding", "K2.8 Preview"),
    ("kimi-for-coding-highspeed", "K2.7 Code Highspeed"),
]

_DSH_BUILTINS = [
    ("deepseek-flash", "DeepSeek V4.1 Flash"),
    ("deepseek-v4-pro", "DeepSeek V4 Pro"),
]

_ZCODE_BUILTINS = [
    ("glm-5.3", "GLM-5.3"),
    ("glm-5.3-flash", "GLM-5.3 Flash"),
]

_AGY_BUILTINS = [
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash"),
    ("gemini-4-neon-high", "Gemini 4 Neon"),
    ("gemini-4-carbon-medium", "Gemini 4 Carbon"),
    ("gemini-4-argon-medium", "Gemini 4 Argon"),
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen"),
    ("gemini-3.7-flash-medium", "Gemini 3.7 Flash"),
    ("gemini-3.6-flash-medium", "Gemini 3.6 Flash"),
    ("gemini-3.1-pro-high", "Gemini 3.1 Pro"),
]


def assistant_engine_builtin_models(engine: str) -> list[AssistantDiscoveredModel]:
    catalog_key = "claude" if engine == ASSISTANT_ENGINE_CLAUDE else engine
    if catalog_key == ASSISTANT_ENGINE_CODEBUDDY:
        catalog = fm.assistant_fixed_catalog()
        out: list[AssistantDiscoveredModel] = []
        for model in catalog.get("models", []):
            model_id = str(model.get("id", "") or "")
            if fm.code_buddy_is_default_model(model_id):
                continue
            out.append(AssistantDiscoveredModel(id=model_id, name=str(model.get("name", "") or "")))
        return out
    listed: list[tuple[str, str]] = []
    if catalog_key == "codex":
        listed = _CODEX_BUILTINS
    elif catalog_key == "claude":
        listed = _CLAUDE_BUILTINS
    elif catalog_key == "kimi":
        listed = _KIMI_BUILTINS
    elif catalog_key == "dsh":
        listed = _DSH_BUILTINS
    elif catalog_key == "zcode":
        listed = _ZCODE_BUILTINS
    elif catalog_key == "agy":
        listed = _AGY_BUILTINS
    elif catalog_key == "cursor":
        try:
            from hhcortex.runtime import cursor_models as rt_cursor_models

            listed = [(m.id, m.name) for m in rt_cursor_models.cursor_models()]
        except Exception:
            listed = []
    return [AssistantDiscoveredModel(id=model_id, name=name) for model_id, name in listed]


def assistant_conversation_engine(messages: list[Any], *legacy_executor: str) -> str:
    for message in reversed(messages or []):
        role = getattr(message, "role", "")
        speaker = (
            getattr(message, "speaker_agent_id", "")
            or getattr(message, "SpeakerAgentID", "")
            or ""
        )
        model = str(getattr(message, "model", "") or "").strip()
        if role != "assistant" or speaker != "" or model == "":
            continue
        if assistant_model_has_engine_prefix(model):
            engine, _ident = assistant_model_engine(model)
            return engine
        legacy = assistant_legacy_executor(*legacy_executor)
        if legacy != "" and legacy != ASSISTANT_ENGINE_CODEBUDDY:
            return legacy
        engine, _ident = assistant_model_engine(model)
        return engine
    return ""


def assistant_legacy_executor(*candidates: str) -> str:
    for raw in candidates:
        value = (raw or "").strip().lower()
        if value == ASSISTANT_ENGINE_CODEX:
            return ASSISTANT_ENGINE_CODEX
        if value in ("claude", ASSISTANT_ENGINE_CLAUDE):
            return ASSISTANT_ENGINE_CLAUDE
        if value in ("", ASSISTANT_ENGINE_CODEBUDDY):
            continue
        for kind in assistant_cli_engines():
            if kind.lower() == value:
                return kind
    return ""


def assistant_engine_switch_refusal(locked: str, model: str) -> str:
    engine, _ident = assistant_model_engine(model)
    if locked == "" or locked == engine:
        return ""
    return (
        f"这个对话由 {assistant_engine_label(locked)} 回复，不能中途切换 CLI；"
        f"请新建对话后使用 {assistant_engine_label(engine)}"
    )


def assistant_model_unspecified(model: str) -> bool:
    return fm.assistant_model_unspecified(model)


def _chat_user(handler: Any, stored: Any) -> tuple[Any, list[str] | None, bool]:
    method = getattr(handler, "assistant_chat_user", None)
    if callable(method):
        return method(stored)
    return AssistantSponsorMixin.assistant_chat_user(handler, stored)


def assistant_allowed_model(model_id: str, catalog: Any) -> str:
    from .assistant_models import assistant_allowed_model as allowed_model

    return allowed_model(model_id, catalog)


def assistant_allowed_user_model(model_id: str, catalog: Any, user: Any) -> str:
    engine, model = assistant_model_engine(model_id)
    if engine == ASSISTANT_ENGINE_CODEBUDDY:
        unavailable = bool(getattr(catalog, "code_buddy_discovery_unavailable", False))
        use_requested = (
            unavailable
            and not fm.code_buddy_is_default_model(model)
            and assistant_valid_engine_model(model)
        )
        if not use_requested:
            model = assistant_allowed_model(model, catalog)
        if assistant_model_has_engine_prefix(model):
            return ASSISTANT_ENGINE_CODEBUDDY + ":" + model
        return model
    key, _base = assistant_engine_credential(user, engine)
    default = getattr(catalog, "default", "") if not isinstance(catalog, dict) else catalog.get("default", "")
    if key == "" or not assistant_valid_engine_model(model):
        return str(default or "")
    return engine + ":" + model


def assistant_turn_catalog_model(requested: str, catalog: Any, user: Any, exact: bool) -> str:
    model = assistant_allowed_user_model(requested, catalog, user)
    engine, ident = assistant_model_engine(requested)
    use_default = (
        ident == ""
        or ident == ASSISTANT_DEFAULT_MODEL
        or (engine == ASSISTANT_ENGINE_CODEBUDDY and fm.code_buddy_is_default_model(ident))
    )
    if exact and not use_default:
        selected_engine, selected_id = assistant_model_engine(model)
        if selected_engine != engine or selected_id != ident:
            raise ValueError(f"模型 {ident} 已不在当前目录，请重新选择模型")
    return model


def assistant_scheduled_model(model_id: str, catalog: Any) -> str:
    engine, model = assistant_model_engine(model_id)
    if assistant_valid_engine_model(model):
        if engine != ASSISTANT_ENGINE_CODEBUDDY or (
            model == ASSISTANT_DEFAULT_MODEL and assistant_model_has_engine_prefix(model_id)
        ):
            return engine + ":" + model
        return model
    return assistant_allowed_model(model_id, catalog)


def assistant_saved_models(user: Any, engine: str) -> list[AssistantDiscoveredModel]:
    listed: list[AssistantDiscoveredModel] = []
    for model in assistant_engine_custom_models(user, engine):
        model_id = _model_field(model, "id", "") or ""
        if model_id == ASSISTANT_DEFAULT_MODEL or not assistant_valid_engine_model(model_id):
            continue
        listed.append(
            AssistantDiscoveredModel(
                id=model_id,
                name=_model_field(model, "name", "") or "",
                efforts=dict(_model_field(model, "efforts", None) or {}),
                default_effort=_model_field(model, "default_effort", "defaultEffort", "") or "",
                reasoning_efforts=_model_field(model, "reasoning_efforts", "reasoningEfforts", None),
                discovered_reasoning_efforts=_model_field(
                    model, "discovered_reasoning_efforts", "discoveredReasoningEfforts", None
                ),
            )
        )
    return listed


def _model_field(model: Any, *names: str, default: Any = None) -> Any:
    if isinstance(model, dict):
        for name in names:
            if name in model:
                return model[name]
        return default
    for name in names:
        if hasattr(model, name):
            return getattr(model, name)
    return default


def assistant_uses_builtin_models(user: Any, engine: str) -> bool:
    _key, base_url = assistant_engine_credential(user, engine)
    return base_url == "" and not (engine == "agy" and antigravity_uses_custom_endpoint(user))


def assistant_discovered_models_for(ctx: Any, user: Any, engine: str) -> AssistantModelDiscovery:
    key, base_url = assistant_engine_credential(user, engine)
    protocol = assistant_engine_protocol(user, engine)
    result = AssistantModelDiscovery(models=assistant_saved_models(user, engine))
    if not result.models and key and base_url:
        if assistant_engine_anthropic_models(engine, protocol):
            protocol = "messages"
        models, unavailable = cached_assistant_engine_discovery(ctx, engine, protocol, key, base_url)
        result.models = models
        result.enterprise_unavailable = unavailable
    if engine == "cursor" and key and not _cursor_models_customized(user, engine):
        fresh, pending = cached_cursor_models(key)
        if fresh:
            result.models = fresh
        result.cursor_pending = pending
    return result


def _cursor_models_customized(user: Any, engine: str) -> bool:
    credentials = getattr(user, "agent_cli_credentials", None) or {}
    cred = credentials.get(engine) if isinstance(credentials, dict) else None
    return bool(_model_field(cred, "models_customized", "ModelsCustomized", default=False))


def assistant_models_for_engine(
    ctx: Any, user: Any, engine: str, runner_login: bool = False
) -> tuple[list[AssistantModel], bool]:
    listed: list[AssistantDiscoveredModel] = []
    pending = False
    if runner_login:
        listed = assistant_saved_models(user, engine)
    else:
        discovery = assistant_discovered_models_for(ctx, user, engine)
        listed = discovery.models
        pending = discovery.cursor_pending
    if not listed and (runner_login or assistant_uses_builtin_models(user, engine)):
        listed = assistant_engine_builtin_models(engine)
    _key, base_url = assistant_engine_credential(user, engine)
    catalog = cli_models_of(listed)
    models: list[AssistantModel] = []
    for item in listed:
        model_id = _model_field(item, "id", "") or ""
        if not model_id or model_id == ASSISTANT_DEFAULT_MODEL:
            continue
        name = (_model_field(item, "name", "") or "").strip() or model_id
        models.append(
            AssistantModel(
                id=model_id,
                name=name,
                family=assistant_model_family(model_id, engine),
                engine=engine,
                efforts=assistant_model_efforts_for_base_url(engine + ":" + model_id, catalog, base_url),
            )
        )
    return models, pending


def assistant_engine_models(
    ctx: Any, user: Any, runner_login: dict[str, bool] | None = None
) -> tuple[list[AssistantModel], bool]:
    runner_login = runner_login or {}
    models: list[AssistantModel] = []
    cursor_pending = False
    for engine in assistant_cli_engines():
        key, _base = assistant_engine_credential(user, engine)
        if key == "" and not runner_login.get(engine) and not assistant_saved_models(user, engine):
            continue
        listed, pending = assistant_models_for_engine(ctx, user, engine, bool(runner_login.get(engine)))
        cursor_pending = cursor_pending or pending
        for model in listed:
            model.id = engine + ":" + model.id
            models.append(model)
    return models, cursor_pending


@dataclass
class _DiscoveryEntry:
    models: list[AssistantDiscoveredModel]
    expires: float
    unavailable: bool = False


_discovery_cache: dict[str, _DiscoveryEntry] = {}
_discovery_lock = threading.Lock()


def assistant_discovery_key(engine: str, protocol: str, api_key: str, base_url: str) -> str:
    raw = engine + "\x00" + protocol + "\x00" + base_url + "\x00" + api_key
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def invalidate_assistant_engine_discovery_cache(user: Any) -> None:
    with _discovery_lock:
        for engine in [ASSISTANT_ENGINE_CODEBUDDY, *assistant_cli_engines()]:
            key, base_url = assistant_engine_credential(user, engine)
            if key == "" or base_url == "":
                continue
            protocol = assistant_engine_protocol(user, engine)
            if assistant_engine_anthropic_models(engine, protocol):
                protocol = "messages"
            _discovery_cache.pop(assistant_discovery_key(engine, protocol, key, base_url), None)


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    for name in ("cancelled", "is_cancelled", "is_canceled"):
        value = getattr(ctx, name, None)
        try:
            if callable(value) and value():
                return True
            if value is True:
                return True
        except Exception:
            pass
    return False


def cached_assistant_engine_discovery(
    ctx: Any, engine: str, protocol: str, api_key: str, base_url: str
) -> tuple[list[AssistantDiscoveredModel], bool]:
    cache_key = assistant_discovery_key(engine, protocol, api_key, base_url)
    now = time.time()
    with _discovery_lock:
        entry = _discovery_cache.get(cache_key)
        if entry is not None and now < entry.expires:
            return list(entry.models), entry.unavailable
    models: list[AssistantDiscoveredModel] = []
    error: Exception | None = None
    unavailable = False
    try:
        if engine == ASSISTANT_ENGINE_CODEBUDDY and _uses_enterprise_endpoint(protocol):
            models = discover_enterprise_code_buddy_models(api_key, base_url)
        elif protocol == "gemini":
            models = discover_gemini_models(api_key, base_url)
        else:
            result = assistant_engine_discover(
                ctx, engine, protocol == "messages", api_key, base_url
            )
            if asyncio.iscoroutine(result):
                result = asyncio.get_event_loop().run_until_complete(result)
            models = list(result or [])
    except Exception as exc:
        error = exc
        unavailable = isinstance(exc, CodeBuddyEnterpriseCatalogUnavailable)
    ttl = ASSISTANT_DISCOVERY_TTL
    if error is not None or not models:
        models, ttl = [], ASSISTANT_DISCOVERY_FAILURE_TTL
    if not _ctx_cancelled(ctx):
        with _discovery_lock:
            _discovery_cache[cache_key] = _DiscoveryEntry(
                models=list(models), expires=now + ttl, unavailable=unavailable
            )
    return list(models), unavailable


_cursor_cache: dict[str, _DiscoveryEntry] = {}
_cursor_inflight: set[str] = set()
_cursor_lock = threading.Lock()


def _cursor_key(api_key: str) -> str:
    return hashlib.sha256(("cursor\x00" + api_key).encode("utf-8")).hexdigest()


def cached_cursor_models(api_key: str) -> tuple[list[AssistantDiscoveredModel], bool]:
    cache_key = _cursor_key(api_key)
    stale: list[AssistantDiscoveredModel] = []
    now = time.time()
    with _cursor_lock:
        entry = _cursor_cache.get(cache_key)
        if entry is not None:
            if now < entry.expires:
                return list(entry.models), False
            stale = list(entry.models)
        running = cache_key in _cursor_inflight
        if not running:
            _cursor_inflight.add(cache_key)
    if not running:
        discover = assistant_cursor_models

        def _refresh() -> None:
            try:
                found = discover(None, api_key)
                if asyncio.iscoroutine(found):
                    found = asyncio.get_event_loop().run_until_complete(found)
                models: list[AssistantDiscoveredModel] = []
                for model in found or []:
                    model_id = _model_field(model, "id", "") or ""
                    if not assistant_valid_engine_model(model_id):
                        continue
                    models.append(
                        AssistantDiscoveredModel(
                            id=model_id,
                            name=_model_field(model, "name", "") or "",
                            efforts=dict(_model_field(model, "efforts", None) or {}),
                            default_effort=_model_field(
                                model, "default_effort", "defaultEffort", ""
                            )
                            or "",
                        )
                    )
                ttl = ASSISTANT_DISCOVERY_TTL
                if not models:
                    models, ttl = stale, ASSISTANT_DISCOVERY_FAILURE_TTL
                with _cursor_lock:
                    _cursor_cache[cache_key] = _DiscoveryEntry(models=models, expires=time.time() + ttl)
            except Exception:
                with _cursor_lock:
                    _cursor_cache[cache_key] = _DiscoveryEntry(
                        models=stale, expires=time.time() + ASSISTANT_DISCOVERY_FAILURE_TTL
                    )
            finally:
                with _cursor_lock:
                    _cursor_inflight.discard(cache_key)

        threading.Thread(target=_refresh, daemon=True).start()
    return stale, True


def cursor_catalog_equal(a: list[Any], b: list[Any]) -> bool:
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        xid = _model_field(x, "id", "") or ""
        yid = _model_field(y, "id", "") or ""
        xname = _model_field(x, "name", "") or ""
        yname = _model_field(y, "name", "") or ""
        if xid != yid:
            return False
        if not (
            xname == yname
            or (xname == xid and yname == "")
            or (yname == yid and xname == "")
        ):
            return False
        if (
            (_model_field(x, "default_effort", "defaultEffort", "") or "")
            != (_model_field(y, "default_effort", "defaultEffort", "") or "")
        ):
            return False
        if (_model_field(x, "efforts", None) or {}) != (_model_field(y, "efforts", None) or {}):
            return False
    return True


def assistant_cursor_catalog(user: Any) -> list[Any]:
    try:
        from .assistant_effort import assistant_cursor_catalog as cursor_catalog

        return cursor_catalog(user)
    except Exception:
        return []


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _http_get(
    url: str, headers: dict[str, str], timeout: float, max_bytes: int
) -> tuple[int, bytes]:
    request = urllib.request.Request(url, method="GET")
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            status = response.status
            body = response.read(max_bytes + 1)
            return status, body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(max_bytes + 1)
        except Exception:
            body = b""
        return int(exc.code), body
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ConnectionError(str(reason)) from exc


def _parse_json_body(body: bytes) -> Any:
    return json.loads(body.decode("utf-8"))


def discover_assistant_engine_models(
    ctx: Any, engine: str, anthropic: bool, api_key: str, base_url: str
) -> list[AssistantDiscoveredModel]:
    auth_mode = ""
    if engine == ASSISTANT_ENGINE_CLAUDE:
        try:
            from hhcortex.domain import user as user_domain

            api_key, auth_mode = user_domain.split_claude_code_credential(api_key)
            if auth_mode == user_domain.ClaudeCodeAuthBearer and api_key == "":
                raise user_domain.ErrInvalidClaudeCodeBearerCredential()
        except ImportError:  # pragma: no cover - domain always present
            auth_mode = ""
    return discover_assistant_engine_models_with_client(
        ctx, anthropic, auth_mode, api_key, base_url
    )


def discover_assistant_engine_models_with_client(
    ctx: Any,
    anthropic: bool,
    auth_mode: str,
    api_key: str,
    base_url: str,
    timeout: float = 10.0,
) -> list[AssistantDiscoveredModel]:
    endpoint = base_url.rstrip("/")
    if anthropic:
        endpoint = endpoint + "/models" if endpoint.endswith("/v1") else endpoint + "/v1/models"
    else:
        endpoint += "/models"
    if not endpoint.startswith(("https://", "http://")):
        raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
    schemes = ["bearer"]
    anthropic_base = base_url.rstrip("/") == ASSISTANT_ANTHROPIC_API_BASE
    if auth_mode == "api-key" or (auth_mode == "" and anthropic and anthropic_base):
        schemes = ["x-api-key"]
    elif auth_mode == "" and anthropic:
        schemes = ["bearer", "x-api-key"]
    last_error: Exception | None = None
    for scheme in schemes:
        try:
            return discover_assistant_engine_model_pages(
                ctx, endpoint, anthropic, scheme, api_key, timeout=timeout
            )
        except AssistantModelListAuthError as exc:
            last_error = exc
            continue
        except Exception:
            raise
    if last_error is not None:
        raise last_error
    return []


def assistant_model_list_page_url(endpoint: str, anthropic: bool, cursor: str) -> str:
    parsed = urllib.parse.urlsplit(endpoint)
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    if anthropic:
        query["limit"] = str(ASSISTANT_MODEL_PAGE_LIMIT)
    if cursor != "":
        query["after_id"] = cursor
    encoded = urllib.parse.urlencode(sorted(query.items()))
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, encoded, parsed.fragment))


def discover_assistant_engine_model_pages(
    ctx: Any,
    endpoint: str,
    anthropic: bool,
    scheme: str,
    api_key: str,
    timeout: float = 10.0,
) -> list[AssistantDiscoveredModel]:
    del ctx
    out: list[AssistantDiscoveredModel] = []
    seen: set[str] = set()
    seen_cursors: set[str] = set()
    cursor = ""
    page = 1
    while True:
        page_url = assistant_model_list_page_url(endpoint, anthropic, cursor)
        headers: dict[str, str] = {}
        if anthropic:
            headers["anthropic-version"] = "2023-06-01"
        if scheme == "bearer":
            headers["Authorization"] = "Bearer " + api_key
        else:
            headers["x-api-key"] = api_key
        try:
            status, body = _http_get(page_url, headers, timeout, ASSISTANT_MODEL_LIST_MAX_BYTES)
        except ConnectionError as exc:
            raise RuntimeError(f"无法连接 {endpoint}：{exc}") from exc
        if 300 <= status < 400:
            raise RuntimeError(f"{endpoint} 返回重定向 HTTP {status}，已拒绝跟随跳转")
        if len(body) > ASSISTANT_MODEL_LIST_MAX_BYTES:
            raise RuntimeError(f"{endpoint} 的模型列表页超过 {ASSISTANT_MODEL_LIST_MAX_BYTES} 字节")
        if status in (401, 403):
            message = f"{endpoint} 拒绝了 API Key（HTTP {status}）"
            if page == 1 and not out:
                raise AssistantModelListAuthError(message)
            raise RuntimeError(f"{endpoint} 在第 {page} 页拒绝了 API Key（HTTP {status}）")
        if status != 200:
            raise RuntimeError(f"{endpoint} 返回 HTTP {status}")
        try:
            payload = _parse_json_body(body)
            if not isinstance(payload, dict):
                raise TypeError("not an object")
        except Exception as exc:
            raise RuntimeError(f"{endpoint} 返回的不是模型列表") from exc
        items = payload.get("data")
        data = items if isinstance(items, list) else []
        for raw_item in data:
            if not isinstance(raw_item, dict):
                continue
            model_id = str(raw_item.get("id", "") or "").strip()
            if not assistant_valid_engine_model(model_id) or model_id in seen:
                continue
            seen.add(model_id)
            name = str(raw_item.get("display_name", "") or "").strip()
            if name == "":
                name = str(raw_item.get("name", "") or "").strip()
            efforts = raw_item.get("reasoningEfforts")
            if efforts is None:
                efforts = raw_item.get("supported_reasoning_efforts")
            if efforts is not None:
                efforts = [str(value) for value in efforts] if isinstance(efforts, list) else None
            out.append(
                AssistantDiscoveredModel(
                    id=model_id,
                    name=name[:64],
                    discovered_reasoning_efforts=efforts,
                )
            )
            if len(out) > ASSISTANT_DISCOVERY_SAFETY_MAX_MODELS:
                raise RuntimeError(
                    f"{endpoint} 返回的模型超过防御上限 {ASSISTANT_DISCOVERY_SAFETY_MAX_MODELS}"
                )
        nxt = str(payload.get("last_id", "") or "").strip()
        has_more = bool(payload.get("has_more", False))
        if not has_more:
            return out
        if nxt == "":
            raise RuntimeError(f"{endpoint} 声明还有更多模型但未返回分页游标")
        if nxt in seen_cursors:
            raise RuntimeError(f"{endpoint} 返回了重复的分页游标 {json.dumps(nxt)}")
        if page >= ASSISTANT_DISCOVERY_MAX_PAGES:
            raise RuntimeError(f"{endpoint} 的模型分页超过 {ASSISTANT_DISCOVERY_MAX_PAGES} 页")
        seen_cursors.add(nxt)
        cursor = nxt
        page += 1


def gemini_models_page_url(base_url: str, page_token: str) -> str:
    parsed = urllib.parse.urlsplit(base_url + "/v1beta/models")
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    query["pageSize"] = str(ASSISTANT_MODEL_PAGE_LIMIT)
    if page_token != "":
        query["pageToken"] = page_token
    encoded = urllib.parse.urlencode(sorted(query.items()))
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, encoded, parsed.fragment))


def discover_gemini_models(api_key: str, base_url: str) -> list[AssistantDiscoveredModel]:
    try:
        from hhcortex.domain import user as user_domain

        base_url = user_domain.normalize_antigravity_gemini_base_url(base_url)
        default_base = user_domain.GeminiAPIBaseURL
    except Exception:
        base_url = (base_url or "").strip()
        default_base = "https://generativelanguage.googleapis.com"
    if base_url == "":
        base_url = default_base
    return discover_gemini_models_with_client(api_key, base_url)


def discover_gemini_models_with_client(
    key: str, base_url: str, timeout: float = 10.0
) -> list[AssistantDiscoveredModel]:
    models: list[AssistantDiscoveredModel] = []
    seen: set[str] = set()
    seen_tokens: set[str] = set()
    page_token = ""
    page = 1
    while True:
        page_url = gemini_models_page_url(base_url, page_token)
        try:
            status, body = _http_get(
                page_url, {"x-goog-api-key": key}, timeout, ASSISTANT_MODEL_LIST_MAX_BYTES
            )
        except ConnectionError as exc:
            raise RuntimeError(str(exc)) from exc
        if 300 <= status < 400:
            raise RuntimeError(f"Gemini 模型接口返回重定向 HTTP {status}，已拒绝跟随跳转")
        if len(body) > ASSISTANT_MODEL_LIST_MAX_BYTES:
            raise RuntimeError(
                f"Gemini 模型接口的单页响应超过 {ASSISTANT_MODEL_LIST_MAX_BYTES} 字节"
            )
        if status != 200:
            raise RuntimeError(f"Gemini 模型接口返回 HTTP {status}")
        payload = _parse_json_body(body)
        if not isinstance(payload, dict):
            raise RuntimeError("Gemini 模型接口返回了无效的 JSON")
        items = payload.get("models")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "") or "")
            model_id = name.removeprefix("models/")
            methods = item.get("supportedGenerationMethods") or []
            if (
                not assistant_valid_engine_model(model_id)
                or "generateContent" not in methods
                or model_id in seen
            ):
                continue
            seen.add(model_id)
            models.append(
                AssistantDiscoveredModel(id=model_id, name=str(item.get("displayName", "") or ""))
            )
            if len(models) > ASSISTANT_DISCOVERY_SAFETY_MAX_MODELS:
                raise RuntimeError(
                    f"Gemini 模型接口返回的模型超过防御上限 {ASSISTANT_DISCOVERY_SAFETY_MAX_MODELS}"
                )
        nxt = str(payload.get("nextPageToken", "") or "").strip()
        if nxt == "":
            return models
        if nxt in seen_tokens:
            raise RuntimeError(f"Gemini 模型接口返回了重复的分页游标 {json.dumps(nxt)}")
        if page >= ASSISTANT_DISCOVERY_MAX_PAGES:
            raise RuntimeError(f"Gemini 模型分页超过 {ASSISTANT_DISCOVERY_MAX_PAGES} 页")
        seen_tokens.add(nxt)
        page_token = nxt
        page += 1


def discover_enterprise_code_buddy_models(api_key: str, base_url: str) -> list[AssistantDiscoveredModel]:
    base_url = (base_url or "").strip()
    if base_url == "":
        try:
            from hhcortex.domain import user as user_domain

            raise user_domain.ErrCodeBuddyEnterpriseEndpointRequired()
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("CodeBuddy enterprise endpoint required") from exc
    try:
        from hhcortex.domain import user as user_domain

        if not user_domain.valid_cli_base_url(base_url):
            raise ValueError("Base URL 必须为 HTTP(S) 服务地址，不能包含账号密码、查询参数或片段")
    except ImportError:  # pragma: no cover
        pass
    url = base_url.rstrip("/") + "/v3/config"
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer " + api_key,
        "X-Api-Key": api_key,
    }
    try:
        status, body = _http_get(url, headers, 10.0, 4 << 20)
    except Exception as exc:
        raise CodeBuddyEnterpriseCatalogUnavailable("无法连接 CodeBuddy 企业服务") from exc
    if status != 200:
        message = f"CodeBuddy 企业配置接口返回 HTTP {status}"
        if 500 <= status < 600:
            raise CodeBuddyEnterpriseCatalogUnavailable(message)
        raise RuntimeError(message)
    try:
        payload = _parse_json_body(body)
    except Exception as exc:
        raise RuntimeError("CodeBuddy 企业服务返回了无效的模型配置") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        data = {}
    raw_models = data.get("models") if isinstance(data.get("models"), list) else []
    names: dict[str, str] = {}
    ids: list[str] = []
    for model in raw_models:
        if not isinstance(model, dict):
            continue
        model_id = str(model.get("id", "") or "").strip()
        ids.append(model_id)
        names[model_id] = str(model.get("name", "") or "").strip()
    agents = data.get("agents") if isinstance(data.get("agents"), list) else []
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        models = agent.get("models")
        if agent.get("name") == "cli" and isinstance(models, list) and models:
            ids = [str(value) for value in models]
            break
    out: list[AssistantDiscoveredModel] = []
    seen: set[str] = set()
    for raw in ids:
        model_id = str(raw or "").strip()
        if (
            fm.code_buddy_is_default_model(model_id)
            or not assistant_valid_engine_model(model_id)
            or model_id in seen
        ):
            continue
        seen.add(model_id)
        out.append(AssistantDiscoveredModel(id=model_id, name=names.get(model_id, "")))
        if len(out) == CODE_BUDDY_ENTERPRISE_MODEL_LIMIT:
            break
    return out


async def discover_approval_review_api_models(
    protocol: str, api_key: str, base_url: str, timeout: float = 10.0
) -> list[AssistantDiscoveredModel]:
    return await asyncio.to_thread(
        discover_approval_review_api_models_sync, protocol, api_key, base_url, timeout
    )


def discover_approval_review_api_models_sync(
    protocol: str, api_key: str, base_url: str, timeout: float = 10.0
) -> list[AssistantDiscoveredModel]:
    base_url = (base_url or "").strip()
    if protocol == "messages":
        if base_url == "":
            base_url = ASSISTANT_ANTHROPIC_API_BASE
        return discover_assistant_engine_models_with_client(
            None, True, "", api_key, base_url, timeout=timeout
        )
    if protocol in ("chat", "responses"):
        if base_url == "":
            base_url = "https://api.openai.com/v1"
        return discover_assistant_engine_models_with_client(
            None, False, "", api_key, base_url, timeout=timeout
        )
    if protocol == "gemini":
        if base_url == "":
            base_url = "https://generativelanguage.googleapis.com"
        base_url = base_url.rstrip("/").removesuffix("/v1beta")
        return discover_gemini_models_with_client(api_key, base_url, timeout=timeout)
    raise ValueError(f"不支持的接口协议：{protocol}")


@dataclass
class AssistantEngineState:
    history_revision: int = 0
    engine: str = ASSISTANT_ENGINE_CODEBUDDY
    session_id: str = ""
    unstarted: bool = False
    workspace_repository_hash: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.history_revision:
            out["historyRevision"] = self.history_revision
        out["engine"] = self.engine
        out["sessionId"] = self.session_id
        if self.unstarted:
            out["unstarted"] = True
        if self.workspace_repository_hash != "":
            out["workspaceRepositoryHash"] = self.workspace_repository_hash
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantEngineState:
        if not isinstance(data, dict):
            return cls()
        history_revision = data.get("historyRevision", 0)
        try:
            revision = int(history_revision or 0)
        except (TypeError, ValueError):
            return cls()
        return cls(
            history_revision=revision,
            engine=str(data.get("engine", "") or ""),
            session_id=str(data.get("sessionId", "") or ""),
            unstarted=bool(data.get("unstarted", False)),
            workspace_repository_hash=str(data.get("workspaceRepositoryHash", "") or ""),
        )


def read_assistant_engine_state(root: str) -> AssistantEngineState:
    path = Path(root) / "engine.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return AssistantEngineState()
    if not isinstance(raw, dict):
        return AssistantEngineState()
    state = AssistantEngineState.from_wire(raw)
    if state.engine == "":
        return AssistantEngineState()
    return state


def write_assistant_engine_state(root: str, state: AssistantEngineState) -> None:
    Path(root).mkdir(parents=True, exist_ok=True)
    path = Path(root) / "engine.json"
    data = json.dumps(state.to_wire(), ensure_ascii=False, separators=(",", ":"))
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    with open(path, "wb") as handle:
        handle.write(data.encode("utf-8"))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def assistant_supports_runner_login(engine: str) -> bool:
    try:
        from hhcortex.domain import runner as runner_domain

        return bool(runner_domain.supports_runner_login(engine))
    except Exception:
        return (engine or "").strip().lower() in ("codex", "claude-code", "agy")


def runner_uses_local_login(runner: Any, engine: str) -> bool:
    if not assistant_supports_runner_login(engine):
        return False
    fn = getattr(runner, "runtime_auth_mode", None)
    if callable(fn):
        try:
            return str(fn(engine) or "") == "local"
        except Exception:
            pass
    runtimes = getattr(runner, "runtimes", None) or []
    if isinstance(runtimes, dict):
        raw = runtimes.get(engine)
        if isinstance(raw, dict):
            return str(raw.get("auth_mode", raw.get("authMode", "")) or "") == "local"
        return str(getattr(raw, "auth_mode", "") or "") == "local"
    for item in runtimes:
        provider = str(getattr(item, "provider", "") or "")
        if provider.lower() == (engine or "").strip().lower():
            return str(getattr(item, "auth_mode", "") or "") == "local"
    return (engine or "").strip().lower() != "codebuddy"


def first_non_empty(*values: str) -> str:
    for value in values:
        if (value or "").strip() != "":
            return value
    return ""


def assistant_request_model(executor: str, model: str) -> str:
    model = (model or "").strip()
    if assistant_model_has_engine_prefix(model):
        return model
    executor_id = (executor or "").strip() or ASSISTANT_ENGINE_CODEBUDDY
    if executor_id == ASSISTANT_ENGINE_CODEX:
        return ASSISTANT_ENGINE_CODEX + ":" + model
    if executor_id in ("claude", ASSISTANT_ENGINE_CLAUDE):
        return ASSISTANT_ENGINE_CLAUDE + ":" + model
    if _is_agent_cli(executor):
        return (executor or "").strip() + ":" + model
    return model


def parse_cursor_models(output: str) -> list[Any]:
    from hhcortex.domain.models import CLIModel

    models: list[Any] = []
    for line in (output or "").split("\n"):
        line = " ".join((line.replace("\u200b", "")).split())
        match = _CURSOR_MODEL_LINE.match(line)
        if match is not None:
            name = match.group(2).removesuffix(" (default)")
            models.append(CLIModel(id=match.group(1), name=name))
    return models


def cursor_agent_models(ctx: Any, api_key: str) -> list[Any]:
    from .assistant_engine_cli import (
        AssistantCLIMissingError,
        assistant_engine_bin,
        resolve_assistant_engine_bin,
    )

    try:
        binary = resolve_assistant_engine_bin("cursor")
    except AssistantCLIMissingError:
        if callable(assistant_engine_bin):
            binary = assistant_engine_bin("cursor")
        else:
            raise
    home = tempfile.mkdtemp(prefix="agentflow-cursor-models-")
    env: dict[str, str] = {
        "HOME": home,
        "CURSOR_API_KEY": api_key,
        "NO_COLOR": "1",
        "CI": "1",
    }
    for name in (
        "PATH",
        "LANG",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "https_proxy",
        "http_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    ):
        if name in os.environ:
            env[name] = os.environ[name]
    timeout = 30.0
    remaining = getattr(ctx, "remaining_seconds", None)
    if callable(remaining):
        try:
            timeout = max(0.0, min(timeout, float(remaining())))
        except Exception:
            pass
    try:
        completed = subprocess.run(
            [binary, "models"],
            cwd=home,
            env=env,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Cursor CLI 响应超时") from exc
    except OSError as exc:
        raise RuntimeError(f"cursor-agent models 退出：{exc}") from exc
    finally:
        try:
            import shutil

            shutil.rmtree(home, ignore_errors=True)
        except Exception:
            pass
    output = (completed.stdout or b"").decode("utf-8", errors="replace") + (
        completed.stderr or b""
    ).decode("utf-8", errors="replace")
    if completed.returncode != 0:
        lowered = output.lower()
        if "unauthorized" in lowered or "401" in output:
            from .assistant_engine_cli import AssistantCredentialError

            raise AssistantCredentialError(engine="cursor")
        raise RuntimeError(f"cursor-agent models 退出：exit status {completed.returncode}")
    try:
        from hhcortex.runtime import cursor_models as rt_cursor_models

        return rt_cursor_models.fold_cursor_cli_models(parse_cursor_models(output))
    except Exception:
        return parse_cursor_models(output)


assistant_engine_discover: Any = discover_assistant_engine_models
assistant_cursor_models: Any = cursor_agent_models


class AssistantEnginesMixin:
    """Engine selection helpers attached to AssistantHandlers."""

    def assistant_chat_request_model(self, req: Any, saved: Any, user: Any) -> str:
        model = str(_model_field(req, "model", default="") or "").strip()
        executor = str(_model_field(req, "executor", default="") or "").strip()
        saved_model = str(_model_field(saved, "model", default="") or "")
        saved_executor = str(_model_field(saved, "executor", default="") or "")
        if executor != "":
            if executor == ASSISTANT_ENGINE_CODEBUDDY and not assistant_model_has_engine_prefix(model):
                return ASSISTANT_ENGINE_CODEBUDDY + ":" + model.strip()
            return assistant_request_model(executor, model)
        if assistant_model_has_engine_prefix(model):
            return model
        if saved_model != "" or saved_executor != "":
            if assistant_model_unspecified(model):
                return assistant_request_model(saved_executor, saved_model)
            engine, _ident = assistant_model_engine(saved_model)
            return assistant_request_model(first_non_empty(saved_executor, engine), model)
        if assistant_model_unspecified(model):
            preferred = fm.personal_default_model(user)
            if preferred != "":
                return preferred
        _user_ctx, shared, available = _chat_user(self, user)
        if available and (not shared or assistant_model_unspecified(model) or model in shared):
            return model
        if assistant_model_unspecified(model):
            try:
                resolved, _err = fm.resolve_feature_model(user, ""), None
            except Exception as exc:
                resolved, _err = "", exc
            return str(resolved or "")
        matched = ""
        for engine in assistant_cli_engines():
            key, _base = assistant_engine_credential(user, engine)
            if key == "":
                continue
            for entry in assistant_saved_models(user, engine):
                if entry.id == model:
                    if matched != "":
                        return model
                    matched = engine
                    break
        return assistant_request_model(matched, model)

    def assistant_turn_user(
        self, stored: Any, model: str, runner_login: bool
    ) -> tuple[Any, str, str]:
        engine, ident = assistant_model_engine(model)
        if engine != ASSISTANT_ENGINE_CODEBUDDY:
            if ident == "":
                ident = ASSISTANT_DEFAULT_MODEL
            if not assistant_valid_engine_model(ident):
                return stored, "", "模型 ID 无效"
            key, _base = assistant_engine_credential(stored, engine)
            if not runner_login and key == "":
                return stored, "", assistant_engine_missing_key(engine)
            return stored, engine + ":" + ident, ""
        user, shared, ok = _chat_user(self, stored)
        if not ok:
            if assistant_model_unspecified(model):
                return stored, "", fm.FEATURE_CREDENTIALS_ERROR
            if not assistant_model_has_engine_prefix(model):
                return (
                    stored,
                    "",
                    "请指定执行器或使用带 CLI 前缀的模型 ID，例如 codex:<model> 或 claude-code:<model>",
                )
            return stored, "", assistant_engine_missing_key(engine)
        if shared:
            if fm.code_buddy_is_default_model(ident):
                ident = ""
            forced, allowed = assistant_sponsored_model_for(shared, ident)
            if not allowed:
                from .assistant_sponsor import err_assistant_sponsored_model

                return stored, "", err_assistant_sponsored_model(shared)
            model = forced
        return user, model, ""

    async def save_cursor_catalog(self, user: Any) -> None:
        repo = getattr(self, "repo", None) or getattr(self, "store", None)
        if repo is None or int(getattr(user, "id", 0) or 0) <= 0:
            return
        if _cursor_models_customized(user, "cursor"):
            return
        key, _base = assistant_engine_credential(user, "cursor")
        if key == "":
            return
        fresh, _pending = cached_cursor_models(key)
        if not fresh:
            return
        try:
            from hhcortex import repo as repo_module

            max_models = int(getattr(repo_module, "MAX_CLI_MODELS", 100))
        except Exception:
            max_models = 100
        if len(fresh) > max_models:
            fresh = fresh[:max_models]
        models = cli_models_of(fresh)
        if cursor_catalog_equal(models, assistant_cursor_catalog(user)):
            return
        try:
            from hhcortex.repo import users as users_repo

            update = users_repo.UserCredentialUpdate(
                agent_cli_credentials={
                    "cursor": users_repo.AgentCLICredentialUpdate(
                        models=models, discovered_for_key=key
                    )
                }
            )
            updater = getattr(repo, "update_user_credentials", None) or getattr(
                repo, "UpdateUserCredentials", None
            )
            if updater is None:
                return
            result = updater(int(getattr(user, "id", 0) or 0), update)
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:
            _logger.info("cursor model catalog save skipped user=%s: %s", getattr(user, "id", 0), exc)


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "ASSISTANT_ANTHROPIC_API_BASE",
    "ASSISTANT_DEFAULT_MODEL",
    "ASSISTANT_DISCOVERY_FAILURE_TTL",
    "ASSISTANT_DISCOVERY_MAX_PAGES",
    "ASSISTANT_DISCOVERY_SAFETY_MAX_MODELS",
    "ASSISTANT_DISCOVERY_TIMEOUT",
    "ASSISTANT_DISCOVERY_TTL",
    "ASSISTANT_ENGINE_CLAUDE",
    "ASSISTANT_ENGINE_CODEBUDDY",
    "ASSISTANT_ENGINE_CODEX",
    "ASSISTANT_MODEL_LIST_MAX_BYTES",
    "ASSISTANT_MODEL_PAGE_LIMIT",
    "CODE_BUDDY_ENTERPRISE_MODEL_LIMIT",
    "AssistantEngineState",
    "AssistantEnginesMixin",
    "AssistantModelListAuthError",
    "CodeBuddyEnterpriseCatalogUnavailable",
    "antigravity_uses_custom_endpoint",
    "assistant_allowed_model",
    "assistant_allowed_user_model",
    "assistant_cli_engines",
    "assistant_conversation_engine",
    "assistant_cursor_catalog",
    "assistant_cursor_models",
    "assistant_discovered_models_for",
    "assistant_discovery_key",
    "assistant_engine_anthropic_models",
    "assistant_engine_builtin_models",
    "assistant_engine_credential",
    "assistant_engine_credential_field",
    "assistant_engine_discover",
    "assistant_engine_label",
    "assistant_engine_missing_key",
    "assistant_engine_models",
    "assistant_engine_options",
    "assistant_engine_protocol",
    "assistant_engine_switch_refusal",
    "assistant_legacy_executor",
    "assistant_model_engine",
    "assistant_model_has_engine_prefix",
    "assistant_model_list_page_url",
    "assistant_model_unspecified",
    "assistant_models_for_engine",
    "assistant_request_model",
    "assistant_saved_models",
    "assistant_scheduled_model",
    "assistant_supports_runner_login",
    "assistant_turn_catalog_model",
    "assistant_uses_builtin_models",
    "assistant_valid_engine_model",
    "cached_assistant_engine_discovery",
    "cached_cursor_models",
    "codeBuddyEnterpriseCatalogUnavailable",
    "cursor_agent_models",
    "cursor_catalog_equal",
    "discover_approval_review_api_models",
    "discover_approval_review_api_models_sync",
    "discover_assistant_engine_model_pages",
    "discover_assistant_engine_models",
    "discover_assistant_engine_models_with_client",
    "discover_enterprise_code_buddy_models",
    "discover_gemini_models",
    "discover_gemini_models_with_client",
    "first_non_empty",
    "gemini_models_page_url",
    "invalidate_assistant_engine_discovery_cache",
    "parse_cursor_models",
    "read_assistant_engine_state",
    "register_routes",
    "runner_uses_local_login",
    "write_assistant_engine_state",
]