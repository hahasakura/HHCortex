"""Authentication session endpoints."""

from __future__ import annotations

import logging
import os
import secrets as _secrets  # noqa: F401 - kept for parity with sibling modules
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .auth_avatar import initials_avatar
from .auth_password import AuthPasswordMixin
from .auth_register import AuthRegisterMixin
from .server import HandlerBase

_LOGGER = logging.getLogger("hhcortex.httpapi")

AUTH_COOKIE_NAME = "agentflow_user"
AUTH_SESSION_TTL_SECONDS = 7 * 24 * 3600
GATEWAY_IDENTITY_SECRET_HEADER = "X-AgentFlow-Gateway-Secret"


def _now_rfc3339() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _parse_go_bool(raw: str) -> bool:
    value = (raw or "").strip()
    if value in ("1", "t", "T", "TRUE", "true", "True"):
        return True
    if value in ("0", "f", "F", "FALSE", "false", "False"):
        return False
    raise ValueError(f"invalid bool {raw!r}")


def _env_bool(name: str) -> bool:
    try:
        return _parse_go_bool(os.environ.get(name, ""))
    except ValueError:
        return False


def _header(request: Request, name: str, default: str = "") -> str:
    value = request.headers.get(name)
    return default if value is None else value


def _param(request: Request, name: str) -> str:
    params = request.path_params or {}
    return str(params.get(name, "") or "")


def _atoi(raw: str) -> int:
    value = (raw or "").strip()
    if value == "":
        return 0
    try:
        number = int(value, 10)
    except ValueError:
        return 0
    if number < -(1 << 63) or number > (1 << 63) - 1:
        return 0
    return number


def _client_config(client: Any) -> Any:
    if client is None:
        return None
    cfg = getattr(client, "config", None)
    if callable(cfg):
        try:
            return cfg()
        except Exception:
            return getattr(client, "cfg", None)
    if cfg is not None and not isinstance(cfg, (str, bytes)):
        return cfg
    return getattr(client, "cfg", None)


def _cfg_get(cfg: Any, *names: str, default: str = "") -> str:
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        for name in names:
            if name in cfg and cfg[name] is not None:
                return str(cfg[name])
        return default
    for name in names:
        if hasattr(cfg, name):
            value = getattr(cfg, name)
            if value is not None:
                return str(value)
    return default


def _client_sign_user(client: Any, user: Any) -> str:
    sign = getattr(client, "sign_user", None) or getattr(client, "SignUser", None)
    if callable(sign):
        return sign(user) or ""
    try:
        from hhcortex.auth.types import sign_user as _sign_user

        cfg = _client_config(client)
        secret = _cfg_get(cfg, "session_secret", "SessionSecret")
        return _sign_user(user, secret)
    except Exception:
        return ""


def _client_parse_signed_user(client: Any, token: str) -> Any:
    parse = getattr(client, "parse_signed_user", None) or getattr(client, "ParseSignedUser", None)
    if not callable(parse):
        return None
    try:
        return parse(token)
    except Exception:
        return None


def _client_login_url(client: Any, return_url: str) -> str:
    method = getattr(client, "login_url", None) or getattr(client, "LoginURL", None)
    if callable(method):
        try:
            return method(return_url) or ""
        except Exception:
            return "/login.html"
    return "/login.html"


def _client_exchange_code(client: Any, code: str) -> Any:
    method = getattr(client, "exchange_code", None) or getattr(client, "ExchangeCode", None)
    if not callable(method):
        return None
    try:
        return method(code)
    except Exception:
        return None


def _client_fetch_photo(client: Any, username: str, spec: int) -> Any:
    method = getattr(client, "fetch_photo", None) or getattr(client, "FetchPhoto", None)
    if not callable(method):
        raise TypeError("photo service is not configured")
    return method(username, spec)


def _avatar_url(login_name: str, spec: int = 100) -> str:
    try:
        from hhcortex.auth.photo import avatar_url

        return avatar_url(login_name, spec)
    except Exception:
        return ""


def _fallback_guest_user() -> Any:
    try:
        from hhcortex.auth.client import fallback_guest_user

        return fallback_guest_user()
    except Exception:
        from hhcortex.auth.types import AuthUser

        return AuthUser(
            login_name="guest",
            chinese_name="访客",
            dept_name="访客",
            is_guest=True,
            auth_time=_now_rfc3339(),
        )


def _user_disabled(user: Any) -> bool:
    if user is None:
        return False
    disabled = getattr(user, "disabled", None)
    if callable(disabled):
        try:
            return bool(disabled())
        except Exception:
            disabled = None
    try:
        from hhcortex.domain.user import user_disabled

        return bool(user_disabled(user))
    except Exception:
        disabled_at = getattr(getattr(user, "disabled_at", None), "year", 0)
        return bool(disabled_at and disabled_at > 1)


def _auth_user_to_domain(user: Any) -> Any:
    from hhcortex.domain import models

    return models.User(
        id=int(getattr(user, "id", 0) or 0),
        staff_id=int(getattr(user, "staff_id", 0) or 0),
        login_name=str(getattr(user, "login_name", "") or ""),
        chinese_name=str(getattr(user, "chinese_name", "") or ""),
        dept_id=int(getattr(user, "dept_id", 0) or 0),
        dept_name=str(getattr(user, "dept_name", "") or ""),
    )


def _remote_ip(request: Request) -> str:
    client = request.scope.get("client")
    if not client:
        return ""
    if isinstance(client, (tuple, list)):
        return str(client[0] or "")
    raw = str(client)
    if raw.count(":") == 1:
        return raw.rsplit(":", 1)[0]
    return raw


def trust_gateway_identity_headers() -> bool:
    return _env_bool("AGENTFLOW_TRUST_IDENTITY_HEADERS")


def gateway_login_name(request: Request) -> str:
    if not trust_gateway_identity_headers():
        return ""
    if not gh.is_loopback_addr(gh.scope_client_addr(request.scope)):
        return ""
    secret = os.environ.get("AGENTFLOW_IDENTITY_HEADER_SECRET", "").strip()
    if secret:
        got = (_header(request, GATEWAY_IDENTITY_SECRET_HEADER) or "").strip()
        if not (
            len(got.encode("utf-8")) == len(secret.encode("utf-8"))
            and ac._constant_time_equals(got, secret)
        ):
            return ""
    elif (
        _header(request, "X-Forwarded-For") != ""
        or _header(request, "Forwarded") != ""
        or _header(request, "X-Real-IP") != ""
    ):
        return ""
    login = _header(request, "Staffname").strip()
    if not login:
        login = _header(request, "x-staff-name").strip()
    return login


def secure_request(request: Request) -> bool:
    if request.scope.get("scheme") == "https":
        return True
    if (_header(request, "X-Forwarded-Proto").strip().lower()) == "https":
        return True
    return _env_bool("AGENTFLOW_SECURE_COOKIES")


def bare_hostname(hostport: str) -> str:
    hostport = (hostport or "").strip()
    host = hostport
    if host.startswith("["):
        end = host.find("]")
        if end >= 0:
            rest = host[end + 1 :]
            if rest.startswith(":") or rest == "":
                host = host[1:end]
    elif host.count(":") == 1:
        name, port = host.rsplit(":", 1)
        if port.isdigit() or port == "":
            host = name
    host = host.strip("[]").rstrip(".").strip().lower()
    return host


def _host_without_port(host: str) -> str:
    host = (host or "").strip()
    if host.startswith("["):
        end = host.find("]")
        if end >= 0:
            return host[: end + 1]
    if host.count(":") == 1:
        return host.rsplit(":", 1)[0]
    return host


def _cookie_header(name: str, value: str, request: Request, domain: str, *, clear: bool) -> str:
    parts = [f"{name}={value}"]
    parts.append("Path=/")
    if domain:
        parts.append(f"Domain={domain}")
    if clear:
        parts.append("Expires=Thu, 01 Jan 1970 00:00:00 GMT")
        parts.append("Max-Age=0")
    else:
        parts.append(f"Max-Age={AUTH_SESSION_TTL_SECONDS}")
    parts.append("HttpOnly")
    if secure_request(request):
        parts.append("Secure")
    parts.append("SameSite=Lax")
    return "; ".join(parts)


class AuthHandlers(AuthPasswordMixin, AuthRegisterMixin, HandlerBase):
    """Session-authentication handler group."""

    def __init__(self, server: Any) -> None:
        super().__init__(server)
        self.password_limiter: Any = None
        self.password_limiter_lock: Any = None

    # -- collaborators ------------------------------------------------------

    def auth_client(self) -> Any:
        return ac._auth_client(self.server)

    def app_domain(self) -> str:
        return _cfg_get(_client_config(self.auth_client()), "app_domain", "AppDomain")

    def auth_host(self) -> str:
        return _cfg_get(_client_config(self.auth_client()), "auth_host", "AuthHost")

    async def _user_by_login(self, login: str) -> Any:
        store = self.store
        users = getattr(store, "users", None) if store is not None else None
        if users is None:
            return None
        method = getattr(users, "user_by_login_name", None) or getattr(users, "UserByLoginName", None)
        if not callable(method):
            return None
        return await gh.await_maybe(method(login))

    async def login_disabled(self, login: str) -> bool:
        if self.store is None or (login or "").strip() == "":
            return False
        stored = await self._user_by_login(login)
        return stored is not None and _user_disabled(stored)

    # -- cookie helpers -----------------------------------------------------

    def _cookie_domain(self, request: Request) -> str:
        app_domain = self.app_domain()
        if app_domain == "":
            return ""
        host = _host_without_port(_header(request, "Host"))
        if host == app_domain or host.endswith("." + app_domain):
            return app_domain
        return ""

    def set_auth_cookie(self, response: Response, request: Request, token: str) -> Response:
        header = _cookie_header(
            AUTH_COOKIE_NAME,
            token,
            request,
            self._cookie_domain(request),
            clear=False,
        )
        response.headers.append("set-cookie", header)
        return response

    def clear_auth_cookie(self, response: Response, request: Request) -> Response:
        header = _cookie_header(
            AUTH_COOKIE_NAME,
            "",
            request,
            self._cookie_domain(request),
            clear=True,
        )
        response.headers.append("set-cookie", header)
        return response

    def _clear_cookie_only(self, request: Request) -> None:
        # Used when authCurrent clears an expired cookie and then falls through
        # to the guest response, which must still carry the clearing header.
        header = _cookie_header(
            AUTH_COOKIE_NAME,
            "",
            request,
            self._cookie_domain(request),
            clear=True,
        )
        self._pending_cookies = getattr(self, "_pending_cookies", [])
        self._pending_cookies.append(header)

    def _apply_pending_cookies(self, response: Response, request: Request) -> Response:
        pending = getattr(self, "_pending_cookies", None)
        if pending:
            for header in pending:
                response.headers.append("set-cookie", header)
            self._pending_cookies = []
        return response

    # -- return URL ---------------------------------------------------------

    async def _get_return_url(self, request: Request) -> str:
        scheme = request.scope.get("scheme", "http")
        proto = "https" if scheme == "https" else "http"
        if (_header(request, "X-Forwarded-Proto").strip().lower()) == "https":
            proto = "https"
        host = _header(request, "Host")
        if host == "":
            host = self.app_domain()
        origin = f"{proto}://{host}"
        candidates = [request.query_params.get("return_url", ""), _header(request, "Referer")]
        for raw in candidates:
            safe, ok = self._safe_return_url(request, origin, raw)
            if ok:
                return safe
        return origin + "/"

    def _safe_return_url(self, request: Request, origin: str, raw: str) -> tuple[str, bool]:
        raw = (raw or "").strip()
        if raw == "" or any(ch in raw for ch in "\\\r\n\t"):
            return "", False
        if raw.startswith("/") and not raw.startswith("//"):
            raw = origin + raw
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return "", False
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.scheme not in ("http", "https")
            or not parsed.netloc
        ):
            return "", False
        if not self._allowed_return_host(request, parsed.hostname or ""):
            return "", False
        return parsed.geturl(), True

    def _allowed_return_host(self, request: Request, host: str) -> bool:
        host = bare_hostname(host)
        if host == "":
            return False
        req_host = bare_hostname(_header(request, "Host"))
        if req_host != "" and host == req_host:
            return True
        app_domain = bare_hostname(self.app_domain()).lstrip(".")
        return app_domain != "" and (host == app_domain or host.endswith("." + app_domain))

    # -- users table reconciliation ----------------------------------------

    async def sync_auth_user_record(self, user: Any, source: str) -> None:
        store = self.store
        if store is None:
            return
        users = getattr(store, "users", None)
        if users is None:
            return
        existing = await self._user_by_login(user.login_name)
        if existing is not None:
            user.id = int(getattr(existing, "id", 0) or 0)
            if getattr(existing, "chinese_name", ""):
                user.chinese_name = existing.chinese_name
            if getattr(existing, "dept_name", ""):
                user.dept_name = existing.dept_name
            if int(getattr(existing, "dept_id", 0) or 0) > 0:
                user.dept_id = int(existing.dept_id)
            if int(getattr(existing, "staff_id", 0) or 0) > 0 and int(getattr(user, "staff_id", 0) or 0) == 0:
                user.staff_id = int(existing.staff_id)
            return
        put = getattr(users, "put_user", None) or getattr(users, "PutUser", None)
        if not callable(put):
            return
        try:
            await gh.await_maybe(put(_auth_user_to_domain(user)))
        except Exception as err:
            _LOGGER.warning("[auth] persist %s user %s failed: %s", source, user.login_name, err)
            return
        saved = await self._user_by_login(user.login_name)
        if saved is not None:
            user.id = int(getattr(saved, "id", 0) or 0)

    # -- responses ----------------------------------------------------------

    async def _current_payload(self, request: Request, user: Any, auth_required: bool) -> Response:
        annotated = await ac.annotate_user(self.server, user)
        payload = {
            "appDomain": self.app_domain(),
            "authRequired": auth_required,
            "user": annotated,
        }
        return gh.json_response(payload)

    async def _disabled_guest(self, request: Request) -> Response:
        guest = _fallback_guest_user()
        login_url = _client_login_url(self.auth_client(), await self._get_return_url(request))
        payload = {
            "accountDisabled": True,
            "appDomain": self.app_domain(),
            "authRequired": ac.auth_required(),
            "error": ac.ACCOUNT_DISABLED_MESSAGE,
            "loginUrl": login_url,
            "user": guest,
        }
        return gh.json_response(payload)

    # -- endpoints ----------------------------------------------------------

    async def auth_local(self, request: Request) -> Response:
        login = os.environ.get("AGENTFLOW_LOCAL_LOGIN_USER", "").strip()
        enabled = (
            login != ""
            and gh.is_loopback_addr(gh.scope_client_addr(request.scope))
            and _header(request, "X-Forwarded-For") == ""
            and _header(request, "Forwarded") == ""
        )
        if request.method.upper() == "GET":
            return gh.json_response({"enabled": enabled})
        if not enabled or not self._same_origin(request):
            return gh.json_response({"error": "本地验收登录未启用或请求来源不允许"}, 403)
        stored = await self._user_by_login(login)
        if stored is None:
            return gh.json_response({"error": "本地验收用户不存在"}, 404)
        if _user_disabled(stored):
            return gh.json_response({"code": "account_disabled", "error": ac.ACCOUNT_DISABLED_MESSAGE}, 403)
        from hhcortex.auth.types import AuthUser

        user = AuthUser(
            id=int(getattr(stored, "id", 0) or 0),
            staff_id=int(getattr(stored, "staff_id", 0) or 0),
            login_name=str(getattr(stored, "login_name", "") or ""),
            chinese_name=str(getattr(stored, "chinese_name", "") or ""),
            dept_id=int(getattr(stored, "dept_id", 0) or 0),
            dept_name=str(getattr(stored, "dept_name", "") or ""),
            is_guest=False,
            auth_time=_now_rfc3339(),
            avatar_url=_avatar_url(str(getattr(stored, "login_name", "") or ""), 100),
        )
        try:
            token = _client_sign_user(self.auth_client(), user)
        except Exception as exc:
            return gh.respond(exc)
        annotated = await ac.annotate_user(self.server, user)
        response = gh.json_response({"user": annotated})
        if token:
            self.set_auth_cookie(response, request, token)
        return response

    def _same_origin(self, request: Request) -> bool:
        origin = _header(request, "Origin")
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        host = parsed.netloc.rsplit("@", 1)[-1]
        return (
            parsed.scheme in ("http", "https")
            and parsed.netloc != ""
            and host == _header(request, "Host")
        )

    async def auth_current(self, request: Request) -> Response:
        self._pending_cookies = []
        # 1. Authenticating gateway identity headers.
        staff_name = gateway_login_name(request)
        if staff_name != "":
            staff_id = _atoi(_header(request, "Staffid"))
            if staff_id == 0:
                staff_id = _atoi(_header(request, "x-staff-id"))
            if await self.login_disabled(staff_name):
                response = await self._disabled_guest(request)
                return self.clear_auth_cookie(response, request)
            from hhcortex.auth.types import AuthUser

            user = AuthUser(
                staff_id=staff_id,
                login_name=staff_name,
                chinese_name=staff_name,
                is_guest=False,
                auth_time=_now_rfc3339(),
            )
            await self.sync_auth_user_record(user, "gateway")
            user.avatar_url = _avatar_url(user.login_name, 100)
            try:
                token = _client_sign_user(self.auth_client(), user)
            except Exception:
                token = ""
            if token:
                response = await self._current_payload(request, user, ac.auth_required())
                return self.set_auth_cookie(response, request, token)
            return await self._current_payload(request, user, ac.auth_required())

        # 2. Business cookie (agentflow_user).
        cookie_value = request.cookies.get(AUTH_COOKIE_NAME, "") or ""
        if cookie_value:
            user = _client_parse_signed_user(self.auth_client(), cookie_value)
            if user is not None and not getattr(user, "is_guest", False):
                if ac.auth_session_expired(user):
                    self._clear_cookie_only(request)
                elif await self.login_disabled(getattr(user, "login_name", "")):
                    response = await self._disabled_guest(request)
                    return self.clear_auth_cookie(response, request)
                else:
                    if getattr(user, "login_name", ""):
                        await self.sync_auth_user_record(user, "cookie")
                        user.avatar_url = _avatar_url(user.login_name, 100)
                    try:
                        token = _client_sign_user(self.auth_client(), user)
                    except Exception:
                        token = ""
                    response = await self._current_payload(request, user, ac.auth_required())
                    response = self._apply_pending_cookies(response, request)
                    if token:
                        response = self.set_auth_cookie(response, request, token)
                    return response

        # Preview-only local acceptance login.
        preview_user = await ac.preview_local_auth_user(self.server)
        if preview_user is not None:
            try:
                token = _client_sign_user(self.auth_client(), preview_user)
            except Exception:
                token = ""
            response = await self._current_payload(request, preview_user, False)
            response = self._apply_pending_cookies(response, request)
            if token:
                response = self.set_auth_cookie(response, request, token)
            return response

        # 3. Guest fallback with the login redirect URL.
        return_url = await self._get_return_url(request)
        login_url = _client_login_url(self.auth_client(), return_url)
        payload = {
            "appDomain": self.app_domain(),
            "authRequired": ac.auth_required(),
            "loginUrl": login_url,
            "user": _fallback_guest_user(),
        }
        response = gh.json_response(payload)
        return self._apply_pending_cookies(response, request)

    async def auth_exchange(self, request: Request) -> Response:
        code = request.query_params.get("code", "").strip()
        if code == "" and request.method.upper() == "POST":
            try:
                data = await gh.decode_optional(request)
            except gh.HTTPError as exc:
                return gh.json_response({"error": exc.message}, exc.status)
            if isinstance(data, dict):
                raw_code = data.get("code")
                code = raw_code.strip() if isinstance(raw_code, str) else ""
        if code == "":
            return gh.json_response({"error": "code is required"}, 400)
        user = await gh.await_maybe(_client_exchange_code(self.auth_client(), code))
        if user is None:
            user = _fallback_guest_user()
        if user is not None and not getattr(user, "is_guest", False) and getattr(user, "login_name", "") and self.store is not None:
            users = getattr(self.store, "users", None)
            put = getattr(users, "put_user", None) if users is not None else None
            if callable(put):
                try:
                    await gh.await_maybe(put(_auth_user_to_domain(user)))
                except Exception as err:
                    _LOGGER.warning("[auth] persist user %s failed: %s", user.login_name, err)
                else:
                    saved = await self._user_by_login(user.login_name)
                    if saved is not None:
                        user.id = int(getattr(saved, "id", 0) or 0)
        if user is not None and not getattr(user, "is_guest", False) and await self.login_disabled(user.login_name):
            return await self._disabled_guest(request)
        if user is not None and not getattr(user, "is_guest", False) and getattr(user, "login_name", ""):
            user.avatar_url = _avatar_url(user.login_name, 100)
        try:
            token = _client_sign_user(self.auth_client(), user)
        except Exception as exc:
            return gh.respond(exc)
        response = await self._current_payload(request, user, ac.auth_required())
        if token:
            response = self.set_auth_cookie(response, request, token)
        return response

    async def auth_logout(self, request: Request) -> Response:
        response = gh.json_response({"user": _fallback_guest_user()})
        return self.clear_auth_cookie(response, request)

    async def auth_photo(self, request: Request) -> Response:
        username = _param(request, "username").strip()
        spec_str = _param(request, "spec").strip()
        if username == "":
            username = request.query_params.get("username", "").strip()
        if spec_str == "":
            spec_str = request.query_params.get("spec", "").strip()
        if username == "":
            current = await ac.request_user(request, False, self.server)
            if current is not None and not getattr(current, "is_guest", False) and getattr(current, "login_name", ""):
                username = current.login_name
        if username == "":
            return gh.json_response({"error": "username is required"}, 400)

        spec = 100
        if spec_str != "":
            parsed = _atoi(spec_str)
            if parsed > 0:
                spec = parsed

        if self.auth_host() == "":
            try:
                from hhcortex.auth.photo import sanitize_username

                name = sanitize_username(username)
            except Exception:
                return gh.json_response({"error": "invalid username"}, 400)
            return Response(
                content=initials_avatar(name),
                status_code=200,
                headers={
                    "content-type": "image/svg+xml",
                    "cache-control": "public, max-age=86400",
                },
            )

        try:
            data, content_type = await gh.await_maybe(_client_fetch_photo(self.auth_client(), username, spec))
        except Exception as exc:
            name = type(exc).__name__
            if name == "PhotoNotFoundError":
                return gh.json_response({"error": "photo not found"}, 404)
            if name == "InvalidUsernameError":
                return gh.json_response({"error": "invalid username"}, 400)
            return gh.json_response({"error": str(exc)}, 502)
        headers = {"content-type": content_type or "image/png", "cache-control": "public, max-age=86400"}
        return Response(content=data, status_code=200, headers=headers)


def get_auth_handlers(server: Any) -> AuthHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("auth")
    if existing is None:
        existing = AuthHandlers(server)
        handlers["auth"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_auth_handlers(server)
    server.get("/api/auth/current", h.auth_current)
    server.get("/api/auth/local", h.auth_local)
    server.post("/api/auth/local", h.auth_local)
    server.get("/api/auth/exchange", h.auth_exchange)
    server.post("/api/auth/exchange", h.auth_exchange)
    server.post("/api/auth/logout", h.auth_logout)
    server.get("/api/auth/photo", h.auth_photo)
    server.get("/api/auth/photo/:spec/:username", h.auth_photo)


__all__ = [
    "AUTH_COOKIE_NAME",
    "AUTH_SESSION_TTL_SECONDS",
    "AuthHandlers",
    "bare_hostname",
    "gateway_login_name",
    "get_auth_handlers",
    "register_routes",
    "secure_request",
    "trust_gateway_identity_headers",
]