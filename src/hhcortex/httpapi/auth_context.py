"""Signed-in user resolution, token auth and access middleware."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh

AUTH_COOKIE_NAME = "agentflow_user"
ACCOUNT_DISABLED_MESSAGE = "账号已停用，请联系平台管理员"
AUTH_SESSION_TTL_SECONDS = 7 * 24 * 3600
INSIGHT_INGEST_PATH = "/api/insights/v1/ingest"
ZERO_TIME = "0001-01-01T00:00:00Z"

_STATE_USER = "hhcortex_user"


# ---------------------------------------------------------------------------
# Environment and small value helpers


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _parse_go_bool(raw: str) -> bool:
    value = raw.strip()
    if value in ("1", "t", "T", "TRUE", "true", "True"):
        return True
    if value in ("0", "f", "F", "FALSE", "false", "False"):
        return False
    raise ValueError(f"strconv.ParseBool: parsing {raw!r}: invalid syntax")


def auth_required() -> bool:
    value = _env("AGENTFLOW_AUTH_REQUIRED").strip()
    if value == "":
        return False
    try:
        return _parse_go_bool(value)
    except ValueError:
        return False


def scheduler_enabled() -> bool:
    raw = _env("AGENTFLOW_SCHEDULER_ENABLED").strip()
    if raw == "":
        return True
    try:
        return _parse_go_bool(raw)
    except ValueError:
        return True


def _now_utc_rfc3339() -> str:
    now = datetime.now(UTC)
    text = now.isoformat().replace("+00:00", "Z")
    return text


def _parse_iso_time(value: str) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    # Trim fractional seconds longer than Python supports.
    if "." in raw:
        head, tail = raw.split(".", 1)
        split_at = 0
        for index, ch in enumerate(tail):
            if ch.isdigit():
                split_at = index + 1
            else:
                break
        fraction = tail[:split_at][:6].ljust(6, "0") if split_at else ""
        suffix = tail[split_at:]
        raw = f"{head}.{fraction}{suffix}" if fraction else head + suffix
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def auth_session_expired(user: Any) -> bool:
    auth_time = getattr(user, "auth_time", "") or ""
    if not auth_time or auth_time == ZERO_TIME:
        return False
    parsed = _parse_iso_time(auth_time)
    if parsed is None or parsed.year <= 1:
        return False
    return datetime.now(UTC) - parsed > timedelta(seconds=AUTH_SESSION_TTL_SECONDS)


# ---------------------------------------------------------------------------
# Store access (duck typed because repo methods are async)


def _repo_of(server: Any) -> Any:
    if server is None:
        return None
    return getattr(server, "store", None) or getattr(server, "repo", None)


def _subrepo(store: Any, name: str) -> Any:
    return getattr(store, name, None) if store is not None else None


async def _call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            result = method(*args)
            if hasattr(result, "__await__"):
                result = await result
            return result
    return default


async def _user_by_login(store: Any, login: str) -> Any:
    users = _subrepo(store, "users")
    return await _call(users, ("user_by_login_name", "UserByLoginName"), login, default=None)


async def _user_by_id(store: Any, user_id: int) -> Any:
    users = _subrepo(store, "users")
    return await _call(users, ("user", "User"), int(user_id), default=None)


async def _active_token_by_hash(store: Any, token_hash: str, now: datetime) -> Any:
    tokens = _subrepo(store, "tokens")
    return await _call(
        tokens,
        ("active_api_token_by_hash", "ActiveAPITokenByHash"),
        token_hash,
        now,
        default=None,
    )


async def _store_is_platform_admin(store: Any, login: str) -> bool:
    users = _subrepo(store, "users")
    if users is None:
        return False
    result = await _call(users, ("is_platform_admin", "IsPlatformAdmin"), login, default=False)
    return bool(result)


def _user_disabled(user: Any) -> bool:
    try:
        from hhcortex.domain.user import user_disabled

        return bool(user_disabled(user))
    except Exception:
        disabled_at = getattr(user, "disabled_at", None)
        return disabled_at is not None and getattr(disabled_at, "year", 0) > 1


def _domain_is_platform_admin(user: Any) -> bool:
    try:
        from hhcortex.domain.user import is_platform_admin

        return bool(is_platform_admin(user))
    except Exception:
        role = getattr(user, "platform_role", "") or ""
        return role.strip().lower() == "admin"


def _allowlist_admin(login: str) -> bool:
    try:
        from hhcortex.repo import is_allowlisted_platform_admin

        return bool(is_allowlisted_platform_admin(login))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Request state


def set_request_user(scope_or_request: Any, user: Any) -> None:
    if isinstance(scope_or_request, dict):
        scope_or_request.setdefault("state", {})[_STATE_USER] = user
        return
    setattr(scope_or_request.state, _STATE_USER, user)


def state_user(scope_or_request: Any) -> Any:
    if isinstance(scope_or_request, dict):
        state = scope_or_request.get("state") or {}
        return state.get(_STATE_USER)
    return getattr(scope_or_request.state, _STATE_USER, None)


# ---------------------------------------------------------------------------
# Path classification and token extraction


def is_knowledge_oauth_callback_path(path: str) -> bool:
    if path == "/api/knowledge/oauth/callback":
        return True
    prefix = "/api/knowledge/oauth/"
    if not path.startswith(prefix):
        return False
    rest = path[len(prefix):]
    if not rest.endswith("/callback"):
        return False
    typ = rest[: -len("/callback")]
    return bool(typ) and "/" not in typ


def is_runner_agent_path(path: str) -> bool:
    if path.startswith("/runners/"):
        return True
    if not path.startswith("/api/runners/"):
        return False
    rest = path[len("/api/runners/"):].strip("/")
    if rest in ("register", "deregister", "disconnect", "heartbeat", "tasks/claim"):
        return True
    if rest.startswith("tasks/"):
        after = rest[len("tasks/"):]
        if after:
            parts = after.split("/")
            if len(parts) == 1:
                return True
            action = "/".join(parts[1:])
            if action in (
                "start",
                "lease/renew",
                "events",
                "complete",
                "control",
                "input-file",
                "output-file",
            ):
                return True
    return False


_PUBLIC_API_PATHS = {
    "/api/health",
    "/api/auth/password",
    "/api/auth/setup",
    "/api/auth/register",
    "/api/auth/current",
    "/api/auth/exchange",
    "/api/auth/logout",
    "/api/auth/local",
    "/api/auth/photo",
    "/api/auth/gongfeng/start",
    "/api/auth/gongfeng/callback",
}


def protected_access_path(path: str) -> bool:
    if path == INSIGHT_INGEST_PATH:
        return False
    if is_knowledge_oauth_callback_path(path):
        return False
    if path == "/mcp":
        return True
    if not path.startswith("/api/"):
        return False
    if is_runner_agent_path(path):
        return False
    if path in _PUBLIC_API_PATHS:
        return False
    if path.startswith("/api/auth/photo/"):
        return False
    return path != "/api/auth/tokens" and not path.startswith("/api/auth/tokens/")


def bearer_token(request: Request) -> tuple[str, bool]:
    header = request.headers.get("authorization", "") or ""
    value = header.strip()
    scheme, sep, raw = value.partition(" ")
    raw = raw.strip()
    return raw, bool(sep and scheme.lower() == "bearer" and raw != "")


def _auth_client(server: Any) -> Any:
    client = getattr(server, "auth_client", None) if server is not None else None
    if client is not None:
        return client
    try:
        from hhcortex.auth.client import new_client_from_env

        client = new_client_from_env()
        if server is not None:
            try:
                server.auth_client = client
            except Exception:
                pass
        return client
    except Exception:
        return None


# ---------------------------------------------------------------------------
# User resolution


def domain_user_to_auth(user: Any) -> Any:
    from hhcortex.auth.types import AuthUser

    login = getattr(user, "login_name", "") or ""
    return AuthUser(
        id=int(getattr(user, "id", 0) or 0),
        staff_id=int(getattr(user, "staff_id", 0) or 0),
        login_name=login,
        chinese_name=getattr(user, "chinese_name", "") or "",
        dept_id=int(getattr(user, "dept_id", 0) or 0),
        dept_name=getattr(user, "dept_name", "") or "",
        is_guest=False,
        is_platform_admin=_allowlist_admin(login) or _domain_is_platform_admin(user),
        auth_time=_now_utc_rfc3339(),
    )


async def preview_local_auth_user(server: Any) -> Any:
    if _env("AGENTFLOW_PREVIEW_LOCAL_LOGIN").strip() != "1" or auth_required():
        return None
    store = _repo_of(server)
    if store is None:
        return None
    login = _env("AGENTFLOW_LOCAL_LOGIN_USER").strip()
    if not login:
        return None
    stored = await _user_by_login(store, login)
    if stored is None or _user_disabled(stored):
        return None
    user = domain_user_to_auth(stored)
    try:
        from hhcortex.auth.photo import avatar_url

        user.avatar_url = avatar_url(getattr(stored, "login_name", login), 100)
    except Exception:
        user.avatar_url = ""
    return user


async def request_user(request: Request, allow_bearer: bool = True, server: Any = None) -> Any:
    """Resolve the signed-in actor; returns AuthUser or None."""
    current = state_user(request.scope)
    if current is not None and not getattr(current, "is_guest", False):
        return current
    store = _repo_of(server)
    if allow_bearer:
        raw, ok = bearer_token(request)
        if ok:
            if store is None:
                return None
            token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            token = await _active_token_by_hash(store, token_hash, datetime.now(UTC))
            if token is not None:
                stored = await _user_by_id(store, getattr(token, "user_id", 0))
                if stored is not None and not _user_disabled(stored):
                    return domain_user_to_auth(stored)
            return None

    cookie_value = ""
    try:
        cookie_value = request.cookies.get(AUTH_COOKIE_NAME, "") or ""
    except Exception:
        cookie_value = ""
    if not cookie_value:
        return await preview_local_auth_user(server)
    client = _auth_client(server)
    if client is None:
        return await preview_local_auth_user(server)
    try:
        user = client.parse_signed_user(cookie_value)
    except Exception:
        return await preview_local_auth_user(server)
    if user is None or getattr(user, "is_guest", False) or not (getattr(user, "login_name", "") or "").strip():
        return await preview_local_auth_user(server)
    if auth_session_expired(user):
        return await preview_local_auth_user(server)
    if store is not None:
        stored = await _user_by_login(store, user.login_name)
        if stored is not None:
            if _user_disabled(stored):
                return None
            user = dataclasses.replace(
                user,
                id=int(getattr(stored, "id", 0) or 0),
                staff_id=int(getattr(stored, "staff_id", 0) or 0),
                chinese_name=getattr(stored, "chinese_name", "") or "",
                dept_id=int(getattr(stored, "dept_id", 0) or 0),
                dept_name=getattr(stored, "dept_name", "") or "",
            )
    return user


async def annotate_user(server: Any, user: Any) -> Any:
    if user is None or getattr(user, "is_guest", False):
        return user
    store = _repo_of(server)
    if store is not None:
        user.is_platform_admin = await _store_is_platform_admin(store, user.login_name)
        return user
    user.is_platform_admin = _allowlist_admin(user.login_name)
    return user


async def is_platform_admin(request: Request, server: Any = None) -> bool:
    user = await request_user(request, True, server)
    if user is None:
        return False
    store = _repo_of(server)
    if store is not None:
        return await _store_is_platform_admin(store, user.login_name)
    return _allowlist_admin(user.login_name)


async def interactive_token_owner(request: Request, server: Any = None) -> Any:
    _raw, bearer = bearer_token(request)
    if bearer:
        return None
    return await request_user(request, False, server)


# ---------------------------------------------------------------------------
# Admin write helpers


def lang_text(request: Request, zh: str, en: str) -> str:
    from .language import request_language

    lang = request_language(request)
    if lang == "en":
        return en
    return zh


async def platform_admin_write(request: Request, server: Any = None) -> Response | None:
    """Returns a 403 Response when denied, None when allowed."""
    if not await is_platform_admin(request, server):
        message = lang_text(
            request,
            "只有平台管理员可以执行该操作",
            "Only platform administrators can perform this action.",
        )
        return gh.json_response({"error": message}, 403)
    return await require_write_origin(request)


async def require_write_origin(request: Request) -> Response | None:
    _raw, bearer = bearer_token(request)
    if bearer:
        return None
    origin = request.headers.get("origin", "") or ""
    request_host = request.headers.get("host", "") or ""
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return gh.json_response({"error": "invalid request origin"}, 403)
    host = parsed.netloc
    if "@" in host:
        host = host.rsplit("@", 1)[-1]
    if (
        not origin
        or parsed.scheme not in ("http", "https")
        or not host
        or host != request_host
    ):
        return gh.json_response({"error": "invalid request origin"}, 403)
    return None


# ---------------------------------------------------------------------------
# Middleware


def _constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class UserAccessAuthMiddleware:
    def __init__(self, app: Any, server: Any = None) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        user = await request_user(request, True, self.server)
        if auth_required() and protected_access_path(scope.get("path", "")) and user is None:
            response = gh.json_response(
                {"error": "authentication required"},
                401,
                {"www-authenticate": 'Bearer realm="AgentFlow"'},
            )
            await response(scope, receive, send)
            return
        if user is not None:
            set_request_user(scope, user)
        await self.app(scope, receive, send)


class BasicAuthMiddleware:
    def __init__(self, app: Any, server: Any = None, user: str = "", password: str = "") -> None:
        self.app = app
        self.server = server
        self.user = user
        self.password = password

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path == INSIGHT_INGEST_PATH or path.startswith(("/runners/", "/internal/agent-tools/")):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        scheme, _sep, rest = request.headers.get("authorization", "").partition(" ")
        ok = False
        if scheme.lower() == "basic" and rest.strip():
            import base64

            try:
                decoded = base64.b64decode(rest.strip()).decode("utf-8")
            except Exception:
                decoded = ""
            got_user, colon, got_pass = decoded.partition(":")
            ok = (
                bool(colon)
                and _constant_time_equals(got_user, self.user)
                and _constant_time_equals(got_pass, self.password)
            )
        if not ok:
            if path.startswith("/api/otel/") and gh.is_loopback_addr(gh.scope_client_addr(scope)):
                await self.app(scope, receive, send)
                return
            response = gh.json_response(
                {"error": "authentication required"},
                401,
                {"www-authenticate": 'Basic realm="AgentFlow"'},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Small server-facing conveniences used by domain handlers


async def current_user(request: Request, server: Any, allow_bearer: bool = True) -> Any:
    return await request_user(request, allow_bearer, server)


async def require_login(request: Request, server: Any, allow_bearer: bool = True) -> tuple[Any, Response | None]:
    user = await request_user(request, allow_bearer, server)
    if user is None:
        message = lang_text(
            request,
            "请先登录",
            "Sign in to continue.",
        )
        return None, gh.json_response({"error": message}, 401)
    await annotate_user(server, user)
    return user, None


__all__ = [
    "ACCOUNT_DISABLED_MESSAGE",
    "AUTH_COOKIE_NAME",
    "INSIGHT_INGEST_PATH",
    "BasicAuthMiddleware",
    "UserAccessAuthMiddleware",
    "annotate_user",
    "auth_required",
    "auth_session_expired",
    "bearer_token",
    "current_user",
    "domain_user_to_auth",
    "interactive_token_owner",
    "is_knowledge_oauth_callback_path",
    "is_platform_admin",
    "is_runner_agent_path",
    "lang_text",
    "platform_admin_write",
    "preview_local_auth_user",
    "protected_access_path",
    "request_user",
    "require_login",
    "require_write_origin",
    "scheduler_enabled",
    "set_request_user",
    "state_user",
]
