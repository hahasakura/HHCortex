"""Shared helpers for the runs / runners / stream HTTPAPI lane.

This module owns no routes. It keeps lazy imports and duck typing in one place
so every lane module can tolerate partially migrated collaborators and both
sync / async repository methods.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

from starlette.requests import Request

from . import gin_helpers as gh

ZERO_TIME_WIRE = "0001-01-01T00:00:00Z"


def wire_time(value: Any) -> Any:
    """Format a datetime as an RFC3339Nano timestamp."""
    if value is None:
        return ZERO_TIME_WIRE
    if isinstance(value, str):
        return value
    if not isinstance(value, dt.datetime):
        return value
    if value.year <= 1:
        return ZERO_TIME_WIRE
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def wire_time_opt(value: Any) -> str | None:
    if value is None or (isinstance(value, dt.datetime) and value.year <= 1):
        return None
    return wire_time(value)


def sorted_map(payload: dict[str, Any]) -> dict[str, Any]:
    """Sort map keys for dict-shaped JSON responses."""
    return {key: payload[key] for key in sorted(payload)}


def path_param(request: Request, name: str, default: str = "") -> str:
    params = getattr(request, "path_params", None) or {}
    value = params.get(name, default)
    return default if value is None else str(value)


def get_attr(obj: Any, *names: str, default: Any = None) -> Any:
    """Return the first present attribute or dict key from ``names``."""
    if obj is None:
        return default
    for name in names:
        if isinstance(obj, dict) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
            return default
    return default


async def call(obj: Any, *names: str, args: tuple[Any, ...] = (), kwargs: dict[str, Any] | None = None, default: Any = None) -> Any:
    """Call the first available method (snake/camel variants), awaiting awaitables."""
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            result = method(*args, **(kwargs or {}))
            return await gh.await_maybe(result)
    return default


def has_method(obj: Any, *names: str) -> bool:
    if obj is None:
        return False
    return any(callable(getattr(obj, name, None)) for name in names)


def store_of(handler_or_server: Any) -> Any:
    store = getattr(handler_or_server, "store", None)
    if store is None:
        server = getattr(handler_or_server, "server", None)
        if server is not None:
            store = getattr(server, "store", None) or getattr(server, "repo", None)
    return store


def subrepo(handler_or_server: Any, name: str) -> Any:
    store = store_of(handler_or_server)
    if store is None:
        return None
    return getattr(store, name, None)


def engine_of(handler_or_server: Any) -> Any:
    engine = getattr(handler_or_server, "engine", None)
    if engine is None:
        server = getattr(handler_or_server, "server", None)
        if server is not None:
            engine = getattr(server, "engine", None)
    return engine


async def call_repo(handler_or_server: Any, domain: str, *names: str, args: tuple[Any, ...] = (), kwargs: dict[str, Any] | None = None, default: Any = None) -> Any:
    return await call(subrepo(handler_or_server, domain), *names, args=args, kwargs=kwargs, default=default)


async def call_engine(handler_or_server: Any, *names: str, args: tuple[Any, ...] = (), kwargs: dict[str, Any] | None = None, default: Any = None) -> Any:
    return await call(engine_of(handler_or_server), *names, args=args, kwargs=kwargs, default=default)


def run_is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace as _fn

        return bool(_fn(run))
    except Exception:
        return getattr(run, "kind", "") == "workspace"


def run_historical_group(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_historical_group as _fn

        return bool(_fn(run))
    except Exception:
        return not run_is_workspace(run) and getattr(
            getattr(run, "workflow_snapshot", None), "collaboration_mode", ""
        ) == "group"


def terminal_run_status(status: str) -> bool:
    try:
        from hhcortex.domain.run_eval import terminal_run_status as _fn

        return bool(_fn(status))
    except Exception:
        return status in ("succeeded", "failed", "cancelled")


def wire_obj(value: Any) -> Any:
    """Best-effort JSON-safe conversion preserving to_wire()-produced shapes."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dt.datetime):
        return wire_time(value)
    if isinstance(value, dict):
        return {str(k): wire_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [wire_obj(item) for item in value]
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: wire_obj(getattr(value, field.name)) for field in dataclasses.fields(value)}
    return value


def route_template(server: Any, request: Request) -> str:
    """Approximates Gin's c.FullPath(): the registered route template for a request."""
    match = getattr(server, "match_route_path", None)
    if callable(match):
        try:
            found = match(request.method, request.url.path)
            if found:
                return str(found[0])
        except Exception:
            pass
    scope = getattr(request, "scope", None) or {}
    return str(scope.get("route_template") or request.url.path)


def error_response(message: str, status: int = 400) -> Any:
    return gh.json_response({"error": message}, status)


def has_repository_sites(preview: Any) -> bool:
    try:
        from hhcortex.domain.repository_preview import run_preview_has_repository_sites

        return bool(run_preview_has_repository_sites(preview))
    except Exception:
        backends = getattr(preview, "site_backends", None) or {}
        if backends:
            return True
        source = getattr(preview, "source_path", "") or ""
        return source.startswith("repositories/") or source == "repositories"


def preview_serveable(preview: Any) -> bool:
    try:
        from hhcortex.domain.preview import run_preview_serveable

        return bool(run_preview_serveable(preview))
    except Exception:
        return getattr(preview, "status", "") == "ready"


def public_preview(preview: Any) -> dict[str, Any]:
    """Sort keys for the public preview payload."""
    out: dict[str, Any] = {
        "backendUrl": getattr(preview, "backend_url", ""),
        "compressedSize": getattr(preview, "compressed_size", 0),
        "createdAt": wire_time(getattr(preview, "created_at", None)),
        "entryFile": getattr(preview, "entry_file", ""),
        "expandedSize": getattr(preview, "expanded_size", 0),
        "expiresAt": wire_time(getattr(preview, "expires_at", None)),
        "fileCount": getattr(preview, "file_count", 0),
        "id": getattr(preview, "id", ""),
        "kind": getattr(preview, "kind", ""),
        "lastAccessedAt": wire_time(getattr(preview, "last_accessed_at", None)),
        "runId": getattr(preview, "run_id", ""),
        "sourcePath": getattr(preview, "source_path", ""),
        "spaFallback": bool(getattr(preview, "spa_fallback", False)),
        "status": getattr(preview, "status", ""),
        "updatedAt": wire_time(getattr(preview, "updated_at", None)),
    }
    error_text = getattr(preview, "error_text", "") or ""
    if error_text != "":
        out["error"] = error_text
    if has_repository_sites(preview):
        out["repositorySites"] = True
        out["siteSearchMin"] = 5
        try:
            from hhcortex.previewui import SITE_SEARCH_MINIMUM

            out["siteSearchMin"] = SITE_SEARCH_MINIMUM
        except Exception:
            pass
        site_backends = getattr(preview, "site_backends", None) or {}
        if site_backends:
            out["siteBackends"] = dict(site_backends)
    return sorted_map(out)

# ---------------------------------------------------------------------------
# Runner helpers


def runner_supports(runner: Any, predicate: str, version_const: str = "", default_version: str = "") -> bool:
    """Evaluate a runner capability helper on domain.runner with method fallback."""
    try:
        from hhcortex.domain import runner as runner_mod

        fn = getattr(runner_mod, predicate, None)
        if callable(fn):
            return bool(fn(runner))
    except Exception:
        pass
    method = getattr(runner, predicate, None)
    if callable(method):
        try:
            return bool(method())
        except Exception:
            return False
    if version_const:
        try:
            from hhcortex.domain import constants
            from hhcortex.domain import runner as runner_mod

            want = str(getattr(constants, version_const, default_version))
            have = str(getattr(runner, "runner_version", "") or "")
            return bool(runner_mod.version_at_least(have, want))
        except Exception:
            return False
    return False


def runner_uses_local_login(runner: Any, engine_name: str) -> bool:
    """Mirror runnerUsesLocalLogin: provider supports login and auth mode is local."""
    try:
        from hhcortex.domain import runner as runner_mod

        supports = getattr(runner_mod, "supports_runner_login", None)
        if callable(supports) and not bool(supports(engine_name)):
            return False
        mode_fn = getattr(runner_mod, "runner_runtime_auth_mode", None)
        if callable(mode_fn):
            return str(mode_fn(runner, engine_name)) == "local"
    except Exception:
        pass
    method = getattr(runner, "runtime_auth_mode", None)
    if callable(method):
        try:
            return str(method(engine_name)) == "local"
        except Exception:
            return False
    for runtime in getattr(runner, "runtimes", None) or []:
        if getattr(runtime, "provider", "") == engine_name:
            return str(getattr(runtime, "auth_mode", "") or "") == "local"
    return False


def runner_online(runner: Any) -> bool:
    return str(getattr(runner, "status", "") or "") == "online"


def runner_supports_provider(runner: Any, provider: str) -> bool:
    try:
        from hhcortex.domain import runner as runner_mod

        fn = getattr(runner_mod, "runner_supports_provider", None)
        if callable(fn):
            return bool(fn(runner, provider))
    except Exception:
        pass
    method = getattr(runner, "supports_provider", None)
    if callable(method):
        try:
            return bool(method(provider))
        except Exception:
            return False
    for runtime in getattr(runner, "runtimes", None) or []:
        if getattr(runtime, "provider", "") == provider and str(getattr(runtime, "status", "") or "") in (
            "",
            "available",
            "ready",
            "installed",
        ):
            return True
    return False


def unwrap_dict(value: Any) -> Any:
    """Decode an optional JSON body into a dict (or None when malformed)."""
    if value is None:
        return {}
    if isinstance(value, (bytes, bytearray, str)):
        import json

        text = bytes(value).decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray)) else value
        try:
            return json.loads(text)
        except Exception:
            return None
    return value

