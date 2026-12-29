"""Local password login."""

from __future__ import annotations

import threading
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh

PASSWORD_ATTEMPT_LIMIT = 10
PASSWORD_ATTEMPT_WINDOW_SECONDS = 60.0
PASSWORD_ATTEMPT_SOURCES = 4096


class PasswordLimiter:
    """Per-server brute-force budget shared by login and registration."""

    def __init__(self, now: Any = None) -> None:
        self._entries: dict[str, list[Any]] = {}
        self._lock = threading.Lock()
        self.now = now or time.time

    def allow(self, ip: str) -> bool:
        with self._lock:
            now = float(self.now())
            for key in [key for key, value in self._entries.items() if now > value[1]]:
                del self._entries[key]
            value = self._entries.get(ip)
            count = int(value[0]) if value is not None else 0
            if count >= PASSWORD_ATTEMPT_LIMIT or (count == 0 and len(self._entries) >= PASSWORD_ATTEMPT_SOURCES):
                return False
            if value is None:
                value = [0, now + PASSWORD_ATTEMPT_WINDOW_SECONDS]
            value[0] = count + 1
            self._entries[ip] = value
            return True


class AuthPasswordMixin:
    """Adds ``authPassword`` to the shared AuthHandlers instance."""

    def _allow_password_attempt(self, ip: str) -> bool:
        lock = getattr(self, "password_limiter_lock", None)
        if lock is None:
            lock = threading.Lock()
            self.password_limiter_lock = lock
        with lock:
            limiter = getattr(self, "password_limiter", None)
            if limiter is None:
                limiter = PasswordLimiter()
                self.password_limiter = limiter
        return limiter.allow(ip)

    async def auth_password(self, request: Request) -> Response:
        from .auth import _client_sign_user, _remote_ip

        if not self._same_origin(request):
            return gh.json_response({"error": "invalid request origin"}, 403)
        if not self._allow_password_attempt(_remote_ip(request)):
            return gh.json_response({"error": "Too many attempts. Try again in a minute."}, 429)
        try:
            data = await gh.decode_limit(request, None, 4096)
        except gh.HTTPError:
            return gh.json_response({"error": "invalid login request"}, 400)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return gh.json_response({"error": "invalid login request"}, 400)
        raw_login = data.get("login")
        raw_password = data.get("password")
        if raw_login is None:
            raw_login = ""
        if raw_password is None:
            raw_password = ""
        if not isinstance(raw_login, str) or not isinstance(raw_password, str):
            return gh.json_response({"error": "invalid login request"}, 400)
        login = raw_login
        password = raw_password
        if len(login.encode("utf-8")) > 64 or len(password.encode("utf-8")) > 72:
            return gh.json_response({"error": "invalid login request"}, 400)

        store = self.store
        users = getattr(store, "users", None) if store is not None else None
        stored = None
        if users is not None:
            lookup = getattr(users, "user_by_login_name", None) or getattr(users, "UserByLoginName", None)
            if callable(lookup):
                stored = await gh.await_maybe(lookup(login))
        found = stored is not None
        user_id = int(getattr(stored, "id", 0) or 0) if found else 0
        valid = False
        if users is not None:
            check = getattr(users, "check_local_password", None) or getattr(users, "CheckLocalPassword", None)
            if callable(check):
                try:
                    valid = bool(await gh.await_maybe(check(user_id, password)))
                except Exception:
                    valid = False
        if not found or not valid:
            return gh.json_response({"error": "Invalid username or password"}, 401)
        disabled = getattr(stored, "disabled", None)
        is_disabled = bool(disabled()) if callable(disabled) else False
        if is_disabled:
            return gh.json_response({"code": "account_disabled", "error": ac.ACCOUNT_DISABLED_MESSAGE}, 403)
        user = ac.domain_user_to_auth(stored)
        try:
            token = _client_sign_user(self.auth_client(), user)
        except Exception as exc:
            return gh.respond(exc)
        annotated = await ac.annotate_user(self.server, user)
        response = gh.json_response({"user": annotated})
        if token:
            response = self.set_auth_cookie(response, request, token)
        return response


def register_routes(server: Any) -> None:
    from .auth import get_auth_handlers

    h = get_auth_handlers(server)
    server.post("/api/auth/password", h.auth_password)


__all__ = [
    "PASSWORD_ATTEMPT_LIMIT",
    "PASSWORD_ATTEMPT_SOURCES",
    "PASSWORD_ATTEMPT_WINDOW_SECONDS",
    "AuthPasswordMixin",
    "PasswordLimiter",
    "register_routes",
]