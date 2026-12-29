"""Platform public URL settings endpoints."""

from __future__ import annotations

import os
from datetime import UTC
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh

PUBLIC_URL_SOURCE_SETTINGS = "settings"
PUBLIC_URL_SOURCE_ENV = "env"
PUBLIC_URL_SOURCE_NONE = "none"


def _env_public_url(server: Any = None) -> str:
    getter = getattr(server, "env_public_url", None) if server is not None else None
    if callable(getter):
        raw = getter()
    elif isinstance(getter, str):
        raw = getter
    else:
        raw = os.environ.get("AGENTFLOW_PUBLIC_URL", "")
    return raw.strip().rstrip("/")


def _format_updated_at(value: Any) -> str:
    if value is None:
        return ""
    try:
        year = getattr(value, "year", 0)
        if not year or year <= 1:
            return ""
        utc = value.astimezone(tz=None) if getattr(value, "tzinfo", None) is not None else value

        if utc.tzinfo is not None:
            utc = utc.astimezone(UTC)
        return utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _loopback_warning(value: str) -> str:
    try:
        from hhcortex.domain import platform_settings as ps

        _normalized, err = ps.normalize_public_url(value)
        if err is not None:
            try:
                code = getattr(err, "code", None)
                if code == "ErrPublicURLLoopback" or str(err) == str(ps.ErrPublicURLLoopback):
                    return str(err)
            except Exception:
                pass
    except Exception:
        pass
    return ""


def _normalize(raw: str) -> tuple[str, str | None, str]:
    """Returns (normalized, error_message, warning)."""
    from hhcortex.domain import platform_settings as ps

    try:
        normalized, err = ps.normalize_public_url(raw)
    except Exception as exc:
        return "", str(exc), ""
    if err is None:
        return normalized, None, ""
    message = str(err)
    loopback = False
    try:
        loopback = str(err) == str(ps.ErrPublicURLLoopback) or getattr(err, "code", "") == "ErrPublicURLLoopback"
    except Exception:
        loopback = False
    if loopback:
        return normalized, None, message
    return normalized, message, ""


async def _view(server: Any, store: Any) -> dict[str, Any]:
    settings = await _platform_settings(store)
    stored = (getattr(settings, "public_url", "") or "").strip().rstrip("/")
    env_value = _env_public_url(server)
    out: dict[str, Any] = {
        "value": "",
        "source": PUBLIC_URL_SOURCE_NONE,
        "stored": stored,
        "envValue": env_value,
    }
    updated_by = getattr(settings, "updated_by", "") or ""
    if updated_by:
        out["updatedBy"] = updated_by
    updated_at = _format_updated_at(getattr(settings, "updated_at", None))
    if updated_at:
        out["updatedAt"] = updated_at
    if stored != "":
        out["value"] = stored
        out["source"] = PUBLIC_URL_SOURCE_SETTINGS
    elif env_value != "":
        out["value"] = env_value
        out["source"] = PUBLIC_URL_SOURCE_ENV
    warning = _loopback_warning(out["value"])
    if warning:
        out["warning"] = warning
    return out


async def _platform_settings(store: Any) -> Any:
    repo = getattr(store, "platform_settings", None) if store is not None else None
    if repo is None:
        from hhcortex.domain.models import PlatformSettings

        return PlatformSettings()
    method = getattr(repo, "platform_settings", None) or getattr(repo, "PlatformSettings", None)
    result = method()
    if hasattr(result, "__await__"):
        result = await result
    return result


async def _put_platform_settings(store: Any, settings: Any) -> Any:
    repo = getattr(store, "platform_settings", None) if store is not None else None
    if repo is None:
        return None
    method = getattr(repo, "put_platform_settings", None) or getattr(repo, "PutPlatformSettings", None)
    result = method(settings)
    if hasattr(result, "__await__"):
        result = await result
    return result


async def public_url(request: Request, server: Any, store: Any = None) -> Response:
    """Handle GET/PUT/DELETE /api/platform/public-url."""
    if store is None:
        store = ac._repo_of(server)
    method = request.method.upper()
    if method == "PUT":
        return await _save_public_url(request, server, store)
    if method == "DELETE":
        denied = await ac.platform_admin_write(request, server)
        if denied is not None:
            return denied
        return await _store_public_url(request, server, store, "")
    if not await ac.is_platform_admin(request, server):
        return gh.json_response({"error": "只有平台管理员可以查看平台外部访问地址"}, 403)
    view = await _view(server, store)
    return gh.json_response(view, 200, {"cache-control": "no-store"})


async def _save_public_url(request: Request, server: Any, store: Any) -> Response:
    denied = await ac.platform_admin_write(request, server)
    if denied is not None:
        return denied
    try:
        data = await gh.decode_limit(request, None, 4 << 10)
    except gh.HTTPError as exc:
        return gh.json_response({"error": exc.message}, exc.status)
    value = ""
    if isinstance(data, dict):
        raw = data.get("value")
        value = raw if isinstance(raw, str) else ""
    normalized, error, _warning = _normalize(value)
    if error is not None:
        return gh.json_response({"error": error}, 400)
    return await _store_public_url(request, server, store, normalized)


async def _store_public_url(request: Request, server: Any, store: Any, address: str) -> Response:
    settings = await _platform_settings(store)
    try:
        import dataclasses

        settings = dataclasses.replace(settings)
    except Exception:
        pass
    settings.public_url = address
    settings.updated_by = ""
    user = await ac.request_user(request, True, server)
    if user is not None:
        settings.updated_by = getattr(user, "login_name", "") or ""
    try:
        await _put_platform_settings(store, settings)
    except Exception as exc:
        return gh.respond(exc)
    view = await _view(server, store)
    return gh.json_response(view, 200, {"cache-control": "no-store"})


__all__ = [
    "PUBLIC_URL_SOURCE_ENV",
    "PUBLIC_URL_SOURCE_NONE",
    "PUBLIC_URL_SOURCE_SETTINGS",
    "public_url",
]
