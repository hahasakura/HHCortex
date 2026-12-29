"""Bot identity binding endpoints and chat commands."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

from starlette.requests import Request

from . import auth_context as ac
from . import gin_helpers as gh
from .language import english_error_message
from .server import HandlerBase


def _sub(store: Any, name: str) -> Any:
    return getattr(store, name, None) if store is not None else None


async def _call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    return default


def _store_of(handler: Any) -> Any:
    return getattr(handler, "store", None) or getattr(handler, "repo", None)


def _channel_kind(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import channel_kind

        return channel_kind(bot)
    except Exception:
        return str(getattr(bot, "channel", "") or "wecom").strip().lower() or "wecom"


def _identity_scope(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import identity_scope

        return identity_scope(bot)
    except Exception:
        kind = _channel_kind(bot)
        if kind == "wecom_webhook":
            return ""
        if kind == "wecom":
            return "wecom:" + str(getattr(bot, "bot_id", "") or "")
        return kind + ":" + str(getattr(bot, "id", "") or "")


def bot_channel_name(bot: Any) -> str:
    """Port botChannelName (also re-exported from bot_interactions)."""
    kind = _channel_kind(bot)
    if kind == "feishu":
        return "飞书"
    if kind == "dingtalk":
        return "钉钉"
    if kind == "wecom_webhook":
        return "企业微信群机器人"
    return "企业微信"


def bot_project_member(project: Any, user: Any, admin: bool) -> bool:
    """Owner, platform administrator or any non-viewer member."""
    if project is None:
        return False
    user_id = int(getattr(user, "id", 0) or 0)
    if admin or int(getattr(project, "owner_id", 0) or 0) == user_id:
        return True
    for member in getattr(project, "members", None) or []:
        if int(getattr(member, "user_id", 0) or 0) != user_id:
            continue
        role = str(getattr(member, "role", "") or "").strip().lower()
        if role != "viewer":
            return True
    return False


def bot_binding_same_origin(request: Request) -> bool:
    origin = request.headers.get("origin", "") or ""
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc
    if "@" in host:
        host = host.rsplit("@", 1)[-1]
    request_host = request.headers.get("host", "") or ""
    return bool(host) and host == request_host


def bot_identity_command(content: str) -> str:
    text = (content or "").strip()
    if text.startswith("@"):
        if " " in text:
            text = text.split(" ", 1)[1].strip()
    return text


def _resolve_public_url(handler: Any) -> str:
    resolver = getattr(handler, "public_url", None)
    if resolver is None:
        resolver = getattr(handler, "publicURL", None)
    if resolver is None:
        server = getattr(handler, "server", None)
        notifications = getattr(server, "notifications", None) if server is not None else None
        service = getattr(notifications, "service", None)
        for candidate in (notifications, service):
            if candidate is None:
                continue
            for attr in ("public_address", "PublicAddress"):
                value = getattr(candidate, attr, None)
                if callable(value):
                    resolver = value
                    break
                if isinstance(value, str):
                    resolver = lambda v=value: v
                    break
            if resolver is not None:
                break
        if resolver is None and server is not None:
            env_url = getattr(server, "env_public_url", None)
            if env_url is not None:
                resolver = env_url if callable(env_url) else (lambda v=env_url: str(v))
    if callable(resolver):
        try:
            return str(resolver() or "")
        except Exception:
            return ""
    if isinstance(resolver, str):
        return resolver
    return ""


class BotIdentityHandlers(HandlerBase):
    """Bot identity handler group."""

    def __init__(self, server: Any, **dependencies: Any) -> None:
        super().__init__(server, **dependencies)
        self.repo = self.store
        self.public_url = dependencies.get("public_url", getattr(server, "public_url", None))

    def platform_address(self) -> str:
        return _resolve_public_url(self).strip().rstrip("/")

    async def current_user(self, request: Request) -> Any:
        _raw, bearer = ac.bearer_token(request)
        if bearer:
            raise gh.HTTPError(401, "请使用平台网页登录确认身份")
        current = await ac.request_user(request, False, self.server)
        if current is None or getattr(current, "is_guest", False) or int(getattr(current, "id", 0) or 0) <= 0:
            raise gh.HTTPError(401, "请先登录平台")
        store = _store_of(self)
        user = await _call(_sub(store, "users"), ("user", "User"), int(current.id), default=None)
        if user is None:
            raise gh.HTTPError(401, "平台账号不存在")
        return user

    async def binding_meta(self, token: str, user: Any) -> dict[str, Any]:
        store = _store_of(self)
        users = _sub(store, "users")
        try:
            config_id, channel, mask = await _call(
                users, ("bot_binding_challenge_info", "BotBindingChallengeInfo"), token
            )
        except Exception as exc:
            raise gh.HTTPError(403, str(exc)) from None
        meta: dict[str, Any] = {
            "channel": _channel_kind(_BotChannelProxy(channel)),
            "channelName": bot_channel_name(_BotChannelProxy(channel)),
            "sender": mask,
        }
        if config_id == "":
            return meta
        bot = await _call(_sub(store, "notifications"), ("notification_bot", "NotificationBot"), config_id, default=None)
        if bot is None or not getattr(bot, "enabled", False) or not getattr(bot, "interaction_enabled", False):
            raise gh.HTTPError(403, "该机器人已停用或删除，绑定链接失效")
        project = await _call(
            _sub(store, "projects"), ("project", "Project"), getattr(bot, "project_id", ""), default=None
        )
        admin = await _call(users, ("is_platform_admin", "IsPlatformAdmin"), getattr(user, "login_name", ""), default=False)
        if project is None or not bot_project_member(project, user, bool(admin)):
            raise gh.HTTPError(403, "当前平台账号没有该机器人所属项目的执行权限")
        meta["botName"] = getattr(bot, "name", "")
        meta["projectName"] = getattr(project, "name", "")
        return meta

    async def binding(self, request: Request) -> Any:
        try:
            user = await self.current_user(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        headers = {"cache-control": "no-store"}
        try:
            data = await gh.decode(request, None)
        except gh.HTTPError:
            return gh.json_response({"error": "绑定链接无效"}, 400, headers)
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or len(token) != 64:
            return gh.json_response({"error": "绑定链接无效"}, 400, headers)
        store = _store_of(self)
        users = _sub(store, "users")
        now = datetime.now(UTC)
        try:
            status = await _call(users, ("bot_binding_challenge_status", "BotBindingChallengeStatus"), token, int(user.id), now)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400, headers)
        try:
            meta = await self.binding_meta(token, user)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status, headers)
        path = request.url.path
        if path.endswith("/claim") and status != "confirmed":
            if not bot_binding_same_origin(request):
                return gh.json_response({"error": "请从平台绑定页面操作"}, 403, headers)
            try:
                code = await _call(users, ("claim_bot_binding_challenge", "ClaimBotBindingChallenge"), token, int(user.id), now)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400, headers)
            meta["status"] = "claimed"
            meta["loginName"] = getattr(user, "login_name", "")
            meta["command"] = "/bind " + str(code)
            return gh.json_response(meta, 200, headers)
        meta["status"] = status
        meta["loginName"] = getattr(user, "login_name", "")
        return gh.json_response(meta, 200, headers)

    async def list(self, request: Request) -> Any:
        try:
            user = await self.current_user(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        store = _store_of(self)
        try:
            bindings = await _call(_sub(store, "users"), ("bot_user_bindings", "BotUserBindings"), int(user.id))
        except Exception as exc:
            return gh.respond(exc)
        bindings = list(bindings or [])
        for binding in bindings:
            config_id = getattr(binding, "config_id", "") or ""
            if config_id != "":
                bot = await _call(_sub(store, "notifications"), ("notification_bot", "NotificationBot"), config_id, default=None)
                if bot is not None:
                    binding.bot_name = getattr(bot, "name", "")
            if not (getattr(binding, "channel", "") or ""):
                binding.channel = "wecom"
        return gh.json_response(bindings, 200, {"cache-control": "no-store"})

    async def remove(self, request: Request) -> Any:
        try:
            user = await self.current_user(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if not bot_binding_same_origin(request):
            return gh.json_response({"error": "请从个人配置解除绑定"}, 403)
        binding_id = str((request.path_params or {}).get("id", "") or "")
        store = _store_of(self)
        try:
            await _call(
                _sub(store, "users"),
                ("revoke_bot_user_binding", "RevokeBotUserBinding"),
                binding_id,
                int(user.id),
                datetime.now(UTC),
            )
        except Exception:
            return gh.json_response({"error": "绑定不存在"}, 404)
        return gh.empty_response(204)

    async def message(self, bot: Any, item: Any, *languages: Any) -> tuple[bool, str, Exception | None]:
        """Handle /bind, /unbind and binding guidance; returns (handled, reply, error)."""
        lang = languages[0] if languages else "zh"
        if lang == "en" or str(lang).lower().startswith("en"):
            lang = "en"
        else:
            lang = "zh"

        def _t(zh: str, en: str) -> str:
            return en if lang == "en" else zh

        store = _store_of(self)
        users = _sub(store, "users")
        text = bot_identity_command(str(getattr(item, "content", "") or ""))
        channel = bot_channel_name(bot)
        scope = _identity_scope(bot)
        sender_id = str(getattr(item, "sender_id", "") or "")

        if text in ("/unbind", "解除绑定"):
            try:
                binding = await _call(users, ("bot_user_binding", "BotUserBinding"), scope, sender_id)
            except Exception as exc:
                return True, "", exc
            if binding is None:
                return (
                    True,
                    _t("当前", "This ")
                    + channel
                    + _t(
                        "账号尚未绑定平台账号。发送“绑定账号”可进行关联。",
                        " account is not linked. Send /bind to link it.",
                    ),
                    None,
                )
            try:
                await _call(
                    users,
                    ("revoke_bot_user_binding", "RevokeBotUserBinding"),
                    getattr(binding, "id", ""),
                    int(getattr(binding, "user_id", 0) or 0),
                    datetime.now(UTC),
                )
            except Exception as exc:
                return True, "", exc
            return (
                True,
                _t("已解除当前", "Unlinked this ")
                + channel
                + _t(
                    "账号与平台账号的绑定，旧确认码已失效。需要重新关联时，请发送“绑定账号”。",
                    " account. Older verification codes are invalid. Send /bind to link again.",
                ),
                None,
            )

        if text.startswith("/bind "):
            code = text[len("/bind "):].strip()
            try:
                binding = await _call(
                    users,
                    ("confirm_bot_user_binding", "ConfirmBotUserBinding"),
                    bot,
                    sender_id,
                    code,
                    datetime.now(UTC),
                )
            except Exception as exc:
                message = str(exc)
                return True, _t(message, english_error_message(message, 400)), None
            user = await _call(users, ("user", "User"), int(getattr(binding, "user_id", 0) or 0), default=None)
            if user is None:
                return (
                    True,
                    _t(
                        "平台账号不存在，请在个人配置解除后重新绑定。",
                        "The platform account no longer exists. Unlink and try again in personal settings.",
                    ),
                    None,
                )
            return (
                True,
                _t("已绑定平台账号「", "Linked platform account \u201c")
                + str(getattr(user, "login_name", "") or "")
                + _t(
                    "」。后续操作将使用你的身份、个人凭据和项目权限。请重新发送刚才的请求。",
                    "\u201d. Future operations use your identity, credentials, and project permissions. "
                    "Send your request again.",
                ),
                None,
            )

        explicit = text == "绑定账号" or text == "/bind" or text.strip().lower() == "bind account"
        if explicit:
            binding = await _call(users, ("bot_user_binding", "BotUserBinding"), scope, sender_id, default=None)
            if binding is not None:
                user = await _call(users, ("user", "User"), int(getattr(binding, "user_id", 0) or 0), default=None)
                if user is not None:
                    return (
                        True,
                        _t("当前已绑定「", "Already linked to \u201c")
                        + str(getattr(user, "login_name", "") or "")
                        + _t(
                            "」。发送 /unbind 或在平台个人配置中解除绑定。",
                            "\u201d. Send /unbind or unlink in personal settings.",
                        ),
                        None,
                    )
        try:
            existing = await _call(users, ("bot_user_binding", "BotUserBinding"), scope, sender_id)
        except Exception as exc:
            return True, "", exc
        if existing is not None:
            return False, "", None
        address = self.platform_address()
        usable = False
        try:
            from hhcortex.domain.platform_settings import usable_public_url

            usable = bool(usable_public_url(address))
        except Exception:
            usable = address.startswith("http://") or address.startswith("https://")
        if not usable:
            return (
                True,
                _t(
                    "请先关联平台账号。平台还没有配置对外访问地址，生成不了绑定链接：请平台管理员在「平台管理 → 外部访问地址」里填写用户能打开的平台地址。",
                    "Link your platform account first. A platform administrator needs to configure a public address "
                    "in Platform settings before a link can be generated.",
                ),
                None,
            )
        try:
            token = await _call(
                users,
                ("new_bot_binding_challenge", "NewBotBindingChallenge"),
                bot,
                sender_id,
                datetime.now(UTC),
                explicit,
            )
        except Exception as exc:
            name = type(exc).__name__
            if name == "BotBindingPendingError":
                return (
                    True,
                    _t(
                        "请先打开上一条消息中的绑定链接完成确认（15 分钟内有效）。需要新链接时发送“绑定账号”。",
                        "Open the link from the previous message within 15 minutes. Send /bind to request a new link.",
                    ),
                    None,
                )
            if name == "BotBindingRateLimitedError":
                return True, _t("获取绑定链接过于频繁，请稍后再试。", "Too many requests for a binding link. Try again later."), None
            return True, "", exc
        link = address + "/bot-bind.html#request=" + quote(str(token), safe="")
        if _channel_kind(bot) != "wecom":
            return (
                True,
                _t("请先关联你的平台账号（链接 15 分钟内有效）：\n", "Link your platform account within 15 minutes:\n")
                + link
                + _t(
                    "\n登录确认后，将页面上的 /bind 确认码发回当前 Bot。其他人点击链接不会直接完成绑定。",
                    "\nSign in and send the /bind code from the page back to this Bot to confirm the link.",
                ),
                None,
            )
        return (
            True,
            _t("请先[关联你的平台账号](", "[Link your platform account](")
            + link
            + _t(
                ")（15 分钟内有效）。登录确认后，将页面上的 /bind 确认码发回当前 Bot。其他人点击链接不会直接完成绑定。",
                ") within 15 minutes. Sign in and send the /bind code from the page back to this Bot.",
            ),
            None,
        )


class _BotChannelProxy:
    def __init__(self, channel: Any) -> None:
        self.channel = str(channel or "")


def get_bot_identity_handlers(server: Any) -> BotIdentityHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("bot_identity")
    if existing is not None and isinstance(existing, BotIdentityHandlers):
        if not hasattr(server, "bot_identity"):
            server.bot_identity = existing
        return existing
    handler = BotIdentityHandlers(server)
    handlers["bot_identity"] = handler
    handlers.setdefault("bot_identities", handler)
    server.bot_identity = handler
    server.bot_identities = handler
    return handler


def register_routes(server: Any) -> None:
    handler = get_bot_identity_handlers(server)
    server.post("/api/bot-bindings/claim", handler.binding)
    server.post("/api/bot-bindings/status", handler.binding)
    server.get("/api/bot-bindings", handler.list)
    server.delete("/api/bot-bindings/:id", handler.remove)


__all__ = [
    "BotIdentityHandlers",
    "bot_binding_same_origin",
    "bot_channel_name",
    "bot_identity_command",
    "bot_project_member",
    "get_bot_identity_handlers",
    "register_routes",
]