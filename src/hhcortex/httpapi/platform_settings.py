"""Platform member accounts and shared CodeBuddy key."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .server import HandlerBase

SHARED_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
ENVIRONMENT_ERROR_ZH = "CodeBuddy 网络环境只能是国际站（留空）、国内站（internal）或 iOA（ioa）"
ENVIRONMENT_ERROR_EN = "CodeBuddy network environment must be Global (empty), China (internal), or iOA (ioa)."


def _users_repo(server: Any) -> Any:
    store = getattr(server, "store", None) if server is not None else None
    users = getattr(store, "users", None) if store is not None else None
    return users if users is not None else store


def _account_wire(account: dict[str, Any]) -> dict[str, Any]:
    """Render account time fields as RFC3339 strings."""
    out = dict(account)
    from hhcortex.domain.models import _wire_time

    for key in ("createdAt", "disabledAt"):
        value = out.get(key)
        if isinstance(value, dt.datetime):
            out[key] = _wire_time(value)
    return out


def shared_code_buddy_models(raw: list[str], lang: str = "zh") -> list[str]:
    """Validate the shared CodeBuddy allow list."""
    from hhcortex.repo.users_aux import MAX_SHARED_CODEBUDDY_MODELS

    if lang == "en":
        invalid_prefix = "Invalid model ID: "
        empty_message = "Select at least one allowed model."
        max_template = "Select at most %d models."
    else:
        invalid_prefix = "模型 ID 格式不正确："
        empty_message = "请至少选择一个允许使用的模型"
        max_template = "最多选择 %d 个模型"
    models: list[str] = []
    seen: set[str] = set()
    for value in raw:
        model_id = (value or "").strip()
        if model_id == "" or model_id in seen:
            continue
        if SHARED_MODEL_PATTERN.match(model_id) is None:
            raise ValueError(invalid_prefix + model_id)
        seen.add(model_id)
        models.append(model_id)
    if not models:
        raise ValueError(empty_message)
    if len(models) > MAX_SHARED_CODEBUDDY_MODELS:
        raise ValueError(max_template % MAX_SHARED_CODEBUDDY_MODELS)
    return models


async def _read_json_object(request: Request, limit: int, error_message: str) -> tuple[dict[str, Any] | None, Response | None]:
    try:
        data = await gh.decode_limit(request, None, limit)
    except gh.HTTPError:
        return None, gh.json_response({"error": error_message}, 400)
    if not isinstance(data, dict):
        return None, gh.json_response({"error": error_message}, 400)
    return data, None


class PlatformSettingsHandlers(HandlerBase):
    """Handler group for member accounts and the shared CodeBuddy key."""

    repo_property = property(lambda self: _users_repo(self.server))

    async def platform_accounts(self, request: Request) -> Response:
        if request.method.upper() != "GET":
            return await self.create_platform_account(request)
        if not await ac.is_platform_admin(request, self.server):
            message = ac.lang_text(
                request,
                "只有平台管理员可以查看成员账号",
                "Only platform administrators can view member accounts.",
            )
            return gh.json_response({"error": message}, 403)
        repo = _users_repo(self.server)
        try:
            accounts = await gh.await_maybe(repo.list_platform_accounts())
        except Exception as exc:
            return gh.respond(exc)
        from .auth_register import signup_enabled

        return gh.json_response(
            {
                "accounts": [_account_wire(account) for account in (accounts or [])],
                "signupEnabled": signup_enabled(),
            }
        )

    async def _valid_account_password(self, request: Request, password: str) -> Response | None:
        from hhcortex.repo.users import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH

        if (
            len(password.encode("utf-8")) < MIN_PASSWORD_LENGTH
            or len(password.encode("utf-8")) > MAX_PASSWORD_LENGTH
        ):
            template = ac.lang_text(
                request,
                "密码需 %d–%d 个字符",
                "Password must be %d–%d characters.",
            )
            return gh.json_response(
                {"error": template % (MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH)}, 400
            )
        return None

    async def create_platform_account(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        data, error = await _read_json_object(request, 4096, "invalid account request")
        if error is not None:
            return error
        assert data is not None
        login_value = data.get("loginName")
        password_value = data.get("password")
        admin_value = data.get("admin")
        if login_value is None:
            login_name = ""
        elif isinstance(login_value, str):
            login_name = login_value.strip()
        else:
            return gh.json_response({"error": "invalid account request"}, 400)
        if password_value is None:
            password = ""
        elif isinstance(password_value, str):
            password = password_value
        else:
            return gh.json_response({"error": "invalid account request"}, 400)
        if admin_value is None:
            admin = False
        elif isinstance(admin_value, bool):
            admin = admin_value
        else:
            return gh.json_response({"error": "invalid account request"}, 400)
        from .auth_register import LOGIN_PATTERN

        if LOGIN_PATTERN.match(login_name) is None:
            message = ac.lang_text(
                request,
                "用户名需 2–64 位，以字母或数字开头，只能包含字母、数字、_ . -",
                "Username must be 2–64 characters, start with a letter or digit, and use only letters, digits, _, ., or -.",
            )
            return gh.json_response({"error": message}, 400)
        password_error = await self._valid_account_password(request, password)
        if password_error is not None:
            return password_error
        from hhcortex.repo.users import LoginTakenError

        from . import auth_register

        repo = _users_repo(self.server)
        error_obj: Exception | None = None
        user: Any = None
        async with auth_register._register_lock():
            try:
                user = await gh.await_maybe(repo.create_local_account(login_name, password, admin))
            except Exception as exc:
                error_obj = exc
            if error_obj is None and user is not None:
                await auth_register.join_welcome_project(self.server.store, int(user.id))
        if isinstance(error_obj, LoginTakenError):
            message = ac.lang_text(
                request,
                "该用户名已被使用",
                "This username is already taken.",
            )
            return gh.json_response({"error": message}, 409)
        if error_obj is not None:
            return gh.respond(error_obj)
        return gh.json_response(await self.platform_account(int(user.id)), 201)

    async def platform_account(self, user_id: int) -> dict[str, Any]:
        repo = _users_repo(self.server)
        accounts = await gh.await_maybe(repo.list_platform_accounts())
        for account in accounts or []:
            if int(account.get("userId", 0) or 0) == user_id:
                return _account_wire(account)
        return {
            "userId": user_id,
            "loginName": "",
            "admin": False,
            "password": False,
            "codeBuddyApiKeyConfigured": False,
            "disabled": False,
        }

    @staticmethod
    def _parse_user_id(request: Request) -> int | None:
        try:
            user_id = int(str((request.path_params or {}).get("id", "") or ""))
        except ValueError:
            return None
        return user_id if user_id > 0 else None

    async def reset_platform_account_password(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        user_id = self._parse_user_id(request)
        if user_id is None:
            return gh.json_response({"error": "valid user id is required"}, 400)
        data, error = await _read_json_object(request, 4096, "invalid password request")
        if error is not None:
            return error
        assert data is not None
        password_value = data.get("password")
        if password_value is None:
            password = ""
        elif isinstance(password_value, str):
            password = password_value
        else:
            return gh.json_response({"error": "invalid password request"}, 400)
        password_error = await self._valid_account_password(request, password)
        if password_error is not None:
            return password_error
        account = await self.platform_account(user_id)
        if str(account.get("loginName", "") or "") == "":
            message = ac.lang_text(request, "账号不存在", "Account not found.")
            return gh.json_response({"error": message}, 404)
        if not bool(account.get("password", False)):
            message = ac.lang_text(
                request,
                "该账号不是用户名密码账号（例如通过 GitHub 登录），不能在这里设置密码",
                "This account does not use password sign-in (for example, it signs in via GitHub), so a password cannot be set here.",
            )
            return gh.json_response({"error": message}, 400)
        repo = _users_repo(self.server)
        try:
            await gh.await_maybe(repo.set_local_password(user_id, password))
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(account)

    async def set_platform_account_disabled(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        user_id = self._parse_user_id(request)
        if user_id is None:
            return gh.json_response({"error": "valid user id is required"}, 400)
        data, error = await _read_json_object(request, 4096, "disabled is required")
        if error is not None:
            return error
        assert data is not None
        disabled = data.get("disabled")
        if not isinstance(disabled, bool):
            return gh.json_response({"error": "disabled is required"}, 400)
        repo = _users_repo(self.server)
        try:
            accounts = await gh.await_maybe(repo.list_platform_accounts())
        except Exception as exc:
            return gh.respond(exc)
        target: dict[str, Any] | None = None
        active_admins = 0
        for account in accounts or []:
            if int(account.get("userId", 0) or 0) == user_id:
                target = account
            if bool(account.get("admin", False)) and not bool(account.get("disabled", False)):
                active_admins += 1
        if target is None:
            message = ac.lang_text(request, "账号不存在", "Account not found.")
            return gh.json_response({"error": message}, 404)
        actor = await ac.request_user(request, True, self.server)
        if disabled:
            if actor is not None and (
                int(getattr(actor, "id", 0) or 0) == user_id
                or str(getattr(actor, "login_name", "") or "") == str(target.get("loginName", "") or "")
            ):
                message = ac.lang_text(request, "不能停用自己的账号", "You cannot disable your own account.")
                return gh.json_response({"error": message}, 400)
            if (
                bool(target.get("admin", False))
                and not bool(target.get("disabled", False))
                and active_admins <= 1
            ):
                message = ac.lang_text(
                    request,
                    "这是最后一个可用的平台管理员，不能停用",
                    "Cannot disable the last active platform administrator.",
                )
                return gh.json_response({"error": message}, 400)
        by = str(getattr(actor, "login_name", "") or "") if actor is not None else ""
        try:
            await gh.await_maybe(repo.set_user_disabled(user_id, disabled, by))
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(await self.platform_account(user_id))

    async def platform_code_buddy_key(self, request: Request) -> Response:
        method = request.method.upper()
        if method == "GET":
            if not await ac.is_platform_admin(request, self.server):
                message = ac.lang_text(
                    request,
                    "只有平台管理员可以查看共享 Key",
                    "Only platform administrators can view the shared key.",
                )
                return gh.json_response({"error": message}, 403)
            repo = _users_repo(self.server)
            status = await gh.await_maybe(repo.platform_code_buddy_key_status())
            environment = str(getattr(status, "internet_environment", "") or "")
            if "environment" in request.query_params:
                from hhcortex.domain.user import (
                    code_buddy_uses_enterprise_endpoint,
                    normalize_code_buddy_internet_environment,
                )

                normalized, valid = normalize_code_buddy_internet_environment(
                    gh.query(request, "environment")
                )
                if not valid or code_buddy_uses_enterprise_endpoint(normalized):
                    return gh.json_response(
                        {"error": ac.lang_text(request, ENVIRONMENT_ERROR_ZH, ENVIRONMENT_ERROR_EN)},
                        400,
                    )
                environment = normalized
            api_key = ""
            shared, ok = await gh.await_maybe(repo.shared_code_buddy_key())
            if (
                ok
                and shared is not None
                and int(getattr(shared, "sponsor_id", 0) or 0) == 0
                and str(getattr(shared, "internet_environment", "") or "") == environment
            ):
                api_key = str(getattr(shared, "api_key", "") or "")
            from .assistant_models import load_assistant_models, refresh_cli_models

            refresh_cli_models(None, environment, api_key)
            catalog = list(load_assistant_models(environment, api_key).models)
            payload = status.to_wire() if hasattr(status, "to_wire") else dict(status)
            payload["catalog"] = catalog
            return gh.json_response(payload)
        if method == "PUT":
            return await self.save_platform_code_buddy_key(request)
        if method == "DELETE":
            failed = await ac.platform_admin_write(request, self.server)
            if failed is not None:
                return failed
            repo = _users_repo(self.server)
            try:
                await gh.await_maybe(repo.clear_platform_code_buddy_key())
            except Exception as exc:
                return gh.respond(exc)
            status = await gh.await_maybe(repo.platform_code_buddy_key_status())
            return gh.json_response(status)
        return gh.json_response({"error": "method not allowed"}, 405)

    async def save_platform_code_buddy_key(self, request: Request) -> Response:
        failed = await ac.platform_admin_write(request, self.server)
        if failed is not None:
            return failed
        data, error = await _read_json_object(request, 16 << 10, "invalid shared key request")
        if error is not None:
            return error
        assert data is not None
        from hhcortex.domain.user import (
            code_buddy_uses_enterprise_endpoint,
            normalize_code_buddy_internet_environment,
        )

        raw_env = data.get("internetEnvironment", "")
        if raw_env is None:
            raw_env = ""
        if not isinstance(raw_env, str):
            return gh.json_response({"error": "invalid shared key request"}, 400)
        environment, ok = normalize_code_buddy_internet_environment(raw_env)
        if not ok or code_buddy_uses_enterprise_endpoint(environment):
            return gh.json_response(
                {"error": ac.lang_text(request, ENVIRONMENT_ERROR_ZH, ENVIRONMENT_ERROR_EN)},
                400,
            )
        raw_key = data.get("apiKey", "")
        if raw_key is None:
            raw_key = ""
        if not isinstance(raw_key, str):
            return gh.json_response({"error": "invalid shared key request"}, 400)
        key = raw_key.strip()
        if len(key.encode("utf-8")) > 4096 or any(ch in key for ch in " \t\r\n"):
            message = ac.lang_text(request, "API Key 格式不正确", "Invalid API key format.")
            return gh.json_response({"error": message}, 400)
        raw_models = data.get("models", [])
        if raw_models is None:
            raw_models = []
        if not isinstance(raw_models, list) or not all(isinstance(item, str) for item in raw_models):
            return gh.json_response({"error": "invalid shared key request"}, 400)
        try:
            lang = "en" if ac.lang_text(request, "zh", "en") == "en" else "zh"
            models = shared_code_buddy_models(raw_models, lang)
        except ValueError as exc:
            return gh.json_response({"error": str(exc)}, 400)
        actor_id = 0
        current = await ac.request_user(request, True, self.server)
        if current is not None:
            actor_id = int(getattr(current, "id", 0) or 0)
        from hhcortex.repo.users_aux import (
            PlatformCodeBuddyKeyUpdate,
            SharedCodeBuddyKeyRequiredError,
        )

        repo = _users_repo(self.server)
        try:
            await gh.await_maybe(
                repo.set_platform_code_buddy_key(
                    PlatformCodeBuddyKeyUpdate(
                        api_key=key, internet_environment=environment, models=models
                    ),
                    actor_id,
                )
            )
        except SharedCodeBuddyKeyRequiredError:
            message = ac.lang_text(request, "请填写 CodeBuddy API Key", "Enter the CodeBuddy API key.")
            return gh.json_response({"error": message}, 400)
        except Exception as exc:
            return gh.respond(exc)
        status = await gh.await_maybe(repo.platform_code_buddy_key_status())
        return gh.json_response(status)


def get_platform_settings_handlers(server: Any) -> PlatformSettingsHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("platform_settings")
    if existing is None:
        existing = PlatformSettingsHandlers(server)
        handlers["platform_settings"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_platform_settings_handlers(server)
    server.get("/api/platform/accounts", h.platform_accounts)
    server.post("/api/platform/accounts", h.platform_accounts)
    server.put("/api/platform/accounts/:id/password", h.reset_platform_account_password)
    server.put("/api/platform/accounts/:id/disabled", h.set_platform_account_disabled)
    server.get("/api/platform/codebuddy-key", h.platform_code_buddy_key)
    server.put("/api/platform/codebuddy-key", h.platform_code_buddy_key)
    server.delete("/api/platform/codebuddy-key", h.platform_code_buddy_key)


__all__ = [
    "ENVIRONMENT_ERROR_EN",
    "ENVIRONMENT_ERROR_ZH",
    "SHARED_MODEL_PATTERN",
    "PlatformSettingsHandlers",
    "get_platform_settings_handlers",
    "register_routes",
    "shared_code_buddy_models",
]