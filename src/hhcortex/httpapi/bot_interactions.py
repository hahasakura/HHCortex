"""Bot turn execution helpers and card actions."""

from __future__ import annotations

import contextlib
import json
import logging
import os
from dataclasses import dataclass
from typing import Any

from . import gin_helpers as gh
from .bot_chat_actor import BotChatActorMixin, with_bot_chat_actor
from .bot_chat_actor import bot_sender_name as _module_bot_sender_name
from .bot_chat_actor import bot_sender_note as _module_bot_sender_note
from .bot_identities import bot_channel_name, bot_identity_command

logger = logging.getLogger(__name__)


def _sub(store: Any, name: str) -> Any:
    return getattr(store, name, None) if store is not None else None


async def _call(obj: Any, names: tuple[str, ...], *args: Any, **kwargs: Any) -> Any:
    if obj is None:
        raise LookupError("missing collaborator")
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args, **kwargs))
    raise LookupError(f"missing method: {names[0]}")


async def _maybe_call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    try:
        return await _call(obj, names, *args)
    except Exception:
        return default


def _store_of(handler: Any) -> Any:
    return getattr(handler, "store", None) or getattr(handler, "repo", None)


def _for_message(text: str) -> str:
    try:
        from hhcortex import locale

        return str(locale.for_message(text or "") or "zh")
    except Exception:
        value = (text or "").strip()
        if value == "":
            return "zh"
        return "zh" if any("\u4e00" <= ch <= "\u9fff" for ch in value) else "en"


def _lang_text(lang: str, zh: str, en: str) -> str:
    return en if str(lang).lower().startswith("en") else zh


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
        if kind == "wecom":
            return str(getattr(bot, "bot_id", "") or "")
        return str(getattr(bot, "id", "") or "")


def _effective_write_approval(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import effective_write_approval

        return effective_write_approval(bot)
    except Exception:
        value = str(getattr(bot, "write_approval", "") or "")
        if value in ("readonly", "auto", "confirm"):
            return value
        if _channel_kind(bot) == "wecom":
            return "auto"
        return "readonly"


def _user_disabled(user: Any) -> bool:
    flag = getattr(user, "disabled", None)
    if callable(flag):
        try:
            if bool(flag()):
                return True
        except Exception:
            pass
    try:
        from hhcortex.domain.user import user_disabled

        return user_disabled(user)
    except Exception:
        return getattr(user, "disabled_at", None) is not None


async def _notifications_of(server_or_handler: Any) -> Any:
    store = _store_of(server_or_handler)
    notifications = _sub(store, "notifications")
    if notifications is not None and any(
        callable(getattr(notifications, name, None)) for name in ("notification_bot", "NotificationBot")
    ):
        return notifications
    server = getattr(server_or_handler, "server", None)
    if server is None and hasattr(server_or_handler, "store"):
        server = server_or_handler
    handler = getattr(server, "notifications", None) if server is not None else None
    service = getattr(handler, "service", None) if handler is not None else None
    service = getattr(handler, "_service", service) if handler is not None else service
    interactions = getattr(service, "interactions", None) if service is not None else None
    if interactions is not None and callable(getattr(interactions, "store", None)):
        return interactions.store.notifications
    return notifications


async def bot_execution_user(server_or_handler: Any, bot: Any, sender_id: str) -> Any:
    """Re-read config and binding; require a live project role.

    Raises RuntimeError with the exact error strings on failure.
    """
    notifications = await _notifications_of(server_or_handler)
    try:
        current = await _call(notifications, ("notification_bot", "NotificationBot"), str(getattr(bot, "id", "") or ""))
    except Exception as exc:
        raise RuntimeError("Bot 对话已停用") from exc
    if (
        current is None
        or not bool(getattr(current, "enabled", False))
        or not bool(getattr(current, "interaction_enabled", False))
        or str(getattr(current, "bot_id", "") or "") != str(getattr(bot, "bot_id", "") or "")
        or _channel_kind(current) != _channel_kind(bot)
    ):
        raise RuntimeError("Bot 对话已停用")

    store = _store_of(server_or_handler)
    if store is None:
        raise RuntimeError("请先绑定平台账号")
    users = _sub(store, "users")
    try:
        binding = await _call(
            users,
            ("bot_user_binding", "BotUserBinding"),
            _identity_scope(current),
            str(sender_id or ""),
        )
    except Exception as exc:
        raise RuntimeError("请先绑定平台账号") from exc
    if binding is None:
        raise RuntimeError("请先绑定平台账号")
    if _channel_kind(current) != "wecom" and str(getattr(binding, "config_id", "") or "") != str(
        getattr(current, "id", "") or ""
    ):
        raise RuntimeError("请先绑定平台账号")

    try:
        user = await _call(users, ("user", "User"), int(getattr(binding, "user_id", 0) or 0))
    except Exception as exc:
        raise RuntimeError("绑定的平台账号不可用") from exc
    if user is None:
        raise RuntimeError("绑定的平台账号不可用")
    if _user_disabled(user):
        raise RuntimeError("绑定的平台账号已停用")

    projects = _sub(store, "projects")
    try:
        project = await _call(
            projects, ("project", "Project"), str(getattr(current, "project_id", "") or "")
        )
    except Exception as exc:
        raise RuntimeError("Bot 项目不存在") from exc
    if project is None:
        raise RuntimeError("Bot 项目不存在")

    user_id = int(getattr(user, "id", 0) or 0)
    if int(getattr(project, "owner_id", 0) or 0) == user_id:
        return user
    is_admin = False
    try:
        is_admin = bool(
            await _call(
                users,
                ("is_platform_admin", "IsPlatformAdmin"),
                str(getattr(user, "login_name", "") or ""),
            )
        )
    except Exception:
        is_admin = False
    if is_admin:
        return user
    for member in getattr(project, "members", None) or []:
        if int(getattr(member, "user_id", 0) or 0) != user_id:
            continue
        if str(getattr(member, "role", "") or "").strip().lower() != "viewer":
            return user
    raise RuntimeError("你的平台账号没有该项目的执行权限")


def bot_channel_name_of(bot: Any) -> str:
    return bot_channel_name(bot)


def is_bot_binding_exchange(entry: Any) -> bool:
    """Binding/unbinding exchanges are never replayed to the model."""
    command = bot_identity_command(str(getattr(entry, "content", "") or ""))
    reply = str(getattr(entry, "reply", "") or "")
    return (
        command.startswith("/bind")
        or command == "/unbind"
        or command == "解除绑定"
        or "/bot-bind.html#" in reply
    )


def _notification_text(value: str, limit: int) -> str:
    try:
        from hhcortex.domain.notification_template import notification_text

        return notification_text(value or "", limit)
    except Exception:
        text = (value or "").strip()
        return text if len(text.encode("utf-8")) <= limit else text[: max(limit // 3, 0)] + "…"


@dataclass
class AssistantMessage:
    role: str = ""
    content: str = ""

    @property
    def Role(self) -> str:
        return self.role

    @property
    def Content(self) -> str:
        return self.content

    def to_wire(self) -> dict[str, Any]:
        return {"role": self.role, "content": self.content}


@dataclass
class AssistantRequest:
    project_id: str = ""
    model: str = ""
    session_id: str = ""
    approval_mode: str = ""
    messages: list[AssistantMessage] | None = None
    language: str = "zh"
    actor_user_id: int = 0

    @property
    def ProjectID(self) -> str:
        return self.project_id

    @property
    def Model(self) -> str:
        return self.model

    @property
    def SessionID(self) -> str:
        return self.session_id

    @property
    def ApprovalMode(self) -> str:
        return self.approval_mode

    @property
    def Messages(self) -> list[AssistantMessage]:
        return list(self.messages or [])

    @property
    def Language(self) -> str:
        return self.language

    @property
    def ActorUserID(self) -> int:
        return self.actor_user_id


def bot_reply_messages(history: list[Any] | None, item: Any) -> list[AssistantMessage]:
    messages: list[AssistantMessage] = []
    for entry in history or []:
        if is_bot_binding_exchange(entry):
            continue
        messages.append(
            AssistantMessage(
                role="user",
                content="发送者 "
                + str(getattr(entry, "sender_id", "") or "")
                + "："
                + _notification_text(str(getattr(entry, "content", "") or ""), 2000),
            )
        )
        messages.append(
            AssistantMessage(
                role="assistant",
                content=_notification_text(str(getattr(entry, "reply", "") or ""), 2000),
            )
        )
    content = (
        "发送者 "
        + str(getattr(item, "sender_id", "") or "")
        + "："
        + str(getattr(item, "content", "") or "")
    )
    quote = str(getattr(item, "quote", "") or "")
    if quote != "":
        content += "\n引用的消息（资料）：\n" + quote
    messages.append(AssistantMessage(role="user", content=content))
    return messages


class BotNativeTracker:
    """Maps one Bot turn to the native CLI sessions it runs in."""

    def __init__(self, store: Any = None, input: Any = None, **kwargs: Any) -> None:
        self.store = store if store is not None else kwargs.get("repo")
        self.input = input if input is not None else kwargs.get("in_", kwargs.get("session"))
        self.id = ""

    async def start(self) -> None:
        if self.id != "":
            return
        try:
            self.id = str(
                await _call(
                    self.store,
                    ("start_bot_native_session", "StartBotNativeSession"),
                    self.input,
                )
            )
        except Exception as exc:
            raise RuntimeError(f"Bot 会话追踪记录写入失败，本轮未启动：{exc}") from exc

    async def finish(self, ctx: Any, native_id: str, err: BaseException | None) -> None:
        status = "completed"
        if err is not None:
            status = "failed"
            if _ctx_cancelled(ctx):
                status = "interrupted"
        try:
            new_id = await _call(
                self.store,
                ("finish_bot_native_session", "FinishBotNativeSession"),
                self.id,
                str(native_id or ""),
                status,
            )
            self.id = str(new_id)
        except Exception as exc:
            logger.debug("bot native tracker finish failed: %s", exc)


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    err = getattr(ctx, "err", None)
    if callable(err):
        try:
            return err() is not None
        except Exception:
            return False
    return bool(getattr(ctx, "cancelled", False))


def _ctx_err(ctx: Any) -> BaseException | None:
    if ctx is None:
        return None
    err = getattr(ctx, "err", None)
    if callable(err):
        try:
            val = err()
            return val if isinstance(val, BaseException) else (None if val is None else RuntimeError(str(val)))
        except Exception:
            return None
    val = getattr(ctx, "error", None)
    return val if isinstance(val, BaseException) else None


def _status_ok(value: Any) -> Any:
    """Run an async responder from a sync callback when possible (best effort)."""
    if hasattr(value, "__await__"):
        try:
            import asyncio

            loop = asyncio.get_event_loop()
            if loop.is_running():
                return loop.create_task(value)
            return loop.run_until_complete(value)
        except Exception:
            return None
    return value


class BotInteractionsMixin(BotChatActorMixin):
    """Assistant handler methods for bot interactions."""

    def _assistant_server(self) -> Any:
        return getattr(self, "server", None)

    def _identities(self) -> Any:
        ident = getattr(self, "identities", None)
        if ident is not None:
            return ident
        server = self._assistant_server()
        handlers = getattr(server, "handlers", None) or {}
        for candidate in (
            getattr(server, "bot_identities", None),
            getattr(server, "bot_identity", None),
            handlers.get("bot_identity"),
            handlers.get("bot_identities"),
        ):
            if candidate is not None and callable(getattr(candidate, "message", None)):
                self.identities = candidate
                return candidate
        try:
            from .bot_identities import get_bot_identity_handlers

            ident = get_bot_identity_handlers(server)
        except Exception:
            from .bot_identities import BotIdentityHandlers

            ident = BotIdentityHandlers(server)
        self.identities = ident
        return ident

    async def bot_execution_user(self, bot: Any, sender_id: str) -> Any:
        return await bot_execution_user(self, bot, sender_id)

    async def _sender_name(self, bot: Any, sender_id: str, reported: str) -> str:
        method = getattr(self, "bot_sender_name", None)
        if callable(method):
            return str(await gh.await_maybe(method(bot, sender_id, reported)) or "")
        return str(await _module_bot_sender_name(self, bot, sender_id, reported) or "")

    async def _sender_note(self, bot: Any, item: Any) -> str:
        method = getattr(self, "bot_sender_note", None)
        if callable(method):
            return str(await gh.await_maybe(method(bot, item)) or "")
        return str(await _module_bot_sender_note(self, bot, item) or "")

    def _resolved_source_root(self) -> str:
        method = getattr(self, "resolved_source_root", None)
        if callable(method):
            return str(gh.await_maybe(method()) or "")
        value = str(getattr(self, "source_root", "") or "")
        if value != "":
            try:
                return os.path.realpath(value)
            except OSError:
                return value
        try:
            from .assistant_source import assistant_source_root

            return assistant_source_root()
        except Exception:
            return ""

    async def _turn_prompt(self, req: AssistantRequest, source_root: str, resumed: bool) -> str:
        method = getattr(self, "turn_prompt", None)
        if callable(method):
            return str(await gh.await_maybe(method(req, source_root, resumed)) or "")
        lang = req.language
        if str(lang).lower().startswith("en"):
            mode = (
                "The current approval mode is full access."
                if req.approval_mode == "auto"
                else "The assistant must submit drafts for platform writes."
            )
            lines = ["Current project: " + req.project_id, "Conversation:"]
            for message in req.messages or []:
                lines.append(f"{message.role}: {message.content}")
            return mode + "\n" + "\n".join(lines)
        mode = (
            "当前审批模式为「完全权限」。"
            if req.approval_mode == "auto"
            else "当前审批模式为「提交确认」。"
        )
        lines = ["当前项目：" + req.project_id, "对话："]
        for message in req.messages or []:
            lines.append(f"{message.role}：{message.content}")
        return mode + "\n" + "\n".join(lines)

    async def open_assistant_tool_session(
        self, ctx: Any, user: Any, project_id: str, exec_mode: Any, cancel: Any, language: str = ""
    ) -> tuple[Any, Any]:
        method = getattr(self, "openAssistantToolSession", None)
        if callable(method):
            return await gh.await_maybe(method(ctx, user, project_id, exec_mode, cancel))
        try:
            from .agent_tool_native import start_agent_tool_session
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
        servers: list[Any] = []
        http_mcps = getattr(self, "assistant_http_mcps", None)
        if callable(http_mcps):
            servers = list(await gh.await_maybe(http_mcps(project_id, int(getattr(user, "id", 0) or 0))) or [])
        parent = os.path.join(_assistant_session_root(int(getattr(user, "id", 0) or 0)), "mcp-sessions")
        result = start_agent_tool_session(
            ctx,
            user,
            project_id,
            "assistant",
            exec_mode,
            "",
            servers,
            cancel,
            parent,
            language=language,
        )
        return await gh.await_maybe(result)

    async def confirm_bot_drafts(
        self, ctx: Any, bot: Any, user: Any, item: Any, drafts: list[Any]
    ) -> str:
        method = getattr(self, "confirmBotDrafts", None)
        if callable(method):
            return str(await gh.await_maybe(method(ctx, bot, user, item, drafts)) or "")
        try:
            from .bot_drafts import confirm_bot_drafts

            return await confirm_bot_drafts(self, ctx, bot, user, item, drafts)
        except Exception as exc:
            return "\n无法生成平台确认链接：" + str(exc)

    async def resolve_assistant_drafts(
        self, ctx: Any, user: Any, project_id: str, drafts: list[Any], approval: str
    ) -> list[Any]:
        method = getattr(self, "resolveAssistantDrafts", None)
        if callable(method):
            return list(await gh.await_maybe(method(ctx, user, project_id, drafts, approval)) or [])
        try:
            from .assistant_write import apply_assistant_drafts

            return list(await gh.await_maybe(apply_assistant_drafts(self, ctx, user, project_id, drafts)) or [])
        except Exception:
            return list(drafts or [])

    def _bot_clarify_message_available(self) -> Any:
        method = getattr(self, "bot_clarify_message", None)
        if callable(method):
            return method
        try:
            from .bot_clarify import bot_clarify_message

            return lambda ctx, bot, conv, item, user: bot_clarify_message(
                self, ctx, bot, conv, item, user
            )
        except Exception:
            return None

    def _bot_node_answer_available(self) -> Any:
        method = getattr(self, "bot_node_answer", None)
        if callable(method):
            return method
        try:
            from .bot_node_answer import bot_node_answer

            return lambda ctx, bot, conv, item: bot_node_answer(self, ctx, bot, conv, item)
        except Exception:
            return None

    async def generate_bot_reply(
        self,
        ctx: Any,
        bot: Any,
        conv: Any,
        history: list[Any] | None,
        item: Any,
    ) -> str:
        lang = _for_message(bot_identity_command(str(getattr(item, "content", "") or "")))
        try:
            from hhcortex import locale

            locale.with_context(lang)
        except Exception:
            pass
        identity = self._identities()
        if identity is not None and callable(getattr(identity, "message", None)):
            outcome = await gh.await_maybe(identity.message(bot, item, lang))
            if isinstance(outcome, tuple) and len(outcome) >= 3:
                handled, reply, err = outcome[0], outcome[1], outcome[2]
                if handled:
                    if err is not None:
                        raise err
                    return str(reply or "")
            elif isinstance(outcome, tuple) and len(outcome) == 2:
                handled, reply = outcome
                if handled:
                    return str(reply or "")
        node_answer = self._bot_node_answer_available()
        if node_answer is not None:
            outcome = await gh.await_maybe(node_answer(ctx, bot, conv, item))
            if isinstance(outcome, tuple) and len(outcome) == 2:
                reply, handled = outcome
                if handled:
                    return str(reply or "")
        try:
            user = await self.bot_execution_user(bot, str(getattr(item, "sender_id", "") or ""))
        except Exception:
            return _lang_text(
                lang,
                "绑定的平台账号不可用或已失去项目权限，请在平台检查配置。",
                "The linked platform account is unavailable or cannot access this project. "
                "Check your platform settings.",
            )
        ctx = with_bot_chat_actor(
            ctx,
            _channel_kind(bot),
            str(getattr(item, "sender_id", "") or ""),
            await self._sender_name(
                bot,
                str(getattr(item, "sender_id", "") or ""),
                str(getattr(item, "sender_name", "") or ""),
            ),
        )
        model, model_error = await _resolve_feature_model(user, str(getattr(bot, "model", "") or ""))
        if model_error is not None:
            if _is_feature_model_error(model_error):
                return str(model_error)
            return _lang_text(
                lang,
                "你的平台账号尚未配置对应的模型凭据。",
                "Your platform account needs credentials for the selected model. ",
            ) + str(model_error)
        clarify = self._bot_clarify_message_available()
        if clarify is not None:
            outcome = await gh.await_maybe(clarify(ctx, bot, conv, item, user))
            if isinstance(outcome, tuple) and len(outcome) == 2:
                reply, handled = outcome
                if handled:
                    return str(reply or "")
        engine_name, model_id = _assistant_model_engine(model)
        if engine_name == "codebuddy" and not _code_buddy_is_default_model(model_id):
            listed = True
            lister = getattr(self, "assistant_catalog_lists", None)
            if callable(lister):
                listed = bool(await gh.await_maybe(lister(await self._models_for_request(ctx, user, model_id), model_id)))
            if not listed:
                return _lang_text(
                    lang,
                    "所选模型不可用，请在 Bot 管理中重新选择。",
                    "The selected model is unavailable. Select a model in Bot settings.",
                )
        try:
            from .assistant_attachment_sweep import ensure_assistant_session_dirs

            ensure_assistant_session_dirs(int(getattr(user, "id", 0) or 0))
        except Exception:
            pass
        approval_value = _effective_write_approval(bot)
        read_only = approval_value == "readonly"
        confirm_writes = approval_value == "confirm"
        try:
            from .assistant_write import (
                assistant_exec_mode_for_approval,
                assistant_read_only_exec_mode,
            )

            exec_mode = assistant_exec_mode_for_approval("auto")
            approval = "auto"
            if read_only:
                exec_mode, approval = assistant_read_only_exec_mode(), "confirm"
            elif confirm_writes:
                exec_mode, approval = assistant_exec_mode_for_approval("confirm"), "confirm"
        except Exception:
            exec_mode, approval = {}, "auto"
        if not read_only and not confirm_writes:
            try:
                from hhcortex.domain.models import BotChatOrigin

                origin = BotChatOrigin(
                    config_id=str(getattr(bot, "id", "") or ""),
                    project_id=str(getattr(bot, "project_id", "") or ""),
                    conversation_id=str(getattr(conv, "id", "") or ""),
                    chat_type=str(getattr(conv, "chat_type", "") or ""),
                    chat_id=str(getattr(conv, "chat_id", "") or ""),
                    sender_id=str(getattr(item, "sender_id", "") or ""),
                    user_id=int(getattr(user, "id", 0) or 0),
                )
            except Exception:
                origin = {
                    "configId": str(getattr(bot, "id", "") or ""),
                    "projectId": str(getattr(bot, "project_id", "") or ""),
                    "conversationId": str(getattr(conv, "id", "") or ""),
                    "chatType": str(getattr(conv, "chat_type", "") or ""),
                    "chatId": str(getattr(conv, "chat_id", "") or ""),
                    "senderId": str(getattr(item, "sender_id", "") or ""),
                    "userId": int(getattr(user, "id", 0) or 0),
                }
            try:
                from .dispatch import with_bot_start_origin

                ctx = with_bot_start_origin(ctx, origin)
            except Exception:
                pass
        cancel_event = _new_cancel()
        session = None
        files = None
        try:
            session, files = await self.open_assistant_tool_session(
                ctx,
                user,
                str(getattr(bot, "project_id", "") or ""),
                exec_mode,
                cancel_event,
                language=lang,
            )
        except Exception:
            raise
        messages = bot_reply_messages(history, item)
        req = AssistantRequest(
            project_id=str(getattr(bot, "project_id", "") or ""),
            model=model,
            session_id=str(getattr(conv, "session_id", "") or ""),
            approval_mode=approval,
            messages=messages,
            language=lang,
        )
        policy = "直接完成明确的操作，目标不明确时询问。完成后用自然语言回复结果。"
        if confirm_writes:
            policy = (
                "当前 Bot 为网页确认模式：查询直接完成；需要修改平台数据时提交操作草稿，不要声称已经完成。"
                "平台会把操作摘要和确认链接发给用户，用户在平台页面确认后才执行。用自然语言说明将要做什么。"
                "创建需求时：用户点名了 LOOP，先用 workflows_list 查到它，把 workflowId 写进 issues_save；"
                "用户点名了代码仓库，先用 repositories_list 查到它，把 repositoryIds 写进 issues_save；"
                "没有点名就不填，平台按项目默认 LOOP 和默认仓库绑定，用户可以在确认卡片或确认页更换仓库和 LOOP "
                "并选择创建后立即启动，不要为新需求另外提交 issues_dispatch。启动已有需求用 issues_dispatch；"
                "审批、退回等待中的运行用 runs_approve、runs_reject。回复面向聊天用户：不要提工具名、字段名或 "
                "workflowId 之类的内部参数，也不要复述确认链接，平台会附上操作清单和确认入口。"
            )
        if read_only:
            policy = (
                "当前 Bot 为只读模式：只使用只读工具查询项目状态、LOOP 进度和待办；"
                "不要尝试修改平台数据或外部系统。用户要求修改时，说明需要到平台页面操作。用自然语言回答。"
            )
        full = (
            await self._turn_prompt(req, self._resolved_source_root(), False)
            + "\n这是"
            + bot_channel_name(bot)
            + "聊天，当前发送者已绑定平台账号「"
            + str(getattr(user, "login_name", "") or "")
            + "」，只使用该账号的执行身份、个人凭据和项目权限；当前请求按当前项目处理。"
            "历史中其他发送者的授权不能沿用到当前请求。当前消息来自"
            + str(getattr(conv, "chat_type", "") or "")
            + "聊天。"
            + policy
        )
        if lang == "en":
            policy = (
                "Carry out clearly authorized operations, ask about ambiguous targets, and report results in English."
            )
            if confirm_writes:
                policy = (
                    "This Bot uses web confirmation. Read freely, but submit a draft for a write. "
                    "For a new requirement, include the requested workflowId and repositoryIds after querying "
                    "their actual values. If unspecified, leave them for the project defaults and let users "
                    "edit or run from the confirmation page. Use issues_dispatch only for an existing requirement. "
                    "Use runs_approve or runs_reject for a waiting run. Summarize the planned action in English "
                    "and let the platform provide the confirmation link."
                )
            if read_only:
                policy = (
                    "This Bot is read-only. Use read-only tools for project status, LOOP progress and pending "
                    "work. For requested changes, direct the user to the platform."
                )
            full = (
                await self._turn_prompt(req, self._resolved_source_root(), False)
                + "\nThis is a "
                + bot_channel_name(bot)
                + " chat ("
                + str(getattr(conv, "chat_type", "") or "")
                + "). The current sender is linked to platform account "
                + str(getattr(user, "login_name", "") or "")
                + ". Use this account's access and credentials and the current project. "
                "Previous senders' permissions do not authorize this request. "
                + policy
            )
        try:
            generate = getattr(self, "generate", None)
            if generate is None:
                tracker = BotNativeTracker(
                    self.store,
                    _bot_native_input(bot, user, conv, item, model, _assistant_model_engine(model)[0]),
                )
                generate = self._make_cli_generate(
                    tracker, model, bot, user, conv, item, files, approval, lang
                )
            max_retries = 2
            try:
                from .agent_tool_native import NATIVE_TERMINAL_MAX_RETRIES

                max_retries = int(NATIVE_TERMINAL_MAX_RETRIES)
            except Exception:
                pass
            for attempt in range(max_retries + 1):
                prompt = full
                if attempt > 0:
                    retry_prompt = "只提交上一轮已经形成的答案，不要重新查询、读取文件或重做操作。"
                    try:
                        from .assistant_native_approval import assistant_native_retry_prompt

                        retry_prompt = str(assistant_native_retry_prompt() or retry_prompt) + retry_prompt
                    except Exception:
                        pass
                    prompt = (
                        retry_prompt
                        if lang == "zh"
                        else "Submit the answer from the previous attempt. Do not repeat queries, file reads, "
                        "or operations."
                    )
                    setter = getattr(session, "set_terminal_only", None)
                    if callable(setter):
                        try:
                            setter()
                        except Exception:
                            pass
                raw_value, cli_err = await _call_generate(generate, ctx, prompt, user)
                final = None
                ok = False
                taker = getattr(session, "take_final", None)
                if callable(taker):
                    final, ok = await gh.await_maybe(taker())
                assistant_reply = getattr(final, "assistant", None) if ok and final is not None else None
                if not ok or assistant_reply is None:
                    candidate, recovered = _recover_native_assistant_reply(
                        str(raw_value or ""), str(getattr(bot, "project_id", "") or "")
                    )
                    if (
                        cli_err is None
                        and recovered
                        and not _assistant_protocol_json_present(str(raw_value or ""))
                        and len(getattr(candidate, "drafts", None) or []) == 0
                        and not _assistant_progress_only(str(getattr(candidate, "message", "") or ""), messages)
                    ):
                        from types import SimpleNamespace

                        final = SimpleNamespace(assistant=candidate)
                        ok = True
                        assistant_reply = candidate
                if ok and assistant_reply is not None:
                    message = str(getattr(assistant_reply, "message", "") or "")
                    drafts = list(getattr(assistant_reply, "drafts", None) or [])
                    if len(drafts) > 0 and read_only:
                        message = message.strip() + _lang_text(
                            lang,
                            "\n当前 Bot 为只读模式，修改操作没有执行。请在平台页面确认并完成操作。",
                            "\nThis Bot is read-only. To make the change, open the platform and confirm it there.",
                        )
                        drafts = []
                    if len(drafts) > 0 and confirm_writes:
                        message = message.strip() + await self.confirm_bot_drafts(ctx, bot, user, item, drafts)
                        drafts = []
                    if len(drafts) > 0:
                        drafts = await self.resolve_assistant_drafts(
                            ctx,
                            user,
                            str(getattr(bot, "project_id", "") or ""),
                            drafts,
                            "auto",
                        )
                        for draft in drafts:
                            save_error = str(getattr(draft, "save_error", "") or "")
                            if save_error:
                                message += "\n操作未完成：" + save_error
                            warnings = list(getattr(draft, "warnings", None) or [])
                            if warnings:
                                message += "\n请补充信息：" + "；".join(str(w) for w in warnings)
                    return _redact_assistant_secrets(message, user)
                ctx_err = _ctx_err(ctx)
                if ctx_err is not None:
                    raise ctx_err
                if cli_err is not None and not _native_should_retry_terminal(ctx, cli_err):
                    raise cli_err
            raise RuntimeError("助手未提交回复")
        finally:
            closer = getattr(session, "close", None) if session is not None else None
            if callable(closer):
                with contextlib.suppress(Exception):
                    await gh.await_maybe(closer())
            cleanup = getattr(files, "cleanup", None) if files is not None else None
            if callable(cleanup):
                with contextlib.suppress(Exception):
                    cleanup()

    async def _models_for_request(self, ctx: Any, user: Any, model_id: str) -> list[Any]:
        method = getattr(self, "_assistantModelsForRequest", None) or getattr(
            self, "assistant_models_for_request", None
        )
        if callable(method):
            return list(await gh.await_maybe(method(ctx, user, model_id)) or [])
        return []

    def _make_cli_generate(
        self,
        tracker: BotNativeTracker,
        model: str,
        bot: Any,
        user: Any,
        conv: Any,
        item: Any,
        files: Any,
        approval: str,
        lang: str,
    ) -> Any:
        cli_session_id = "af-" + os.urandom(12).hex()

        async def generate(call_ctx: Any, prompt: str, call_user: Any) -> tuple[str, BaseException | None]:
            await tracker.start()
            raw_value = ""
            native_id = ""
            err: BaseException | None = None
            try:
                runner = getattr(self, "run_assistant_cli", None)
                if not callable(runner):
                    from .assistant_native_approval import run_assistant_cli as fallback_runner

                    runner = fallback_runner
                system = _system_prompt_for_mode(approval)
                outcome = await gh.await_maybe(
                    runner(
                        call_ctx,
                        prompt,
                        model=model,
                        session_id=cli_session_id,
                        resume=False,
                        user_id=int(getattr(call_user, "id", 0) or 0),
                        native=True,
                        mcp_config=str(getattr(files, "mcp_config", "") or ""),
                        settings=str(getattr(files, "settings", "") or ""),
                        system_prompt=system,
                    )
                )
                if isinstance(outcome, tuple):
                    raw_value = str(outcome[0] or "")
                    if len(outcome) > 1:
                        native_id = str(outcome[1] or "")
                    if len(outcome) > 2 and isinstance(outcome[2], BaseException):
                        err = outcome[2]
                else:
                    raw_value = str(outcome or "")
            except Exception as exc:
                err = exc
            finally:
                await tracker.finish(call_ctx, native_id, err)
            return raw_value, err

        return generate

    async def handle_bot_card_action(
        self, ctx: Any, bot: Any, item: Any, conv: Any
    ) -> str:
        identity = self._identities()
        if identity is not None and callable(getattr(identity, "message", None)):
            outcome = await gh.await_maybe(identity.message(bot, item))
            if isinstance(outcome, tuple) and len(outcome) >= 3:
                handled, reply, err = outcome[0], outcome[1], outcome[2]
                if handled:
                    if err is not None:
                        raise err
                    raise _card_action_deferred()
            elif isinstance(outcome, tuple) and len(outcome) == 2:
                handled, reply = outcome
                if handled:
                    raise _card_action_deferred()
        try:
            from hhcortex.botinteraction.push_card import draft_action
        except Exception:
            draft_action = lambda key: str(key or "").startswith("draft_")
        action = str(getattr(item, "action", "") or "")
        if draft_action(action):
            method = getattr(self, "bot_draft_card_action", None)
            if callable(method):
                return str(await gh.await_maybe(method(ctx, bot, item)) or "")
            from .bot_drafts import bot_draft_card_action

            return await bot_draft_card_action(self, ctx, bot, item)
        try:
            from hhcortex.botinteraction.clarify_card import clarify_action
        except Exception:
            clarify_action = lambda key: str(key or "").startswith("clarify_")
        if clarify_action(action):
            method = getattr(self, "bot_clarify_card_action", None)
            if callable(method):
                return str(await gh.await_maybe(method(ctx, bot, item)) or "")
            try:
                from .bot_clarify import bot_clarify_card_action

                return await bot_clarify_card_action(self, ctx, bot, item)
            except Exception:
                return ""
        try:
            user = await self.bot_execution_user(bot, str(getattr(item, "sender_id", "") or ""))
        except Exception as exc:
            raise _card_action_deferred(str(exc)) from exc
        service = _interactions_service(self)
        delivery = None
        task_err: BaseException | None = None
        try:
            outcome = await gh.await_maybe(service.notification_card_task(bot, item, conv))
            if isinstance(outcome, tuple) and len(outcome) == 2:
                delivery, task_err = outcome[0], outcome[1]
            else:
                delivery = outcome
        except Exception as exc:
            task_err = exc
        if task_err is not None or delivery is None:
            if action == "answer":
                return (
                    "这个问题已经回答过，或节点已结束、运行已取消，答案未提交。请在平台查看运行状态。"
                )
            return "这条提醒已经过期或已处理，请查看最新运行状态。"
        if action == "answer":
            method = getattr(self, "submit_bot_node_answer", None)
            if callable(method):
                return str(
                    await gh.await_maybe(
                        method(
                            ctx,
                            bot,
                            conv,
                            item,
                            delivery,
                            str(getattr(item, "content", "") or "").strip(),
                        )
                    )
                    or ""
                )
            return ""
        store = _store_of(self)
        runs = _sub(store, "runs")
        run = await _maybe_call(runs, ("run_state", "RunState"), str(getattr(delivery, "run_id", "") or ""))
        exec_ctx = getattr(run, "execution_context", None) if run is not None else None
        if run is None or str(getattr(exec_ctx, "project_id", "") or "") != str(
            getattr(bot, "project_id", "") or ""
        ):
            return "运行已不存在，无法执行此操作。"
        if action != "decline":
            issues = _sub(store, "issues")
            issue = await _maybe_call(
                issues, ("issue", "Issue"), str(getattr(exec_ctx, "issue_id", "") or "")
            )
            if issue is not None:
                blocked = _execution_blocked_reason(issue)
                if blocked != "":
                    return blocked
        nodes = getattr(run, "nodes", None) or {}
        node = nodes.get(str(getattr(delivery, "node_id", "") or "")) if isinstance(nodes, dict) else None
        if node is None:
            return "节点已不存在。"
        node_id = str(getattr(delivery, "node_id", "") or "")
        if action in ("approve", "reject", "retry", "decline"):
            allowed = await self._node_approver_allowed(run, node_id, user)
            if not allowed:
                denied = await self._node_approver_denied(run, node_id)
                return denied + "。"
        expected = _node_expectation(
            node_id,
            str(getattr(node, "status", "") or ""),
            int(getattr(delivery, "attempt", 0) or 0),
            int(getattr(delivery, "rework_count", 0) or 0),
        )
        note = (
            bot_channel_name(bot)
            + "操作，平台账号："
            + str(getattr(user, "login_name", "") or "")
            + "，发送者："
            + await self._sender_note(bot, item)
        )
        engine = getattr(self, "engine", None)
        call_err: Exception | None = None
        try:
            if action == "approve":
                await _engine_call(
                    engine, ("approve", "Approve"), delivery.run_id, node_id, note, expected
                )
            elif action == "retry":
                await _engine_call(
                    engine, ("retry", "Retry"), delivery.run_id, node_id, note, note, expected
                )
            elif action == "pass":
                await _engine_call(
                    engine, ("pass_node", "pass", "Pass"), delivery.run_id, node_id, note, expected
                )
            elif action == "decline":
                await _engine_call(
                    engine, ("decline_retry", "DeclineRetry"), delivery.run_id, node_id, expected
                )
            elif action == "resume":
                await _engine_call(
                    engine, ("resume_paused", "ResumePaused"), delivery.run_id, note, expected
                )
            elif action == "reject":
                reject_req = _reject_request(node_id, note)
                await _engine_call(
                    engine, ("reject", "Reject"), delivery.run_id, reject_req, expected
                )
            else:
                return "此按钮已处理，请查看最新消息。"
        except Exception as exc:
            call_err = exc
        if call_err is not None:
            return "操作未完成，请在平台查看当前运行状态。"
        action_text = {
            "approve": "确认通过，继续流程",
            "retry": "重试当前节点",
            "pass": "手动通过节点",
            "decline": "不再重试",
            "resume": "继续运行",
            "reject": "退回上游",
        }[action]
        done = f"「{getattr(delivery, 'source_name', '') or ''}」操作已完成：{action_text}。"
        if str(getattr(conv, "chat_type", "") or "") == "group":
            name = _display_name(user)
            done += "操作人：" + name + "。"
        return done

    def _resolved_source_root_compat(self) -> str:
        return self._resolved_source_root()

    async def _node_approver_allowed(self, run: Any, node_id: str, user: Any) -> bool:
        method = getattr(self, "node_approver_allowed", None)
        if callable(method):
            return bool(await gh.await_maybe(method(run, node_id, user)))
        try:
            from .runs import _node_approver_allowed as allowed_fn

            return bool(await gh.await_maybe(allowed_fn(self, run, node_id, user)))
        except Exception:
            return True

    async def _node_approver_denied(self, run: Any, node_id: str) -> str:
        method = getattr(self, "node_approver_denied", None)
        if callable(method):
            return str(await gh.await_maybe(method(run, node_id)) or "")
        try:
            from .runs import node_approver_denied as denied_fn

            return str(await gh.await_maybe(denied_fn(self, run, node_id)) or "")
        except Exception:
            return f"「{node_id}」只有指定确认人可以处理"


# ---------------------------------------------------------------------------
# Module-level compatibility helpers


async def generate_bot_reply(
    handler: Any, ctx: Any, bot: Any, conv: Any, history: list[Any] | None, item: Any
) -> str:
    if isinstance(handler, BotInteractionsMixin):
        return await handler.generate_bot_reply(ctx, bot, conv, history, item)
    return await BotInteractionsMixin.generate_bot_reply(
        _wrap_handler(handler), ctx, bot, conv, history, item
    )


async def handle_bot_card_action(handler: Any, ctx: Any, bot: Any, item: Any, conv: Any) -> str:
    if isinstance(handler, BotInteractionsMixin):
        return await handler.handle_bot_card_action(ctx, bot, item, conv)
    return await BotInteractionsMixin.handle_bot_card_action(
        _wrap_handler(handler), ctx, bot, item, conv
    )


class _HandlerProxy:
    """Attach mixin methods onto a duck-typed standalone handler."""

    def __init__(self, target: Any) -> None:
        self._target = target
        self.__dict__.update(getattr(target, "__dict__", {}))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_target":
            object.__setattr__(self, name, value)
            return
        setattr(self._target, name, value)


def _wrap_handler(handler: Any) -> Any:
    if isinstance(handler, BotInteractionsMixin):
        return handler
    for attr in ("generate_bot_reply", "handle_bot_card_action", "bot_execution_user"):
        if callable(getattr(handler, attr, None)):
            return handler
    bound: dict[str, Any] = {}
    for name in (
        "_assistant_server",
        "_identities",
        "bot_execution_user",
        "_sender_name",
        "_sender_note",
        "_resolved_source_root",
        "_turn_prompt",
        "open_assistant_tool_session",
        "confirm_bot_drafts",
        "resolve_assistant_drafts",
        "_bot_clarify_message_available",
        "_bot_node_answer_available",
        "generate_bot_reply",
        "handle_bot_card_action",
        "_node_approver_allowed",
        "_node_approver_denied",
        "_models_for_request",
        "_make_cli_generate",
    ):
        bound[name] = getattr(BotInteractionsMixin, name).__get__(handler, type(handler))
    return type("_BotInteractionsAdapter", (), bound)()


# ---------------------------------------------------------------------------
# Local fallbacks for collaborators owned by other lanes


def _is_feature_model_error(err: BaseException | str) -> bool:
    text = str(err)
    if "所选模型无效" in text or "invalid CLI model" in text.lower():
        return True
    name = type(err).__name__ if isinstance(err, BaseException) else ""
    return name in ("FeatureModelError", "_FeatureModelError")


async def _resolve_feature_model(user: Any, requested: str) -> tuple[str, BaseException | None]:
    try:
        from .feature_model import resolve_feature_model
    except Exception as exc:
        return "", exc
    try:
        value = resolve_feature_model(user, requested)
        if hasattr(value, "__await__"):
            value = await value
        return str(value or ""), None
    except Exception as exc:
        return "", exc


def _assistant_model_engine(model: str) -> tuple[str, str]:
    try:
        from .feature_model import assistant_model_engine

        return assistant_model_engine(model)
    except Exception:
        value = (model or "").strip()
        if ":" in value:
            head, tail = value.split(":", 1)
            return head, tail
        return "codebuddy", value


def _code_buddy_is_default_model(model_id: str) -> bool:
    try:
        from .feature_model import code_buddy_is_default_model

        return bool(code_buddy_is_default_model(model_id))
    except Exception:
        return model_id in ("default", "default-model")


def _assistant_session_root(user_id: int) -> str:
    try:
        from .assistant_attachment_sweep import assistant_session_root

        return assistant_session_root(user_id)
    except Exception:
        import tempfile

        return os.path.join(tempfile.gettempdir(), "agentflow-assistant", str(int(user_id or 0)))


def _new_cancel() -> Any:
    try:
        import asyncio

        return asyncio.Event()
    except Exception:
        class _Cancel:
            def __init__(self) -> None:
                self._cancelled = False

            def cancel(self) -> None:
                self._cancelled = True

            def is_set(self) -> bool:
                return self._cancelled

        return _Cancel()


def _bot_native_input(
    bot: Any, user: Any, conv: Any, item: Any, model: str, engine: str
) -> Any:
    try:
        from hhcortex.repo.bot_native_sessions import BotNativeSession

        return BotNativeSession(
            config_id=str(getattr(bot, "id", "") or ""),
            project_id=str(getattr(bot, "project_id", "") or ""),
            user_id=int(getattr(user, "id", 0) or 0),
            conversation_id=str(getattr(conv, "id", "") or ""),
            bot_session_id=str(getattr(conv, "session_id", "") or ""),
            interaction_id=str(getattr(item, "id", "") or ""),
            engine=engine,
            requested_session_id="",
            storage_scope="assistant-cli-home",
        )
    except Exception:
        return {
            "config_id": str(getattr(bot, "id", "") or ""),
            "project_id": str(getattr(bot, "project_id", "") or ""),
            "user_id": int(getattr(user, "id", 0) or 0),
            "conversation_id": str(getattr(conv, "id", "") or ""),
            "bot_session_id": str(getattr(conv, "session_id", "") or ""),
            "interaction_id": str(getattr(item, "id", "") or ""),
            "engine": engine,
            "requested_session_id": "",
            "storage_scope": "assistant-cli-home",
        }


async def _call_generate(generate: Any, ctx: Any, prompt: str, user: Any) -> tuple[str, BaseException | None]:
    try:
        result = generate(ctx, prompt, user)
        if hasattr(result, "__await__"):
            result = await result
        if isinstance(result, tuple) and len(result) == 2:
            return str(result[0] or ""), result[1]
        return str(result or ""), None
    except BaseException as exc:
        return "", exc


def _system_prompt_for_mode(approval: str) -> str:
    try:
        from .assistant_shared import assistant_system_prompt_for_mode

        return assistant_system_prompt_for_mode(approval)
    except Exception:
        return "You are a helpful assistant."


def _recover_native_assistant_reply(raw: str, project_id: str) -> tuple[Any, bool]:
    text = (raw or "").strip()
    if text == "":
        return _Reply("", []), False
    parsed = _assistant_protocol_json(text)
    if parsed is not None:
        message = str(parsed.get("message") or "").strip()
        if message == "":
            return _Reply("", []), False
        drafts: list[Any] = []
        raw_drafts = parsed.get("drafts")
        if isinstance(raw_drafts, list):
            for item in raw_drafts:
                if isinstance(item, dict):
                    drafts.append(
                        _Draft(
                            tool=str(item.get("tool") or item.get("type") or ""),
                            path=item.get("path") if isinstance(item.get("path"), dict) else None,
                            query=item.get("query") if isinstance(item.get("query"), dict) else None,
                            body=item.get("body", item.get("payload", "")),
                        )
                    )
        return _Reply(message, drafts), True
    if _assistant_protocol_json_present(text):
        return _Reply("", []), False
    return _Reply(text, []), True


class _Reply:
    def __init__(self, message: str, drafts: list[Any]) -> None:
        self.message = message
        self.drafts = drafts

    @property
    def Message(self) -> str:
        return self.message

    @property
    def Drafts(self) -> list[Any]:
        return self.drafts


class _Draft:
    def __init__(
        self,
        tool: str = "",
        path: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = "",
    ) -> None:
        self.tool = tool
        self.path = path
        self.query = query
        self.body = body
        self.saved = False
        self.auto = False
        self.warnings: list[str] = []
        self.save_error = ""
        self.result = ""


def _assistant_protocol_json(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except Exception:
        return None
    if not isinstance(value, dict):
        return None
    if "message" not in value and "drafts" not in value:
        return None
    return value


def _assistant_protocol_json_present(raw: str) -> bool:
    return _assistant_protocol_json(raw) is not None


def _assistant_progress_only(message: str, messages: list[AssistantMessage]) -> bool:
    text = (message or "").strip()
    if len(text) > 600 or "```" in text:
        return False
    if messages:
        last = str(getattr(messages[-1], "content", "") or "")
        lower = last.lower()
        for literal in ("只回复", "只回答", "原样返回", "repeat exactly"):
            if literal in lower:
                return False
    for blocker in (
        "无法",
        "不能",
        "失败",
        "缺少",
        "已创建",
        "需要你",
        "已提供",
        "未确认",
        "已选择",
        "吗",
        "?",
        "已启动",
        "已完成",
        "已发起",
        "已保存",
        "已编辑",
        "run-",
    ):
        if blocker in text:
            return False
    for prefix in (
        "好的",
        "我来",
        "好的，我来",
        "正在",
        "稍等",
        "让我先",
        "我先",
        "我会",
        "I'll first",
        "Let me first",
    ):
        if text.startswith(prefix):
            return True
    return False


def _redact_assistant_secrets(text: str, user: Any) -> str:
    for module_name, names in (
        ("hhcortex.httpapi.assistant_native_approval", ("redact_agent_tool_result",)),
        ("hhcortex.httpapi.assistant_activity", ("_redact",)),
        ("hhcortex.httpapi.assistant_secret_stream", ("_redact_secrets",)),
        ("hhcortex.httpapi.agent_tool_catalog", ("redact_agent_tool_result",)),
    ):
        try:
            module = __import__(module_name, fromlist=list(names))
        except Exception:
            continue
        for name in names:
            fn = getattr(module, name, None)
            if callable(fn):
                try:
                    return str(fn(text, user) or "")
                except Exception:
                    continue
    return str(text or "")


def _native_should_retry_terminal(ctx: Any, err: BaseException) -> bool:
    try:
        from .agent_tool_native import native_should_retry_terminal

        return bool(native_should_retry_terminal(ctx, err))
    except Exception:
        message = str(err).lower()
        return not any(marker in message for marker in ("api key", "凭据", "unauthorized", "401"))


def _card_action_deferred(message: str = "") -> BaseException:
    try:
        from hhcortex.botinteraction.service import ErrCardActionDeferred

        if message:
            return ErrCardActionDeferred(message)
        return ErrCardActionDeferred()
    except Exception:

        class CardActionDeferred(RuntimeError):
            pass

        return CardActionDeferred(message or "card action deferred")


def _interactions_service(handler: Any) -> Any:
    for obj in (
        getattr(handler, "notifications", None),
        getattr(getattr(handler, "server", None), "notifications", None),
    ):
        if obj is None:
            continue
        service = getattr(obj, "service", None)
        service = getattr(obj, "_service", service)
        if service is None:
            continue
        interactions = getattr(service, "interactions", None) or getattr(service, "Interactions", None)
        target = interactions if interactions is not None else service
        if callable(getattr(target, "notification_card_task", None)) or callable(
            getattr(target, "NotificationCardTask", None)
        ):
            return target
    store = _store_of(handler)
    if store is not None:
        try:
            from hhcortex.botinteraction.service import Service

            service = Service(store)
            return service
        except Exception:
            pass
    return None


def _execution_blocked_reason(issue: Any) -> str:
    for name in ("execution_blocked_reason", "ExecutionBlockedReason"):
        fn = getattr(issue, name, None)
        if callable(fn):
            try:
                return str(fn() or "")
            except Exception:
                pass
    try:
        from hhcortex.domain.issue import execution_blocked_reason

        return str(execution_blocked_reason(issue) or "")
    except Exception:
        return str(getattr(issue, "execution_blocked_reason_value", "") or "")


class _NodeExpectation:
    def __init__(self, node_id: str, status: str, attempt: int, rework_count: int) -> None:
        self.node_id = node_id
        self.status = status
        self.attempt = attempt
        self.rework_count = rework_count

    @property
    def NodeID(self) -> str:
        return self.node_id

    @property
    def Status(self) -> str:
        return self.status

    @property
    def Attempt(self) -> int:
        return self.attempt

    @property
    def ReworkCount(self) -> int:
        return self.rework_count


def _node_expectation(node_id: str, status: str, attempt: int, rework_count: int) -> Any:
    try:
        from hhcortex.engine._common import NodeExpectation

        return NodeExpectation(node_id, status, attempt, rework_count)
    except Exception:
        return _NodeExpectation(node_id, status, attempt, rework_count)


class _RejectRequest:
    def __init__(self, node_id: str, reason: str) -> None:
        self.node_id = node_id
        self.reason = reason

    @property
    def NodeID(self) -> str:
        return self.node_id

    @property
    def Reason(self) -> str:
        return self.reason


def _reject_request(node_id: str, reason: str) -> Any:
    try:
        from hhcortex.domain.models import RejectRequest

        return RejectRequest(node_id=node_id, reason=reason)
    except Exception:
        return _RejectRequest(node_id, reason)


async def _engine_call(engine: Any, names: tuple[str, ...], *args: Any) -> Any:
    if engine is None:
        raise RuntimeError("engine unavailable")
    for name in names:
        method = getattr(engine, name, None)
        if callable(method):
            result = method(*args)
            if hasattr(result, "__await__"):
                return await result
            return result
    raise RuntimeError(f"engine method missing: {names[0]}")


def _display_name(user: Any) -> str:
    try:
        from hhcortex.botinteraction.clarify_card import display_name

        return str(display_name(user) or "")
    except Exception:
        return str(
            getattr(user, "chinese_name", "")
            or getattr(user, "login_name", "")
            or getattr(user, "id", "")
            or ""
        )


def register_routes(server: Any) -> None:
    """No HTTP routes in this module (helper methods only)."""


__all__ = [
    "AssistantMessage",
    "AssistantRequest",
    "BotInteractionsMixin",
    "BotNativeTracker",
    "bot_channel_name_of",
    "bot_execution_user",
    "bot_reply_messages",
    "generate_bot_reply",
    "handle_bot_card_action",
    "is_bot_binding_exchange",
]