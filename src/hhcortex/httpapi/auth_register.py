"""Browser self-registration and first-run setup state."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh

_LOGGER = logging.getLogger("hhcortex.httpapi")

LOGIN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,63}$")
WELCOME_PROJECT_ID = "welcome"

_REGISTER_LOCKS: dict[int, asyncio.Lock] = {}


def _register_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    key = id(loop)
    lock = _REGISTER_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _REGISTER_LOCKS[key] = lock
    return lock


def signup_enabled() -> bool:
    raw = os.environ.get("AGENTFLOW_ALLOW_SIGNUP", "").strip().lower()
    return raw not in ("0", "false", "no", "off")


async def join_welcome_project(store: Any, user_id: int) -> None:
    if store is None:
        return
    projects = getattr(store, "projects", None)
    if projects is None:
        return
    get_project = getattr(projects, "project", None) or getattr(projects, "Project", None)
    if not callable(get_project):
        return
    project = await gh.await_maybe(get_project(WELCOME_PROJECT_ID))
    if project is None:
        return
    members = list(getattr(project, "members", None) or [])
    for member in members:
        if int(getattr(member, "user_id", 0) or 0) == int(user_id):
            return
    from hhcortex.domain.models import ProjectMember

    members.append(ProjectMember(user_id=int(user_id), role="member"))
    project.members = members
    put_project = getattr(projects, "put_project", None) or getattr(projects, "PutProject", None)
    if not callable(put_project):
        return
    try:
        await gh.await_maybe(put_project(project))
    except Exception as err:
        _LOGGER.warning("join welcome project: %s", err)


class AuthRegisterMixin:
    """Adds setup/register endpoints to the shared AuthHandlers instance."""

    async def local_signup_options(self) -> tuple[bool, bool]:
        from hhcortex.repo.users import BUILTIN_PLATFORM_ADMINS, env_platform_admins

        from .auth import _cfg_get, _client_config, trust_gateway_identity_headers

        cfg = _client_config(self.auth_client())
        sso = (
            _cfg_get(cfg, "app_token", "AppToken").strip() != ""
            and _cfg_get(cfg, "login_url", "LoginURL").strip() != ""
        )
        if trust_gateway_identity_headers() or sso:
            return False, False
        users = getattr(self.store, "users", None) if self.store is not None else None
        if users is None:
            raise RuntimeError("user store is unavailable")
        count_fn = getattr(users, "local_account_count", None) or getattr(users, "LocalAccountCount", None)
        if not callable(count_fn):
            raise RuntimeError("local account store is unavailable")
        count = int(await gh.await_maybe(count_fn()) or 0)
        needs_setup = (
            count == 0
            and len(env_platform_admins()) == 0
            and len(BUILTIN_PLATFORM_ADMINS) == 0
        )
        return needs_setup, needs_setup or signup_enabled()

    async def auth_setup(self, request: Request) -> Response:
        try:
            needs_setup, allowed = await self.local_signup_options()
        except Exception:
            return gh.json_response({"error": "无法读取注册状态"}, 503)
        return gh.json_response({"needsSetup": needs_setup, "signupEnabled": allowed})

    async def auth_register(self, request: Request) -> Response:
        from hhcortex.repo.users import (
            MAX_PASSWORD_LENGTH,
            MIN_PASSWORD_LENGTH,
            LoginTakenError,
            is_allowlisted_platform_admin,
        )

        from .auth import _client_sign_user, _remote_ip

        if not self._same_origin(request):
            return gh.json_response({"error": "invalid request origin"}, 403)
        try:
            data = await gh.decode_limit(request, None, 4096)
        except gh.HTTPError:
            return gh.json_response({"error": "invalid registration request"}, 400)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return gh.json_response({"error": "invalid registration request"}, 400)
        raw_login = data.get("login")
        raw_password = data.get("password")
        if raw_login is None:
            raw_login = ""
        if raw_password is None:
            raw_password = ""
        if not isinstance(raw_login, str) or not isinstance(raw_password, str):
            return gh.json_response({"error": "invalid registration request"}, 400)
        login = raw_login.strip()
        password = raw_password
        if LOGIN_PATTERN.fullmatch(login) is None:
            return gh.json_response(
                {"error": "用户名需 2–64 位，以字母或数字开头，只能包含字母、数字、_ . -"},
                400,
            )
        password_bytes = len(password.encode("utf-8"))
        if password_bytes < MIN_PASSWORD_LENGTH or password_bytes > MAX_PASSWORD_LENGTH:
            return gh.json_response(
                {"error": f"密码需 {MIN_PASSWORD_LENGTH}–{MAX_PASSWORD_LENGTH} 个字符"},
                400,
            )
        if not self._allow_password_attempt(_remote_ip(request)):
            return gh.json_response({"error": "Too many attempts. Try again in a minute."}, 429)

        lock = _register_lock()
        async with lock:
            try:
                first, allowed = await self.local_signup_options()
            except Exception:
                return gh.json_response({"error": "无法读取注册状态"}, 503)
            if not allowed:
                return gh.json_response({"error": "自助注册已关闭，请联系管理员创建账号"}, 403)
            if is_allowlisted_platform_admin(login):
                return gh.json_response(
                    {"error": "该用户名是已配置的平台管理员，请由运维用账号命令创建，不能在浏览器中注册"},
                    403,
                )
            users = getattr(self.store, "users", None) if self.store is not None else None
            create = getattr(users, "create_local_account", None) if users is not None else None
            if not callable(create):
                return gh.respond(RuntimeError("local account store is unavailable"))
            user = None
            try:
                user = await gh.await_maybe(create(login, password, first))
            except LoginTakenError:
                return gh.json_response({"error": "该用户名已被使用"}, 409)
            except Exception as exc:
                return gh.respond(exc)
            if not first and user is not None:
                await join_welcome_project(self.store, int(getattr(user, "id", 0) or 0))

        if user is None:
            return gh.respond(RuntimeError("could not read account"))
        auth_user = ac.domain_user_to_auth(user)
        try:
            token = _client_sign_user(self.auth_client(), auth_user)
        except Exception as exc:
            return gh.respond(exc)
        annotated = await ac.annotate_user(self.server, auth_user)
        response = gh.json_response({"admin": first, "user": annotated})
        if token:
            response = self.set_auth_cookie(response, request, token)
        return response


def register_routes(server: Any) -> None:
    from .auth import get_auth_handlers

    h = get_auth_handlers(server)
    server.get("/api/auth/setup", h.auth_setup)
    server.post("/api/auth/register", h.auth_register)


__all__ = [
    "LOGIN_PATTERN",
    "WELCOME_PROJECT_ID",
    "AuthRegisterMixin",
    "join_welcome_project",
    "register_routes",
    "signup_enabled",
]