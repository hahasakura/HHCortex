"""Notification bot interaction records and manual review actions."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .bot_identities import bot_binding_same_origin
from .server import HandlerBase


def truncate_runes(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    return value[:limit]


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


def _channel_kind(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import channel_kind

        return channel_kind(bot)
    except Exception:
        return str(getattr(bot, "channel", "") or "wecom").strip().lower() or "wecom"


def _lease_key(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import lease_key

        return lease_key(bot)
    except Exception:
        kind = _channel_kind(bot)
        if kind == "wecom":
            return "wecom:" + str(getattr(bot, "bot_id", "") or "")
        return kind + ":" + str(getattr(bot, "id", "") or "")


def _as_short_circuit(value: Any) -> Response | None:
    if value is None:
        return None
    if isinstance(value, Response):
        return value
    status = getattr(value, "status_code", None)
    if status is not None and callable(getattr(value, "__call__", None)):
        return value
    return None


def _handle_bool_result(value: Any, fallback_error: str) -> tuple[bool, Response | None]:
    short = _as_short_circuit(value)
    if short is not None:
        return False, short
    if isinstance(value, tuple):
        if len(value) == 2:
            ok, payload = value
            if _as_short_circuit(payload) is not None:
                return bool(ok), _as_short_circuit(payload)
            if bool(ok):
                return True, None
            if isinstance(payload, str) and payload:
                return False, gh.json_response({"error": payload}, 403)
        if len(value) >= 1:
            ok = bool(value[0])
            if not ok:
                for extra in value[1:]:
                    if _as_short_circuit(extra) is not None:
                        return False, _as_short_circuit(extra)
            return ok, None if ok else gh.json_response({"error": fallback_error}, 403)
    ok = bool(value)
    if ok:
        return True, None
    return False, gh.json_response({"error": fallback_error}, 403)


class BotInteractionHandlers(HandlerBase):
    """Bot interaction record handler group."""

    def __init__(self, server: Any, **dependencies: Any) -> None:
        super().__init__(server, **dependencies)
        self.repo = self.store
        self.notifications = dependencies.get(
            "notifications",
            getattr(server, "notification_handlers", None)
            or (getattr(server, "handlers", {}) or {}).get("notifications"),
        )

    def _notification_handler(self) -> Any:
        if self.notifications is not None and any(
            callable(getattr(self.notifications, name, None)) for name in ("access", "managed", "find")
        ):
            return self.notifications
        handlers = getattr(self.server, "handlers", None) or {}
        candidate = handlers.get("notifications")
        if candidate is not None and any(callable(getattr(candidate, name, None)) for name in ("access", "managed", "find")):
            return candidate
        candidate = getattr(self.server, "notifications", None)
        if candidate is not None and any(callable(getattr(candidate, name, None)) for name in ("access", "managed", "find")):
            return candidate
        return None

    async def _access(self, request: Request, project_id: str, write: bool) -> tuple[bool, Response | None]:
        collaborator = self._notification_handler()
        method = getattr(collaborator, "access", None) if collaborator is not None else None
        if callable(method):
            try:
                result = await gh.await_maybe(method(request, project_id, write))
            except Exception as exc:
                if isinstance(exc, gh.HTTPError):
                    return False, gh.json_response({"error": exc.message}, exc.status)
                raise
            short = _as_short_circuit(result)
            if short is not None:
                return False, short
            if isinstance(result, bool):
                if result:
                    return True, None
                # The collaborator declined without a response; fall through to
                # the built-in access check only when no error was produced.
                return False, gh.json_response({"error": "你没有该项目的通知管理权限"}, 403)
            return _handle_bool_result(result, "你没有该项目的通知管理权限")

        store = self.store
        project = await _call(_sub(store, "projects"), ("project", "Project"), project_id, default=None)
        if project is None:
            return False, gh.json_response({"error": "项目不存在"}, 404)
        user = await ac.request_user(request, True, self.server)
        if user is None or getattr(user, "is_guest", False):
            if not ac.auth_required():
                return True, None
            return False, gh.json_response({"error": "请先登录"}, 401)
        if await ac.is_platform_admin(request, self.server):
            return True, None
        user_id = int(getattr(user, "id", 0) or 0)
        if int(getattr(project, "owner_id", 0) or 0) == user_id:
            return True, None
        for member in getattr(project, "members", None) or []:
            if int(getattr(member, "user_id", 0) or 0) != user_id:
                continue
            role = str(getattr(member, "role", "") or "").strip().lower()
            if not write or role != "viewer":
                return True, None
        return False, gh.json_response({"error": "你没有该项目的通知管理权限"}, 403)

    async def _managed(self, request: Request, bot: Any) -> tuple[bool, Response | None]:
        collaborator = self._notification_handler()
        method = getattr(collaborator, "managed", None) if collaborator is not None else None
        if callable(method):
            try:
                result = await gh.await_maybe(method(request, bot))
            except Exception as exc:
                if isinstance(exc, gh.HTTPError):
                    return False, gh.json_response({"error": exc.message}, exc.status)
                raise
            short = _as_short_circuit(result)
            if short is not None:
                return False, short
            if isinstance(result, bool):
                if result:
                    return True, None
                return False, gh.json_response({"error": "只有创建者或项目管理员可以修改机器人和发送测试通知"}, 403)
            return _handle_bool_result(result, "只有创建者或项目管理员可以修改机器人和发送测试通知")

        ok, denied = await self._access(request, getattr(bot, "project_id", ""), True)
        if not ok:
            return False, denied
        if not ac.auth_required() or await ac.is_platform_admin(request, self.server):
            return True, None
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return False, gh.json_response({"error": "只有创建者或项目管理员可以修改机器人和发送测试通知"}, 403)
        project = await _call(
            _sub(self.store, "projects"), ("project", "Project"), getattr(bot, "project_id", ""), default=None
        )
        user_id = int(getattr(user, "id", 0) or 0)
        if user_id > 0 and (
            int(getattr(bot, "owner_id", 0) or 0) == user_id
            or (project is not None and int(getattr(project, "owner_id", 0) or 0) == user_id)
        ):
            return True, None
        for member in getattr(project, "members", None) or []:
            if int(getattr(member, "user_id", 0) or 0) == user_id:
                if str(getattr(member, "role", "") or "").strip().lower() == "maintainer":
                    return True, None
        return False, gh.json_response({"error": "只有创建者或项目管理员可以修改机器人和发送测试通知"}, 403)

    async def _find(self, request: Request, write: bool) -> tuple[Any, Response | None]:
        collaborator = self._notification_handler()
        method = getattr(collaborator, "find", None) if collaborator is not None else None
        if callable(method):
            try:
                result = await gh.await_maybe(method(request, write))
            except Exception as exc:
                if isinstance(exc, gh.HTTPError):
                    return None, gh.json_response({"error": exc.message}, exc.status)
                raise
            if isinstance(result, Response):
                return None, result
            if isinstance(result, tuple) and len(result) >= 2:
                bot, second = result[0], result[1]
                short = _as_short_circuit(second)
                if short is not None:
                    return bot, short
                if isinstance(second, bool):
                    if second:
                        return bot, None
                    return bot, gh.json_response({"error": "机器人不存在"}, 404)
                if isinstance(second, str) and second:
                    return bot, gh.json_response({"error": second}, 403)
                return bot, None
            if result is None:
                return None, gh.json_response({"error": "机器人不存在"}, 404)
            return result, None

        bot_id = str((request.path_params or {}).get("id", "") or "")
        bot = await _call(
            _sub(self.store, "notifications"), ("notification_bot", "NotificationBot"), bot_id, default=None
        )
        if bot is None:
            return None, gh.json_response({"error": "机器人不存在"}, 404)
        if write:
            ok, denied = await self._managed(request, bot)
        else:
            ok, denied = await self._access(request, getattr(bot, "project_id", ""), False)
        if not ok:
            return bot, denied
        return bot, None

    async def records(self, request: Request) -> Any:
        bot, failure = await self._find(request, True)
        if failure is not None:
            return failure
        repo = _sub(self.store, "bot_interactions")
        conn: Any = None
        try:
            conn = await _call(repo, ("bot_connection_state", "BotConnectionState"), _lease_key(bot))
        except Exception:
            try:
                from hhcortex.domain.models import BotConnection

                conn = BotConnection()
            except Exception:
                conn = {}
        try:
            chats = await _call(repo, ("bot_conversations", "BotConversations"), getattr(bot, "id", ""))
            records = await _call(repo, ("bot_interaction_records", "BotInteractionRecords"), getattr(bot, "id", ""))
        except Exception as exc:
            return gh.respond(exc)
        chats = list(chats or [])
        records = list(records or [])
        if _channel_kind(bot) == "dingtalk":
            for record in records:
                record.push_resend_available = (await self.push_resend_target(bot, record)) is None
        return gh.json_response({"connection": conn, "conversations": chats, "messages": records})

    async def pending(self, request: Request) -> Any:
        project_id = gh.query(request, "projectId").strip()
        failure = await self.project_manager(request, project_id)
        if failure is not None:
            return failure
        repo = _sub(self.store, "bot_interactions")
        try:
            items = await _call(
                repo, ("bot_interactions_awaiting_review", "BotInteractionsAwaitingReview"), project_id
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(items or [])

    async def project_manager(self, request: Request, project_id: str) -> Response | None:
        ok, denied = await self._access(request, project_id, True)
        if not ok:
            return denied
        if not ac.auth_required() or await ac.is_platform_admin(request, self.server):
            return None
        user = await ac.request_user(request, True, self.server)
        project = await _call(
            _sub(self.store, "projects"), ("project", "Project"), project_id, default=None
        )
        if user is not None and project is not None:
            user_id = int(getattr(user, "id", 0) or 0)
            if int(getattr(project, "owner_id", 0) or 0) == user_id:
                return None
            for member in getattr(project, "members", None) or []:
                if (
                    int(getattr(member, "user_id", 0) or 0) == user_id
                    and str(getattr(member, "role", "") or "").strip().lower() == "maintainer"
                ):
                    return None
        return gh.json_response({"error": "只有机器人创建者或项目管理员可以处理待核对记录"}, 403)

    async def _execution_user(self, bot: Any, sender_id: str) -> Any:
        handlers = getattr(self.server, "handlers", None) or {}
        assistant = handlers.get("assistant")
        method = getattr(assistant, "bot_execution_user", None) if assistant is not None else None
        if callable(method):
            return await gh.await_maybe(method(bot, sender_id))
        from .bot_interactions import bot_execution_user as _exec_user

        return await _exec_user(self.server, bot, sender_id)

    async def push_resend_user(self, bot: Any, item: Any) -> Any:
        sender = str(getattr(item, "sender_id", "") or "")
        binding = None
        try:
            binding = await _call(
                _sub(self.store, "notifications"), ("bot_push_target", "BotPushTarget"), bot, sender
            )
        except Exception:
            binding = None
        if binding is None or getattr(binding, "target_verified_at", None) is None:
            raise RuntimeError(
                "原发送者还不是已试发成功的主动发送目标：请让其完成绑定，并在通知接收人中试发一次"
            )
        user = await self._execution_user(bot, sender)
        if int(getattr(user, "id", 0) or 0) != int(getattr(binding, "user_id", 0) or 0):
            raise RuntimeError("原发送者的绑定已变化")
        return user

    async def push_resend_target(self, bot: Any, item: Any) -> Exception | None:
        if (
            getattr(item, "status", "") != "reply_failed"
            or getattr(item, "terminal_reason", "") != "route_expired"
            or getattr(item, "body_purged_at", None) is not None
        ):
            return RuntimeError("not expired")
        try:
            await self.push_resend_user(bot, item)
        except Exception as exc:
            return exc
        return None

    async def act(self, request: Request) -> Any:
        item_id = str((request.path_params or {}).get("interactionId", "") or "")
        repo = _sub(self.store, "bot_interactions")
        item = None
        try:
            item = await _call(repo, ("bot_interaction", "BotInteraction"), item_id)
        except Exception:
            item = None
        if item is None:
            return gh.json_response({"error": "记录不存在"}, 404)
        bot = None
        try:
            bot = await _call(
                _sub(self.store, "notifications"),
                ("notification_bot", "NotificationBot"),
                getattr(item, "bot_id", ""),
            )
        except Exception:
            bot = None
        if bot is not None:
            ok, denied = await self._managed(request, bot)
            if not ok:
                return denied
        elif getattr(item, "project_id", "") != "":
            denied = await self.project_manager(request, str(item.project_id))
            if denied is not None:
                return denied
        else:
            return gh.json_response({"error": "记录不存在"}, 404)
        if not bot_binding_same_origin(request):
            return gh.json_response({"error": "请从平台页面操作"}, 403)
        try:
            data = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        req = data if isinstance(data, dict) else {}
        action_key = str(req.get("actionKey", "") or "").strip()
        if action_key == "" or len(action_key) > 64:
            return gh.json_response({"error": "缺少操作标识"}, 400)
        reason = truncate_runes(str(req.get("reason", "") or "").strip(), 60)
        actor = 0
        user = await ac.request_user(request, True, self.server)
        if user is not None:
            actor = int(getattr(user, "id", 0) or 0)
        path = request.url.path
        out = None
        err: Exception | None = None
        try:
            if path.endswith("/push-resend"):
                if bot is None or _channel_kind(bot) != "dingtalk":
                    return gh.json_response(
                        {"error": "只有钉钉的过期回复可以改用主动单聊发送", "code": "state_conflict"}, 409
                    )
                try:
                    exec_user = await self.push_resend_user(bot, item)
                except Exception as target_exc:
                    return gh.json_response(
                        {"error": str(target_exc), "code": "push_target_unverified"}, 409
                    )
                out = await _call(
                    repo,
                    ("push_resend_bot_interaction", "PushResendBotInteraction"),
                    getattr(item, "id", item_id),
                    actor,
                    int(getattr(exec_user, "id", 0) or 0),
                    action_key,
                    reason,
                )
            elif path.endswith("/resend"):
                out = await _call(
                    repo,
                    ("resend_bot_interaction", "ResendBotInteraction"),
                    getattr(item, "id", item_id),
                    actor,
                    action_key,
                    reason,
                )
            else:
                out = await _call(
                    repo,
                    ("confirm_bot_interaction", "ConfirmBotInteraction"),
                    getattr(item, "id", item_id),
                    actor,
                    action_key,
                )
        except Exception as exc:
            err = exc
        if err is not None:
            name = type(err).__name__
            if name == "BotDeleted":
                return gh.json_response(
                    {"error": "机器人已删除，无法再次发送；可确认已收到", "code": "bot_deleted"}, 409
                )
            if name == "BotRouteExpired":
                return gh.json_response(
                    {"error": "会话回复授权已过期，无法在原会话再次发送", "code": "route_expired"}, 409
                )
            if name == "BotStateConflict":
                return gh.json_response(
                    {"error": "记录状态已变化，请刷新后再试", "code": "state_conflict"}, 409
                )
            if name == "BotPushTargetUnverified":
                return gh.json_response(
                    {
                        "error": "原发送者的绑定已变化或尚未通过主动发送试发，无法改用主动单聊",
                        "code": "push_target_unverified",
                    },
                    409,
                )
            return gh.respond(err)
        return gh.json_response(out)


def get_bot_interaction_handlers(server: Any) -> BotInteractionHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("bot_interaction")
    if existing is not None and isinstance(existing, BotInteractionHandlers):
        if not hasattr(server, "bot_interaction"):
            server.bot_interaction = existing
        return existing
    handler = BotInteractionHandlers(server)
    handlers["bot_interaction"] = handler
    handlers.setdefault("bot_interactions", handler)
    server.bot_interaction = handler
    server.bot_interactions = handler
    return handler


def register_routes(server: Any) -> None:
    handler = get_bot_interaction_handlers(server)
    server.get("/api/notification-bots/:id/interactions", handler.records)
    server.get("/api/bot-interactions/pending", handler.pending)
    server.post("/api/bot-interactions/:interactionId/resend", handler.act)
    server.post("/api/bot-interactions/:interactionId/confirm", handler.act)
    server.post("/api/bot-interactions/:interactionId/push-resend", handler.act)


__all__ = [
    "BotInteractionHandlers",
    "get_bot_interaction_handlers",
    "register_routes",
    "truncate_runes",
]