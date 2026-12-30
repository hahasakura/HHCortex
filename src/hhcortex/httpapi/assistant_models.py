"""Assistant model catalog and ``GET /api/assistant/models``."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from . import feature_model as fm
from . import gin_helpers as gh
from .assistant_sponsor import (
    ASSISTANT_SPONSORED_MODEL,
    AssistantModel,
    AssistantModelCatalog,
)

ASSISTANT_DEFAULT_MODEL = fm.ASSISTANT_DEFAULT_MODEL
ASSISTANT_CHAT_DEFAULT_MODEL = ASSISTANT_SPONSORED_MODEL
ASSISTANT_ENGINE_CODEBUDDY = fm.ASSISTANT_ENGINE_CODEBUDDY
ASSISTANT_ENGINE_CODEX = fm.ASSISTANT_ENGINE_CODEX
ASSISTANT_ENGINE_CLAUDE = fm.ASSISTANT_ENGINE_CLAUDE
ASSISTANT_SURFACE_SOP_DESIGNER = "sop-designer"

CLI_MODEL_PATTERN = re.compile(r"Currently supported: \(([^)]*)\)")
CLI_MODEL_TTL_SECONDS = 3600.0
CLI_MODEL_RETRY_TTL_SECONDS = 60.0

_cli_model_lock = threading.Lock()
_cli_model_cache: dict[str, dict[str, Any]] = {}
_cli_model_generation = 0


@dataclass
class AssistantDiscoveredModel:
    id: str = ""
    name: str = ""
    efforts: dict[str, str] = field(default_factory=dict)
    default_effort: str = ""
    reasoning_efforts: list[str] | None = None
    discovered_reasoning_efforts: list[str] | None = None


@dataclass
class AssistantModelDiscovery:
    models: list[AssistantDiscoveredModel] = field(default_factory=list)
    cursor_pending: bool = False
    enterprise_unavailable: bool = False


def assistant_cli_engines() -> list[str]:
    return fm.assistant_cli_engines()


def assistant_model_engine(model_id: str) -> tuple[str, str]:
    return fm.assistant_model_engine(model_id)


def code_buddy_is_default_model(model_id: str) -> bool:
    return fm.code_buddy_is_default_model(model_id)


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _model_id(model: Any) -> str:
    if isinstance(model, dict):
        return str(model.get("id", "") or "")
    return str(getattr(model, "id", "") or "")


def _model_field(model: Any, name: str, default: Any = None) -> Any:
    if isinstance(model, dict):
        return model.get(name, default)
    return getattr(model, name, default)


# ---------------------------------------------------------------------------
# Fixed and discovered catalogs


def cli_model_cache_key(environment: str, api_key: str) -> str:
    api_key = (api_key or "").strip()
    if api_key == "":
        return environment
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    return environment + "|" + digest


def parse_code_buddy_models(help_text: str) -> list[str]:
    match = CLI_MODEL_PATTERN.search(help_text or "")
    if match is None:
        return []
    models: list[str] = []
    for raw in match.group(1).split(","):
        model_id = raw.strip()
        if model_id == "" or model_id == "echo" or ":" in model_id:
            continue
        models.append(model_id)
    return models


def _resolve_code_buddy_bin() -> str | None:
    try:
        from . import assistant_engine_cli as engine_cli

        return engine_cli.resolve_assistant_engine_bin(ASSISTANT_ENGINE_CODEBUDDY)[0]
    except Exception:
        try:
            import shutil

            return shutil.which("codebuddy")
        except Exception:
            return None


def discover_code_buddy_models(ctx: Any, environment: str, api_key: str) -> list[str] | None:
    bin_path = _resolve_code_buddy_bin()
    if not bin_path:
        return None
    import tempfile

    try:
        with tempfile.TemporaryDirectory(prefix="hhcortex-models-") as directory:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": directory,
                "CODEBUDDY_CONFIG_DIR": directory,
                "CODEBUDDY_INTERNET_ENVIRONMENT": environment,
            }
            key = (api_key or "").strip()
            if key:
                env["CODEBUDDY_API_KEY"] = key
            completed = subprocess.run(
                [bin_path, "--help"],
                cwd=directory,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if completed.returncode != 0:
                return None
            return parse_code_buddy_models(completed.stdout)
    except Exception:
        return None


# Variable so tests can stub discovery.
discover_cli_models = discover_code_buddy_models


def refresh_cli_models(ctx: Any, environment: str, api_key: str) -> None:
    environment = (environment or "").strip()
    cache_key = cli_model_cache_key(environment, api_key)
    with _cli_model_lock:
        entry = _cli_model_cache.get(cache_key)
        generation = _cli_model_generation
    if entry is not None and time.time() < entry["expires"]:
        return
    discover = globals().get("discover_cli_models", discover_code_buddy_models)
    models = discover(ctx, environment, api_key)
    if models is not None:
        models = list(models)
    with _cli_model_lock:
        if generation != _cli_model_generation:
            return
        entry = _cli_model_cache.get(cache_key, {})
        now = time.time()
        entry["environment"] = environment
        if models is not None:
            entry["models"] = models
            entry["expires"] = now + CLI_MODEL_TTL_SECONDS
        elif now < entry.get("expires", 0):
            return
        else:
            entry.setdefault("models", [])
            entry["expires"] = now + CLI_MODEL_RETRY_TTL_SECONDS
        _cli_model_cache[cache_key] = entry


def forget_cli_models() -> None:
    global _cli_model_generation
    with _cli_model_lock:
        _cli_model_generation += 1
        _cli_model_cache.clear()


async def refresh_official_code_buddy_models(ctx: Any, user: Any) -> None:
    base_url = (_model_field(user, "code_buddy_base_url", "") or "").strip()
    api_key = (_model_field(user, "code_buddy_api_key", "") or "").strip()
    environment = _model_field(user, "code_buddy_internet_environment", "") or ""
    if base_url or not api_key:
        return
    if _uses_enterprise_endpoint(environment):
        return
    refresh_cli_models(ctx, environment, api_key)


def _uses_enterprise_endpoint(environment: str) -> bool:
    value = (environment or "").strip().lower()
    return value not in ("", "international", "global", "official")


def cached_cli_models(environment: str, api_key: str) -> list[str]:
    cache_key = cli_model_cache_key((environment or "").strip(), api_key)
    with _cli_model_lock:
        entry = _cli_model_cache.get(cache_key)
        return list(entry.get("models", [])) if entry else []


def assistant_model_efforts_in(model_id: str, catalog: list[Any] | None = None) -> list[str]:
    engine, ident = assistant_model_engine(model_id)
    supported = _engine_efforts(engine)
    for item in catalog or []:
        if _model_id(item) != ident:
            continue
        configured = _model_field(item, "reasoning_efforts", None)
        if configured is None:
            configured = _model_field(item, "discovered_reasoning_efforts", None)
        if configured is None:
            continue
        advertised = list(configured)
        if engine in ("kimi", "dsh"):
            advertised = ["none" if x == "off" else "thinking" if x == "on" else x for x in advertised]
        return [level for level in supported if level in advertised]
    if engine == ASSISTANT_ENGINE_CODEX:
        return ["low", "medium", "high"]
    if engine == ASSISTANT_ENGINE_CLAUDE:
        return ["low", "medium", "high"]
    if engine == ASSISTANT_ENGINE_CODEBUDDY:
        return _codebuddy_efforts(ident)
    if fm.assistant_model_engine(engine + ":" + ident)[0] != ASSISTANT_ENGINE_CODEBUDDY:
        return supported or ["low", "medium", "high"]
    return _codebuddy_efforts(ident)


def _engine_efforts(engine: str) -> list[str]:
    try:
        from hhcortex.domain import models as domain_models

        levels = getattr(domain_models, "ExecutorEffortLevels", None) or {}
        if isinstance(levels, dict) and engine in levels:
            return list(levels[engine])
    except Exception:
        pass
    return ["low", "medium", "high"]


def _codebuddy_efforts(ident: str) -> list[str]:
    if ident in ("hy4std", "hy4-preview-ioa"):
        return ["high"]
    if ident in ("glm-5.3-ioa", "glm-5.3-flash-ioa", "glm-5.3-flashx", "kimi-k3.1-pro", "kimi-k2.8-preview"):
        return ["low", "high", "max"]
    if ident in (
        "deepseek-v4.1-flash",
        "gpt-6-astra",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "claude-sonnet-5",
        "claude-sonnet-5-1m",
        "claude-opus-5",
        "claude-opus-5.5",
        "claude-haiku-5.5",
        "minimax-m3.1-flash",
    ):
        return ["low", "medium", "high", "xhigh", "max"]
    if ident in ("gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna"):
        return ["low", "medium", "high", "xhigh"]
    return ["low", "medium", "high"]


def assistant_model_efforts_for_base_url(
    model_id: str, catalog: list[Any] | None, base_url: str
) -> list[str]:
    engine, _ident = assistant_model_engine(model_id)
    if base_url and engine == "kimi":
        return []
    return assistant_model_efforts_in(model_id, catalog)


def assistant_fixed_catalog() -> AssistantModelCatalog:
    default_id = os.environ.get("AGENTFLOW_ASSISTANT_MODEL", "").strip()
    if default_id == "":
        default_id = ASSISTANT_DEFAULT_MODEL
    default_name = default_id
    if default_id == ASSISTANT_DEFAULT_MODEL:
        default_name = "CLI 默认模型"
    models = [assistant_listed_model(default_id, default_name, "")]
    seen = {default_id}
    for raw in os.environ.get("AGENTFLOW_ASSISTANT_MODELS", "").split(","):
        item = raw.strip()
        if item != "" and item not in seen:
            models.append(assistant_listed_model(item, item, ""))
            seen.add(item)
    return AssistantModelCatalog(default=default_id, models=models)


def assistant_known_catalog() -> AssistantModelCatalog:
    catalog = assistant_fixed_catalog()
    seen = {m.id for m in catalog.models}
    with _cli_model_lock:
        entries = list(_cli_model_cache.values())
    for entry in entries:
        for model_id in entry.get("models", []):
            if model_id not in seen:
                catalog.models.append(assistant_listed_model(model_id, model_id, ""))
                seen.add(model_id)
    return catalog


def assistant_listed_model(model_id: str, name: str, credits: str) -> AssistantModel:
    return AssistantModel(
        id=model_id,
        name=name,
        family=assistant_model_family(model_id),
        credits=credits,
        efforts=assistant_model_efforts_in(model_id, None),
    )


def assistant_model_family(model_id: str, engine: str = ASSISTANT_ENGINE_CODEBUDDY) -> str:
    ident = (model_id or "").strip().lower()
    if engine == ASSISTANT_ENGINE_CODEBUDDY and ident in (
        "fast-model",
        "balanced-model",
        "primary-model",
        "deep-model",
    ):
        return "codebuddy"
    ident = ident.rsplit("/", 1)[-1]
    if ident.startswith("claude"):
        return "claude"
    if ident.startswith("gpt") or "codex" in ident:
        return "gpt"
    if ident.startswith("glm"):
        return "glm"
    if ident.startswith("gemini"):
        return "gemini"
    if ident == "grok" or ident.startswith(("grok-", "cursor-grok-")):
        return "grok"
    if ident == "muse" or ident.startswith("muse-"):
        return "muse"
    if ident == "composer" or ident.startswith("composer-") or (
        engine == "cursor" and ident in ("auto", "auto-smart")
    ):
        return "cursor"
    if ident == "k3" or ident.startswith(("kimi", "k3-", "k3.")):
        return "kimi"
    if ident.startswith("moonshot"):
        return "moonshot"
    if ident.startswith(("qwen", "qvq")):
        return "qwen"
    if ident.startswith(("doubao", "seed-", "seedream")):
        return "doubao"
    if ident.startswith(("ernie", "wenxin", "qianfan")):
        return "qianfan"
    if ident.startswith("deepseek"):
        return "deepseek"
    if ident.startswith("minimax"):
        return "minimax"
    if ident.startswith("hy") or "hunyuan" in ident:
        return "hunyuan"
    if ident.startswith("mimo"):
        return "mimo"
    return "other"


def assistant_allowed_model(model_id: str, catalog: Any) -> str:
    ident = (model_id or "").strip()
    default = getattr(catalog, "default", "") if not isinstance(catalog, dict) else catalog.get("default", "")
    if ident == "":
        return default
    for model in getattr(catalog, "models", []) or []:
        if _model_id(model) == ident:
            return ident
    return default


def selectable_code_buddy_models(models: list[Any]) -> list[Any]:
    return [model for model in models if not code_buddy_is_default_model(_model_id(model))]


def _load_assistant_models(environment: str, api_key: str) -> AssistantModelCatalog:
    if _uses_enterprise_endpoint(environment):
        return AssistantModelCatalog(default=ASSISTANT_DEFAULT_MODEL, models=[])
    catalog = assistant_fixed_catalog()
    seen = {m.id for m in catalog.models}
    for model_id in cached_cli_models(environment, api_key):
        if model_id not in seen:
            catalog.models.append(assistant_listed_model(model_id, model_id, ""))
            seen.add(model_id)
    return catalog


load_assistant_models = _load_assistant_models


def assistant_chat_catalog(environment: str, api_key: str, shared: list[str] | None) -> AssistantModelCatalog:
    catalog = load_assistant_models(environment, api_key)
    if not shared:
        return catalog
    listed = {m.id for m in catalog.models}
    for model_id in shared:
        if model_id not in listed:
            name = model_id
            if model_id == ASSISTANT_CHAT_DEFAULT_MODEL:
                name = "Deepseek-V4.1-Flash"
            catalog.models.append(assistant_listed_model(model_id, name, ""))
            listed.add(model_id)
    catalog.default = shared[0]
    return catalog


def assistant_catalog_lists(catalog: Any, model_id: str) -> bool:
    return any(_model_id(model) == model_id for model in env_models(catalog))


def env_models(catalog: Any) -> list[Any]:
    if catalog is None:
        return []
    if isinstance(catalog, dict):
        return list(catalog.get("models") or [])
    return list(getattr(catalog, "models", None) or [])


def assistant_discovered_models_for(ctx: Any, user: Any, engine: str) -> AssistantModelDiscovery:
    result = AssistantModelDiscovery(models=_saved_models(user, engine))
    key, base_url = fm.assistant_engine_credential(user, engine)
    if not result.models and key and base_url:
        result.models, result.enterprise_unavailable = _cached_engine_discovery(ctx, engine, key, base_url)
    return result


def _saved_models(user: Any, engine: str) -> list[AssistantDiscoveredModel]:
    out: list[AssistantDiscoveredModel] = []
    for model in fm.assistant_engine_custom_models(user, engine):
        model_id = _model_id(model)
        if model_id != ASSISTANT_DEFAULT_MODEL and fm.assistant_valid_engine_model(model_id):
            out.append(
                AssistantDiscoveredModel(
                    id=model_id,
                    name=_model_field(model, "name", "") or "",
                    efforts=dict(_model_field(model, "efforts", None) or {}),
                    default_effort=_model_field(model, "default_effort", "") or "",
                    reasoning_efforts=_model_field(model, "reasoning_efforts", None),
                    discovered_reasoning_efforts=_model_field(model, "discovered_reasoning_efforts", None),
                )
            )
    return out


_discovery_lock = threading.Lock()
_discovery_cache: dict[str, tuple[list[AssistantDiscoveredModel], float, bool]] = {}


def _discovery_key(engine: str, protocol: str, api_key: str, base_url: str) -> str:
    raw = engine + "\x00" + protocol + "\x00" + base_url + "\x00" + api_key
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def invalidate_assistant_engine_discovery_cache(user: Any) -> None:
    with _discovery_lock:
        _discovery_cache.clear()


def _cached_engine_discovery(
    ctx: Any, engine: str, api_key: str, base_url: str
) -> tuple[list[AssistantDiscoveredModel], bool]:
    cache_key = _discovery_key(engine, "", api_key, base_url)
    now = time.time()
    with _discovery_lock:
        entry = _discovery_cache.get(cache_key)
        if entry is not None and now < entry[1]:
            return list(entry[0]), entry[2]
    try:
        from . import assistant_engine_cli as engine_cli

        discover = getattr(engine_cli, "discover_assistant_engine_models", None)
        raw = discover(ctx, engine, False, api_key, base_url) if callable(discover) else []
        # assistant_engine_cli.discover_assistant_engine_models returns (models, error).
        if isinstance(raw, tuple) and len(raw) == 2:
            raw = raw[0]
        models = raw
    except Exception:
        models = []
    models = list(models or [])
    if not models:
        models = []
    with _discovery_lock:
        _discovery_cache[cache_key] = (models, now + 600.0, False)
    return models, False


def _uses_builtin_models(user: Any, engine: str) -> bool:
    _key, base_url = fm.assistant_engine_credential(user, engine)
    return base_url == ""


def _builtin_models(engine: str) -> list[dict[str, str]]:
    return fm.assistant_engine_builtin_models(engine)


def cli_models_of(models: list[Any]) -> list[Any]:
    import hhcortex.domain.models as domain_models

    out: list[Any] = []
    for item in models:
        efforts = _model_field(item, "efforts", None) or {}
        out.append(
            domain_models.CLIModel(
                id=_model_field(item, "id", "") or "",
                name=_model_field(item, "name", "") or "",
                efforts=dict(efforts),
                default_effort=_model_field(item, "default_effort", "") or "",
                reasoning_efforts=_model_field(item, "reasoning_efforts", None),
                discovered_reasoning_efforts=_model_field(item, "discovered_reasoning_efforts", None),
            )
        )
    return out


def assistant_models_for_engine(
    ctx: Any, user: Any, engine: str, runner_login: bool = False
) -> tuple[list[AssistantModel], bool]:
    listed: list[Any] = []
    pending = False
    if runner_login:
        listed = _saved_models(user, engine)
    else:
        discovery = assistant_discovered_models_for(ctx, user, engine)
        listed = discovery.models
        pending = discovery.cursor_pending
    if not listed and (runner_login or _uses_builtin_models(user, engine)):
        listed = [AssistantDiscoveredModel(id=m["id"], name=m.get("name", "")) for m in _builtin_models(engine)]
    _key, base_url = fm.assistant_engine_credential(user, engine)
    catalog = cli_models_of(listed)
    models: list[AssistantModel] = []
    for item in listed:
        # Discovery rows can arrive as plain dicts (or, historically, as a
        # malformed wrapper). Read fields defensively so one bad row can never
        # break the whole model catalog with an AttributeError.
        model_id = _model_id(item)
        if model_id == "" or model_id == ASSISTANT_DEFAULT_MODEL:
            continue
        name = str(_model_field(item, "name", "") or "").strip() or model_id
        models.append(
            AssistantModel(
                id=model_id,
                name=name,
                family=assistant_model_family(model_id, engine),
                efforts=assistant_model_efforts_for_base_url(engine + ":" + model_id, catalog, base_url),
                engine=engine,
            )
        )
    return models, pending


def assistant_engine_models(
    ctx: Any, user: Any, runner_login: dict[str, bool] | None = None
) -> tuple[list[AssistantModel], bool]:
    runner_login = runner_login or {}
    combined: list[AssistantModel] = []
    cursor_pending = False
    for engine in assistant_cli_engines():
        key, _base = fm.assistant_engine_credential(user, engine)
        if key == "" and not runner_login.get(engine) and not _saved_models(user, engine):
            continue
        listed, pending = assistant_models_for_engine(ctx, user, engine, runner_login.get(engine, False))
        cursor_pending = cursor_pending or pending
        for model in listed:
            model.id = engine + ":" + model.id
            combined.append(model)
    return combined, cursor_pending


def _code_buddy_personal_models(ctx: Any, user: Any) -> tuple[list[AssistantModel], bool]:
    if not (_model_field(user, "code_buddy_api_key", "") or "").strip():
        return [], False
    models: list[AssistantModel] = []
    discovery = assistant_discovered_models_for(ctx, user, ASSISTANT_ENGINE_CODEBUDDY)
    for item in discovery.models:
        name = item.name or item.id
        model = assistant_listed_model(item.id, name, "")
        model.efforts = assistant_model_efforts_in(
            item.id, _model_field(user, "code_buddy_models", None) or []
        )
        models.append(model)
    return models, discovery.enterprise_unavailable


def _with_code_buddy_personal_models(catalog: Any, user: Any) -> AssistantModelCatalog:
    if not isinstance(catalog, AssistantModelCatalog):
        catalog = AssistantModelCatalog(
            default=getattr(catalog, "default", "") if not isinstance(catalog, dict) else catalog.get("default", ""),
            models=list(env_models(catalog)),
        )
    personal, unavailable = _code_buddy_personal_models(None, user)
    catalog.code_buddy_discovery_unavailable = unavailable
    if not personal:
        return catalog
    catalog.models.extend(personal)
    catalog.default = personal[0].id
    return catalog


async def with_code_buddy_personal_models(ctx: Any, catalog: Any, user: Any) -> AssistantModelCatalog:
    return _with_code_buddy_personal_models(catalog, user)


async def code_buddy_personal_models_async(ctx: Any, user: Any) -> tuple[list[AssistantModel], bool]:
    return _code_buddy_personal_models(ctx, user)


def personal_code_buddy_catalog(ctx: Any, user: Any) -> AssistantModelCatalog:
    if not (_model_field(user, "code_buddy_api_key", "") or "").strip():
        return AssistantModelCatalog(default=ASSISTANT_DEFAULT_MODEL, models=[])
    if not _uses_enterprise_endpoint(_model_field(user, "code_buddy_internet_environment", "") or ""):
        refresh_cli_models(
            ctx,
            _model_field(user, "code_buddy_internet_environment", "") or "",
            _model_field(user, "code_buddy_api_key", "") or "",
        )
    catalog = assistant_chat_catalog(
        _model_field(user, "code_buddy_internet_environment", "") or "",
        _model_field(user, "code_buddy_api_key", "") or "",
        None,
    )
    personal, _ = _code_buddy_personal_models(ctx, user)
    if personal:
        catalog.default = personal[0].id
        listed = selectable_code_buddy_models(personal)
        if listed:
            catalog.models = listed
    return catalog


def assistant_models_for_request(ctx: Any, user: Any, model: str = "") -> AssistantModelCatalog:
    environment = _model_field(user, "code_buddy_internet_environment", "") or ""
    key = _model_field(user, "code_buddy_api_key", "") or ""
    catalog = _with_code_buddy_personal_models(load_assistant_models(environment, key), user)
    if model and not assistant_catalog_lists(catalog, model):
        refresh_official_code_buddy_models_sync(ctx, user)
        catalog = _with_code_buddy_personal_models(load_assistant_models(environment, key), user)
    return catalog


def refresh_official_code_buddy_models_sync(ctx: Any, user: Any) -> None:
    base_url = (_model_field(user, "code_buddy_base_url", "") or "").strip()
    api_key = (_model_field(user, "code_buddy_api_key", "") or "").strip()
    environment = _model_field(user, "code_buddy_internet_environment", "") or ""
    if base_url or not api_key:
        return
    if _uses_enterprise_endpoint(environment):
        return
    refresh_cli_models(ctx, environment, api_key)


def restrict_assistant_catalog(catalog: Any, allowed: list[str]) -> AssistantModelCatalog:
    by_id: dict[str, Any] = {}
    for model in env_models(catalog):
        by_id[_model_id(model)] = model
    restricted = AssistantModelCatalog(
        default=getattr(catalog, "default", "") or "",
        sponsored_model=getattr(catalog, "sponsored_model", "") or "",
        sponsored_models=list(getattr(catalog, "sponsored_models", None) or []),
    )
    for model_id in allowed:
        model = by_id.get(model_id)
        if model is None:
            model = assistant_listed_model(model_id, model_id, "")
        restricted.models.append(model)
    if allowed:
        restricted.default = allowed[0]
    return restricted


# ---------------------------------------------------------------------------
# Route handler


def _ensure_shared_key(handler: Any) -> tuple[Any, bool]:
    method = getattr(handler, "assistant_shared_key", None)
    if callable(method):
        try:
            return method()
        except Exception:
            pass
    try:
        from .assistant_sponsor import SharedCodeBuddyKey

        return SharedCodeBuddyKey(), False
    except Exception:
        return None, False


async def _request_user_id(handler: Any, request: Any) -> tuple[Any, int]:
    from .assistant_preferences import current_user

    user = await current_user(handler, request)
    uid = getattr(user, "id", 0) if user is not None else 0
    return user, int(uid or 0)


async def _repo_user(handler: Any, user_id: int) -> Any:
    from .assistant_preferences import repo_call

    user = await repo_call(handler, ("user", "User"), user_id, default=None)
    if isinstance(user, tuple):
        user = user[0] if user else None
    return user


def _user_field(user: Any, name: str, default: Any = None) -> Any:
    if user is None:
        return default
    if isinstance(user, dict):
        return user.get(name, default)
    return getattr(user, name, default)


async def _project_allowed(handler: Any, request: Any, project_id: str, user_id: int) -> bool:
    from .assistant_preferences import _project_allowed as check

    return await check(handler, request, project_id, user_id)


class AssistantModelsMixin:
    """Model catalog handler for GET /api/assistant/models."""

    async def models(self, request: Any) -> Any:
        query = getattr(gh, "query", None)
        if callable(query):
            surface = query(request, "surface")
            project_id = (query(request, "projectId") or "").strip()
            executor_raw = (query(request, "executor") or "").strip()
            builtin = query(request, "builtin")
            schedule = query(request, "schedule")
            refresh = (query(request, "refresh") or "").strip()
        else:
            params = getattr(request, "query_params", {}) or {}
            surface = params.get("surface", "")
            project_id = (params.get("projectId") or "").strip()
            executor_raw = (params.get("executor") or "").strip()
            builtin = params.get("builtin", "")
            schedule = params.get("schedule", "")
            refresh = (params.get("refresh") or "").strip()
        designer = surface == ASSISTANT_SURFACE_SOP_DESIGNER
        if designer:
            current, uid = await _request_user_id(self, request)
            if current is None or uid <= 0:
                return gh.json_response({"error": "请先登录后使用编排助手"}, 401)
            if project_id == "" or not await _project_allowed(self, request, project_id, uid):
                return gh.json_response({"error": "请选择可访问的项目后使用编排助手"}, 403)

        if executor_raw and fm.assistant_engine_label(executor_raw) and _executor(executor_raw) != "codebuddy":
            engine = _executor(executor_raw)
            if engine == "claude":
                engine = ASSISTANT_ENGINE_CLAUDE
            if engine not in assistant_cli_engines():
                return gh.json_response({"error": "不支持的执行器"}, 400)
            user: Any = None
            if builtin != "1":
                current, uid = await _request_user_id(self, request)
                if current is not None and uid > 0:
                    user = await _repo_user(self, uid)
            models, pending = assistant_models_for_engine(None, user, engine, False)
            key, base_url = fm.assistant_engine_credential(user, engine)
            result = AssistantModelCatalog(models=models, custom_model=key != "" and base_url != "")
            result.cursor_models_pending = pending
            if models:
                result.default = models[0].id
            return gh.json_response(result.to_wire(), headers={"Cache-Control": "private, no-store"})

        key, shared = _ensure_shared_key(self)
        user = None
        signed_in = False
        current, uid = await _request_user_id(self, request)
        if current is not None and uid > 0:
            user = await _repo_user(self, uid)
            if user is not None:
                signed_in = True
        shared_models = list(getattr(key, "models", None) or []) if key is not None else []
        using_shared = (
            signed_in
            and shared
            and (_user_field(user, "code_buddy_api_key", "") or "").strip() == ""
        )
        sponsor_id = int(getattr(key, "sponsor_id", 0) or 0) if key is not None else 0
        if designer and signed_in and sponsor_id == uid:
            using_shared = False
        if using_shared:
            environment = getattr(key, "internet_environment", "") or ""
            api_key = getattr(key, "api_key", "") or ""
            refresh_cli_models(None, environment, api_key)
            catalog = restrict_assistant_catalog(
                assistant_chat_catalog(environment, api_key, shared_models), shared_models
            )
        elif signed_in and (_user_field(user, "code_buddy_api_key", "") or "").strip() != "":
            catalog = personal_code_buddy_catalog(None, user)
        elif signed_in:
            catalog = AssistantModelCatalog(default=ASSISTANT_DEFAULT_MODEL, models=[])
        else:
            catalog = assistant_chat_catalog("", "", None)
        if catalog.default == ASSISTANT_DEFAULT_MODEL:
            models_for_efforts = [] if using_shared else (_user_field(user, "code_buddy_models", None) or [])
            catalog.default_efforts = assistant_model_efforts_in(catalog.default, models_for_efforts)
        catalog.models = selectable_code_buddy_models(catalog.models)
        if shared:
            catalog.sponsored_model = shared_models[0] if shared_models else ""
            catalog.sponsored_models = shared_models
        headers: dict[str, str] = {}
        if signed_in:
            headers["Cache-Control"] = "private, no-store"
            defaults = _user_field(user, "assistant_defaults", None)
            if defaults is not None and _not_default_defaults(defaults):
                catalog.preferences = defaults.to_wire() if hasattr(defaults, "to_wire") else defaults
            if refresh == "1":
                invalidate_assistant_engine_discovery_cache(user)
            catalog.engines = fm.assistant_engine_options(user, using_shared)
            cloud_pool = False
            engine_obj = getattr(self, "engine", None)
            status_fn = getattr(engine_obj, "cloud_pool_status", None) or getattr(engine_obj, "CloudPoolStatus", None)
            if callable(status_fn):
                import inspect

                try:
                    result = status_fn()
                    if inspect.isawaitable(result):
                        result = await result
                    if isinstance(result, tuple):
                        cloud_pool = bool(result[0]) if result else False
                    elif isinstance(result, (bool, int)):
                        cloud_pool = bool(result)
                except Exception:
                    cloud_pool = False
            if not cloud_pool:
                for option in catalog.engines:
                    engine_id = option.get("id", "") if isinstance(option, dict) else getattr(option, "id", "")
                    if _engine_bin_missing(engine_id):
                        if isinstance(option, dict):
                            option["serverMissing"] = True
                            option["serverInstallable"] = _installable(engine_id)
                        else:
                            option.server_missing = True
                            option.server_installable = _installable(engine_id)
            runner_login: dict[str, bool] | None = None
            if not designer and schedule == "1":
                runner_login = {}
            models, pending = assistant_engine_models(None, user, runner_login)
            catalog.models.extend(models)
            catalog.cursor_models_pending = pending
            if designer:
                try:
                    from .assistant_designer_models import add_sop_designer_runner_models

                    add_sop_designer_runner_models(self, None, user, project_id, catalog)
                except Exception:
                    pass
        return gh.json_response(catalog.to_wire(), headers=headers)


def _executor(raw: str) -> str:
    value = (raw or "").strip()
    return value or "codebuddy"


def _not_default_defaults(defaults: Any) -> bool:
    try:
        for field in (
            "proactive_roles",
            "proactive_sops",
            "steer_on_send",
            "workspace_driver",
            "instructions",
            "skills",
            "memory_enabled",
            "memory",
            "approval_review_mode",
            "approval_review_model",
            "approval_review_api",
        ):
            value = getattr(defaults, field, None)
            if value:
                return True
        return False
    except Exception:
        return True


def _engine_bin_missing(engine: str) -> bool:
    try:
        from . import assistant_engine_cli as engine_cli

        engine_cli.resolve_assistant_engine_bin(engine)
        return False
    except Exception as exc:
        return type(exc).__name__ == "AssistantCLIMissingError" or "CLIMissing" in type(exc).__name__


def _installable(engine: str) -> bool:
    try:
        from . import assistant_engine_cli as engine_cli

        fn = getattr(engine_cli, "on_demand_installable", None)
        if callable(fn):
            return bool(fn(engine))
    except Exception:
        pass
    return engine in ("codex", "claude-code", "cursor", "opencode")


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method

    def _handler(self) -> Any:
        handler = self.server.handlers.get("assistant")
        if handler is None:
            handler = _StandaloneAssistantHandlers(self.server)
            self.server.handlers["assistant"] = handler
            self.server.assistant = handler
        return handler

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class _StandaloneAssistantHandlers(AssistantModelsMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)


def register_routes(server: Any) -> None:
    server.add_route("GET", "/api/assistant/models", _RouteProxy(server, "models"))


__all__ = [
    "ASSISTANT_CHAT_DEFAULT_MODEL",
    "ASSISTANT_DEFAULT_MODEL",
    "ASSISTANT_ENGINE_CLAUDE",
    "ASSISTANT_ENGINE_CODEBUDDY",
    "ASSISTANT_ENGINE_CODEX",
    "ASSISTANT_SURFACE_SOP_DESIGNER",
    "AssistantDiscoveredModel",
    "AssistantModel",
    "AssistantModelCatalog",
    "AssistantModelDiscovery",
    "AssistantModelsMixin",
    "assistant_allowed_model",
    "assistant_catalog_lists",
    "assistant_chat_catalog",
    "assistant_cli_engines",
    "assistant_discovered_models_for",
    "assistant_engine_models",
    "assistant_fixed_catalog",
    "assistant_known_catalog",
    "assistant_listed_model",
    "assistant_model_efforts_for_base_url",
    "assistant_model_efforts_in",
    "assistant_model_engine",
    "assistant_model_family",
    "assistant_models_for_engine",
    "assistant_models_for_request",
    "cached_cli_models",
    "cli_model_cache_key",
    "cli_models_of",
    "code_buddy_is_default_model",
    "discover_code_buddy_models",
    "forget_cli_models",
    "load_assistant_models",
    "parse_code_buddy_models",
    "personal_code_buddy_catalog",
    "refresh_cli_models",
    "refresh_official_code_buddy_models",
    "register_routes",
    "restrict_assistant_catalog",
    "selectable_code_buddy_models",
    "with_code_buddy_personal_models",
]