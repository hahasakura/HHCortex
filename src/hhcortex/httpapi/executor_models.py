"""Executor model catalogs endpoint."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import assistant_engines, assistant_models
from . import auth_context as ac
from . import feature_model as fm
from . import gin_helpers as gh
from .cli_models_probe import (
    BUILTIN_EXECUTOR_MODELS,
    assistant_model_efforts_for_base_url,
)
from .server import HandlerBase

NO_STORE_HEADERS = {"Cache-Control": "private, no-store"}

EFFORT_OPTION_LABELS: dict[str, str] = {
    "none": "关闭 none",
    "thinking": "开启 thinking",
    "minimal": "最低 minimal",
    "low": "低 low",
    "medium": "中 medium",
    "high": "高 high",
    "xhigh": "超高 xhigh",
    "max": "最大 max",
    "ultra": "极致 ultra",
    "ultracode": "极致 ultracode",
}

_AGY_MODELS: list[tuple[str, str]] = [
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash"),
    ("gemini-4-neon-high", "Gemini 4 Neon"),
    ("gemini-4-carbon-medium", "Gemini 4 Carbon"),
    ("gemini-4-argon-medium", "Gemini 4 Argon"),
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen"),
    ("gemini-3.7-flash-medium", "Gemini 3.7 Flash"),
    ("gemini-3.6-flash-medium", "Gemini 3.6 Flash"),
    ("gemini-3.1-pro-high", "Gemini 3.1 Pro"),
]


def effort_options(levels: list[str] | None) -> list[dict[str, str]]:
    """Return the ordered effort option list."""
    options: list[dict[str, str]] = []
    for level in levels or []:
        label = EFFORT_OPTION_LABELS.get(level, level)
        options.append({"value": level, "label": label})
    return options


def _model_info(
    model_id: str,
    name: str,
    *,
    family: str = "",
    credits: str = "",
    efforts: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": model_id,
        "name": name,
        "family": family,
    }
    if credits != "":
        out["credits"] = credits
    out["efforts"] = list(efforts or [])
    return out


def _ordered_catalog(
    *,
    configured: bool = False,
    personal: bool = False,
    source: str = "",
    default: str = "",
    custom_model: bool = False,
    models: Any = None,
    efforts: list[dict[str, str]] | None = None,
    runner_disabled: bool = False,
) -> dict[str, Any]:
    """Build a catalog dict with fields in stable order."""
    out: dict[str, Any] = {
        "configured": bool(configured),
        "personal": bool(personal),
    }
    if source != "":
        out["source"] = source
    if default != "":
        out["default"] = default
    if custom_model:
        out["customModel"] = True
    out["models"] = models
    out["efforts"] = list(efforts or [])
    if runner_disabled:
        out["runnerDisabled"] = True
    return out


def _field(value: Any, snake: str, camel: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        if snake in value:
            return value.get(snake)
        return value.get(camel, default)
    found = getattr(value, snake, None)
    if found is None:
        found = getattr(value, camel, default)
    return found


def _executor_effort_levels(engine: str) -> list[str]:
    from hhcortex.domain import user as user_domain

    return list(user_domain.ExecutorEffortLevels.get(engine, []))

def _cursor_catalog_models() -> list[dict[str, Any]]:
    from hhcortex.runtime import cursor_models as rt_cursor_models

    out: list[dict[str, Any]] = []
    for model in rt_cursor_models.cursor_models() or []:
        model_id = str(getattr(model, "id", "") or "")
        name = str(getattr(model, "name", "") or "")
        out.append(_model_info(model_id, name))
    return out


def _codebuddy_models(catalog: Any) -> list[dict[str, Any]]:
    models = getattr(catalog, "models", None)
    if models is None and isinstance(catalog, dict):
        models = catalog.get("models")
    out: list[dict[str, Any]] = []
    for model in assistant_models.selectable_code_buddy_models(list(models or [])):
        model_id = str(_field(model, "id", "ID", "") or "")
        name = str(_field(model, "name", "Name", "") or "")
        credits = str(_field(model, "credits", "Credits", "") or "")
        out.append(_model_info(model_id, name, credits=credits))
    return out


def _codebuddy_default(catalog: Any) -> str:
    if isinstance(catalog, dict):
        return str(catalog.get("default", "") or "")
    return str(getattr(catalog, "default", "") or "")


def executor_model_catalogs(kimi_base_url: str, codebuddy: Any) -> dict[str, dict[str, Any]]:
    """Return built-in options plus the caller's CodeBuddy catalog."""
    catalogs: dict[str, dict[str, Any]] = {
        "codebuddy": _ordered_catalog(
            default=_codebuddy_default(codebuddy),
            models=_codebuddy_models(codebuddy),
            efforts=effort_options(_executor_effort_levels("codebuddy")),
        ),
        "codex": _ordered_catalog(
            custom_model=True,
            efforts=effort_options(_executor_effort_levels("codex")),
        ),
        "claude": _ordered_catalog(
            custom_model=True,
            efforts=effort_options(_executor_effort_levels("claude-code")),
        ),
        "opencode": _ordered_catalog(
            custom_model=True,
            efforts=effort_options(_executor_effort_levels("opencode")),
        ),
        "cursor": _ordered_catalog(
            custom_model=True,
            models=_cursor_catalog_models(),
            efforts=effort_options(_executor_effort_levels("cursor")),
        ),
        "agy": _ordered_catalog(
            custom_model=True,
            models=[_model_info(model_id, name) for model_id, name in _AGY_MODELS],
            efforts=effort_options(_executor_effort_levels("agy")),
        ),
        "kimi": _ordered_catalog(
            custom_model=True,
            efforts=effort_options(_executor_effort_levels("kimi")),
        ),
        "pi": _ordered_catalog(
            custom_model=True,
            efforts=effort_options(_executor_effort_levels("pi")),
        ),
        "dsh": _ordered_catalog(
            custom_model=True,
            efforts=effort_options(_executor_effort_levels("dsh")),
        ),
        "zcode": _ordered_catalog(
            custom_model=True,
            efforts=effort_options(_executor_effort_levels("zcode")),
        ),
    }
    for engine in [
        "codebuddy",
        "codex",
        "claude",
        "opencode",
        "cursor",
        "agy",
        "kimi",
        "pi",
        "dsh",
        "zcode",
    ]:
        catalog = catalogs[engine]
        model_engine = "claude-code" if engine == "claude" else engine
        if engine == "kimi" and kimi_base_url != "":
            catalog = _ordered_catalog(
                configured=catalog.get("configured", False),
                personal=catalog.get("personal", False),
                source=catalog.get("source", ""),
                default=catalog.get("default", ""),
                custom_model=catalog.get("customModel", False),
                models=catalog.get("models"),
                efforts=[],
                runner_disabled=catalog.get("runnerDisabled", False),
            )
        models = catalog.get("models")
        if not isinstance(models, list):
            models = []
        else:
            models = list(models)
        for model_id, name, _levels in BUILTIN_EXECUTOR_MODELS.get(model_engine, []):
            models.append(_model_info(model_id, name))
        updated_models: list[dict[str, Any]] = []
        for model in models:
            model_id = str(model.get("id", "") or "")
            lookup_id = model_id if model_engine == "codebuddy" else model_engine + ":" + model_id
            updated_models.append(
                _model_info(
                    model_id,
                    str(model.get("name", "") or ""),
                    family=assistant_models.assistant_model_family(model_id, model_engine),
                    credits=str(model.get("credits", "") or ""),
                    efforts=effort_options(
                        assistant_model_efforts_for_base_url(lookup_id, None, kimi_base_url)
                    ),
                )
            )
        catalogs[engine] = _ordered_catalog(
            configured=catalog.get("configured", False),
            personal=catalog.get("personal", False),
            source=catalog.get("source", ""),
            default=catalog.get("default", ""),
            custom_model=catalog.get("customModel", False),
            models=updated_models,
            efforts=catalog.get("efforts"),
            runner_disabled=catalog.get("runnerDisabled", False),
        )
    return catalogs


def _call_predicate(predicate: Any, engine: str) -> bool:
    if not callable(predicate):
        return False
    try:
        return bool(predicate(engine))
    except Exception:
        return False


class ExecutorModelsHandlers(HandlerBase):
    """Handles ``GET /api/executor-models``."""

    async def executor_models(self, request: Request) -> Response:
        if gh.query(request, "builtin") == "1":
            catalogs = executor_model_catalogs(
                "", assistant_models.load_assistant_models("", "")
            )
            return gh.json_response(catalogs, 200, headers=NO_STORE_HEADERS)
        from hhcortex.domain.models import User

        user: Any = User()
        try:
            current = await ac.request_user(request, True, self.server)
        except Exception:
            current = None
        if current is not None:
            users_repo = getattr(self.store, "users", None) if self.store is not None else None
            stored = None
            if users_repo is not None:
                stored = await gh.await_maybe(users_repo.user(getattr(current, "id", 0)))
            if stored is not None:
                user = stored
                assistant_models.refresh_official_code_buddy_models_sync(request, user)
        _key, kimi_base_url = fm.assistant_engine_credential(user, "kimi")
        catalogs = executor_model_catalogs(
            kimi_base_url,
            assistant_models.load_assistant_models(
                getattr(user, "code_buddy_internet_environment", "") or "",
                getattr(user, "code_buddy_api_key", "") or "",
            ),
        )
        project_id = gh.query(request, "projectId").strip()
        from hhcortex.engine import sop_executors

        has_credential: Any = await gh.await_maybe(
            sop_executors.executor_credentials(self.store, user.id, project_id)
        )
        engine_credentials = getattr(self.engine, "executor_credentials", None)
        if callable(engine_credentials):
            try:
                resolved = await gh.await_maybe(engine_credentials(user.id, project_id))
                if callable(resolved):
                    has_credential = resolved
            except Exception:
                pass
        bound_runner: Any = None
        runner_id = gh.query(request, "runnerId").strip()
        if runner_id != "" and project_id != "" and self.store is not None:
            runners_repo = getattr(self.store, "runners", None)
            if runners_repo is not None:
                runner = await gh.await_maybe(runners_repo.runner(runner_id))
                if runner is not None:
                    allowed = await gh.await_maybe(
                        runners_repo.can_use_runner(runner, project_id, user.id)
                    )
                    if allowed:
                        bound_runner = runner
                        has_credential = await gh.await_maybe(
                            sop_executors.runner_executor_access(
                                self.store, user.id, project_id, getattr(runner, "id", "")
                            )
                        )
        from hhcortex.domain.runner import runner_supports_provider

        for engine in ["codebuddy", *fm.assistant_cli_engines()]:
            catalog_id = "claude" if engine == "claude-code" else engine
            base = catalogs.get(catalog_id) or _ordered_catalog()
            key, base_url = fm.assistant_engine_credential(user, engine)
            configured = _call_predicate(has_credential, engine)
            runner_disabled = bound_runner is not None and not runner_supports_provider(
                bound_runner, engine
            )
            personal = key != ""
            current_catalog = _ordered_catalog(
                configured=configured,
                personal=personal,
                source=base.get("source", ""),
                default=base.get("default", ""),
                custom_model=base.get("customModel", False),
                models=base.get("models"),
                efforts=base.get("efforts"),
                runner_disabled=runner_disabled,
            )
            catalogs[catalog_id] = current_catalog
            discovery = assistant_engines.assistant_discovered_models_for(request, user, engine)
            models = list(getattr(discovery, "models", None) or [])
            if len(models) == 0:
                if engine != "codebuddy" and not assistant_engines.assistant_uses_builtin_models(
                    user, engine
                ):
                    catalogs[catalog_id] = _ordered_catalog(
                        configured=configured,
                        personal=personal,
                        source=base.get("source", ""),
                        default=base.get("default", ""),
                        custom_model=base.get("customModel", False),
                        models=[],
                        efforts=base.get("efforts"),
                        runner_disabled=runner_disabled,
                    )
                continue
            personal_catalog = assistant_models.cli_models_of(models)
            discovered_models: list[dict[str, Any]] = []
            for model in models:
                raw_id = str(_field(model, "id", "ID", "") or "")
                if raw_id == fm.ASSISTANT_DEFAULT_MODEL or (
                    engine == "codebuddy" and fm.code_buddy_is_default_model(raw_id)
                ):
                    continue
                name = str(_field(model, "name", "Name", "") or "").strip() or raw_id
                lookup_id = raw_id if engine == "codebuddy" else engine + ":" + raw_id
                discovered_models.append(
                    _model_info(
                        raw_id,
                        name,
                        family=assistant_models.assistant_model_family(raw_id, engine),
                        efforts=effort_options(
                            assistant_model_efforts_for_base_url(
                                lookup_id, personal_catalog, base_url
                            )
                        ),
                    )
                )
            if len(discovered_models) > 0:
                catalogs[catalog_id] = _ordered_catalog(
                    configured=configured,
                    personal=personal,
                    source="personal",
                    default=base.get("default", ""),
                    custom_model=base.get("customModel", False),
                    models=discovered_models,
                    efforts=base.get("efforts"),
                    runner_disabled=runner_disabled,
                )
        return gh.json_response(catalogs, 200, headers=NO_STORE_HEADERS)


def get_executor_models_handlers(server: Any) -> ExecutorModelsHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("executor_models")
    if existing is None:
        existing = ExecutorModelsHandlers(server)
        handlers["executor_models"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_executor_models_handlers(server)
    server.get("/api/executor-models", h.executor_models)


__all__ = [
    "EFFORT_OPTION_LABELS",
    "ExecutorModelsHandlers",
    "effort_options",
    "executor_model_catalogs",
    "get_executor_models_handlers",
    "register_routes",
]