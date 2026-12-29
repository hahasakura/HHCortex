"""User list, credential update and platform admin routes."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import feature_model as fm
from . import gin_helpers as gh
from .server import HandlerBase

ERR_INVALID_CLI_BASE_URL = "Base URL 必须为 HTTP(S) 服务地址，不能包含账号密码、查询参数或片段"

_USER_CREDENTIAL_FIELDS = frozenset(
    {
        "assistantDefaults",
        "codeBuddyApiKey",
        "codeBuddyApiKeyClear",
        "codeBuddyBaseUrl",
        "codeBuddyInternetEnvironment",
        "codeBuddyModels",
        "codexApiKey",
        "codexApiKeyClear",
        "codexBaseUrl",
        "codexModels",
        "claudeCodeApiKey",
        "claudeCodeApiKeyClear",
        "claudeCodeAuthMode",
        "claudeCodeBaseUrl",
        "claudeCodeModels",
        "agentCliCredentials",
    }
)


def valid_cli_base_url(raw: str) -> bool:
    from hhcortex.domain.user import valid_cli_base_url as impl

    return bool(impl(raw))


def _users_repo(server: Any) -> Any:
    store = getattr(server, "store", None) if server is not None else None
    if store is not None:
        users = getattr(store, "users", None)
        if users is not None:
            return users
    return store


async def _decode_credential_update(
    request: Request,
) -> tuple[Any | None, Response | None]:
    from hhcortex.repo.users import UserCredentialUpdate

    try:
        data = await gh.decode_limit(request, None, 2 << 20)
    except gh.HTTPError as exc:
        return None, gh.json_response({"error": exc.message}, exc.status)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return None, gh.json_response(
            {"error": "json: cannot unmarshal value into Go value of type repo.UserCredentialUpdate"}, 400
        )
    for key in data:
        if key not in _USER_CREDENTIAL_FIELDS:
            return None, gh.json_response({"error": f'json: unknown field "{key}"'}, 400)
    try:
        return UserCredentialUpdate.from_wire(data), None
    except Exception as exc:
        return None, gh.json_response({"error": str(exc)}, 400)


class UsersHandlers(HandlerBase):
    """User handler group."""

    async def users(self, request: Request) -> Response:
        repo = _users_repo(self.server)
        if repo is None:
            return gh.json_response([])
        from hhcortex.domain.user import public_users

        items = await gh.await_maybe(repo.users())
        return gh.json_response(public_users(list(items or [])))

    async def user(self, request: Request) -> Response:
        from hhcortex.domain import user as user_rules
        from hhcortex.repo.users import AssistantDefaultExecutorUnavailableError

        try:
            user_id = int(str((request.path_params or {}).get("id", "") or ""))
        except ValueError:
            return gh.json_response({"error": "valid user id is required"}, 400)
        if user_id <= 0:
            return gh.json_response({"error": "valid user id is required"}, 400)
        current = await ac.request_user(request, False, self.server)
        if current is None or int(getattr(current, "id", 0) or 0) != user_id:
            return gh.json_response({"error": "只能配置当前登录用户的凭据"}, 403)
        repo = _users_repo(self.server)
        body, error = await _decode_credential_update(request)
        if error is not None:
            return error
        assert body is not None
        if body.code_buddy_internet_environment is not None:
            environment, ok = user_rules.normalize_code_buddy_internet_environment(
                body.code_buddy_internet_environment
            )
            if not ok:
                return gh.json_response({"error": "请选择有效的 CodeBuddy 网络环境"}, 400)
            body.code_buddy_internet_environment = environment
        if (
            body.code_buddy_internet_environment is None
            and not body.code_buddy_api_key_clear
            and (body.code_buddy_api_key or "").strip() != ""
        ):
            stored = await gh.await_maybe(repo.user(user_id)) if repo is not None else None
            stored_base = getattr(stored, "code_buddy_base_url", "") or ""
            base_url = body.code_buddy_base_url if body.code_buddy_base_url is not None else stored_base
            if (
                (getattr(stored, "code_buddy_api_key", "") or "").strip() == ""
                and (base_url or "").strip() == ""
            ):
                return gh.json_response({"error": "请选择签发 CodeBuddy API Key 的站点"}, 400)
        base_urls: list[str | None] = [
            body.code_buddy_base_url,
            body.codex_base_url,
            body.claude_code_base_url,
        ]
        for cred in body.agent_cli_credentials.values():
            base_urls.append(cred.base_url)
        for raw in base_urls:
            if raw is not None and not valid_cli_base_url(raw):
                return gh.json_response({"error": ERR_INVALID_CLI_BASE_URL}, 400)
        defaults = body.assistant_defaults
        if defaults is not None:
            defaults.executor = (defaults.executor or "").strip()
            model = (defaults.model or "").strip()
            prefix = defaults.executor + ":"
            if prefix and model.startswith(prefix):
                model = model[len(prefix):]
            defaults.model = model.strip()
            defaults.effort = (defaults.effort or "").strip()
            defaults.approval = (defaults.approval or "").strip()
            if defaults.model != "" and (
                not fm.assistant_valid_engine_model(defaults.model)
                or defaults.model == "default"
                or (
                    defaults.executor == "codebuddy"
                    and fm.code_buddy_is_default_model(defaults.model)
                )
            ):
                return gh.json_response({"error": "请选择具体的默认模型"}, 400)
            if defaults.effort != "":
                if defaults.model == "":
                    return gh.json_response({"error": "请先选择默认模型"}, 400)
                stored = await gh.await_maybe(repo.user(user_id)) if repo is not None else None
                from .assistant_effort import validate_assistant_effort

                try:
                    validate_assistant_effort(
                        None,
                        stored,
                        defaults.executor + ":" + defaults.model,
                        defaults.effort,
                    )
                except ValueError as exc:
                    return gh.json_response({"error": str(exc)}, 400)
            if defaults.approval not in ("", "confirm", "assisted", "auto"):
                return gh.json_response({"error": "请选择有效的操作确认方式"}, 400)
        try:
            if repo is None:
                raise RuntimeError("user store is unavailable")
            saved = await gh.await_maybe(repo.update_user_credentials(user_id, body))
        except (
            AssistantDefaultExecutorUnavailableError,
            user_rules.ErrCodeBuddyEnterpriseEndpointRequired,
            user_rules.ErrInvalidAntigravityGeminiBaseURL,
            user_rules.ErrInvalidClaudeCodeAuthMode,
            user_rules.ErrInvalidClaudeCodeBearerCredential,
            user_rules.ErrClaudeCodeCredentialRequired,
        ) as exc:
            return gh.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(user_rules.public_user(saved))

    async def platform_admins(self, request: Request) -> Response:
        if not await ac.is_platform_admin(request, self.server):
            return gh.json_response({"error": "只有平台管理员可以管理该名单"}, 403)
        repo = _users_repo(self.server)
        if repo is None:
            return gh.json_response([])
        if request.method.upper() == "GET":
            items = await gh.await_maybe(repo.list_platform_admins())
            return gh.json_response(list(items or []))
        try:
            data = await gh.decode_limit(request, None)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not isinstance(data, dict):
            data = {}
        login = str(data.get("loginName") or "").strip()
        if login == "":
            return gh.json_response({"error": "loginName is required"}, 400)
        role = str(data.get("role") or "").strip().lower()
        try:
            if role in ("", "none", "revoke"):
                await gh.await_maybe(repo.revoke_platform_admin(login))
                items = await gh.await_maybe(repo.list_platform_admins())
                return gh.json_response(list(items or []))
            if role != "admin":
                return gh.json_response({"error": "role 只支持 admin 或空（撤销）"}, 400)
            await gh.await_maybe(repo.grant_platform_admin(login))
        except Exception as exc:
            return gh.respond(exc)
        items = await gh.await_maybe(repo.list_platform_admins())
        return gh.json_response(list(items or []))


def get_users_handlers(server: Any) -> UsersHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("users")
    if existing is None:
        existing = UsersHandlers(server)
        handlers["users"] = existing
    return existing


async def _method_not_allowed(request: Request) -> Response:
    _ = request
    return gh.json_response({"error": "method not allowed"}, 405)


def register_routes(server: Any) -> None:
    h = get_users_handlers(server)
    server.get("/api/users", h.users)
    server.get("/api/platform/admins", h.platform_admins)
    server.put("/api/platform/admins", h.platform_admins)

    async def credentials_entry(request: Request) -> Response:
        if request.method.upper() != "PUT":
            return gh.json_response({"error": "method not allowed"}, 405)
        return await h.user(request)

    server.any("/api/users/:id/credentials", credentials_entry)
    server.any("/api/users/:id", _method_not_allowed)


__all__ = [
    "ERR_INVALID_CLI_BASE_URL",
    "UsersHandlers",
    "get_users_handlers",
    "register_routes",
    "valid_cli_base_url",
]