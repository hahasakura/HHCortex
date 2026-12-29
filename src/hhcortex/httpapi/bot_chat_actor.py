"""IM sender attribution for Bot chat turns."""

from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass
from typing import Any

from . import gin_helpers as gh

logger = logging.getLogger(__name__)

_BOT_CHAT_ACTOR_KEY = "botChatActor"
_ACTOR_VAR: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "hhcortex_bot_chat_actor", default=None
)


@dataclass
class BotChatActor:
    """The IM identity that asked for a platform write made for a chat turn."""

    channel: str = ""
    sender_id: str = ""
    sender_name: str = ""


def _channel_kind(channel: str) -> str:
    try:
        from hhcortex.domain import models as _models
        from hhcortex.domain.notification import channel_kind

        return channel_kind(_models.NotificationBot(channel=channel))
    except Exception:
        value = str(channel or "").strip().lower()
        return value


def _set_actor(ctx: Any, actor: BotChatActor) -> Any:
    data = {"channel": actor.channel, "sender_id": actor.sender_id, "sender_name": actor.sender_name}
    if isinstance(ctx, dict):
        out = dict(ctx)
        out[_BOT_CHAT_ACTOR_KEY] = data
        return out
    if ctx is None:
        _ACTOR_VAR.set(data)
        return ctx
    try:
        ctx.bot_chat_actor = actor
        return ctx
    except Exception:
        _ACTOR_VAR.set(data)
        return ctx


def _get_actor(ctx: Any) -> BotChatActor | None:
    raw = None
    if isinstance(ctx, dict):
        raw = ctx.get(_BOT_CHAT_ACTOR_KEY)
    elif ctx is not None:
        raw = getattr(ctx, "bot_chat_actor", None)
    if raw is None:
        raw = _ACTOR_VAR.get()
    if raw is None:
        return None
    if isinstance(raw, BotChatActor):
        return raw
    if isinstance(raw, dict):
        return BotChatActor(
            channel=str(raw.get("channel") or ""),
            sender_id=str(raw.get("sender_id") or raw.get("senderID") or ""),
            sender_name=str(raw.get("sender_name") or raw.get("senderName") or ""),
        )
    channel = getattr(raw, "channel", getattr(raw, "Channel", ""))
    sender_id = getattr(raw, "sender_id", getattr(raw, "SenderID", ""))
    sender_name = getattr(raw, "sender_name", getattr(raw, "SenderName", ""))
    return BotChatActor(channel=str(channel or ""), sender_id=str(sender_id or ""), sender_name=str(sender_name or ""))


def with_bot_chat_actor(ctx: Any, channel: str, sender_id: str, sender_name: str) -> Any:
    """Carry the IM sender of the current chat turn in ctx."""
    sender_id = str(sender_id or "").strip()
    if ctx is None or sender_id == "":
        return ctx
    kind = _channel_kind(channel)
    actor = BotChatActor(channel=kind, sender_id=sender_id, sender_name=str(sender_name or "").strip())
    return _set_actor(ctx, actor)


def bot_chat_actor_from(ctx: Any) -> tuple[BotChatActor, bool]:
    """Report the IM sender behind the current call, if any."""
    if ctx is None and _ACTOR_VAR.get() is None:
        return BotChatActor(), False
    actor = _get_actor(ctx)
    if actor is None or str(actor.sender_id or "").strip() == "":
        return BotChatActor(), False
    return actor, True


class BotChatActorMixin:
    """Sender-name helpers attached to AssistantHandlers."""

    async def bot_sender_name(self, bot: Any, sender_id: str, reported: str) -> str:
        reported = str(reported or "").strip()
        repo = getattr(self, "repo", None)
        if repo is None or str(sender_id or "").strip() == "":
            return reported
        scope = _identity_scope(bot)
        if reported != "":
            try:
                fn = getattr(repo, "note_bot_sender_name", None)
                if callable(fn):
                    await gh.await_maybe(fn(scope, sender_id, reported))
            except Exception as exc:
                logger.debug("bot sender name of %s not cached: %s", getattr(bot, "id", ""), exc)
            return reported
        try:
            fn = getattr(repo, "bot_user_binding", None)
            if not callable(fn):
                return ""
            binding = await gh.await_maybe(fn(scope, sender_id))
        except Exception:
            return ""
        if binding is None:
            return ""
        return str(getattr(binding, "sender_name", "") or "").strip()

    async def bot_sender_note(self, bot: Any, item: Any) -> str:
        sender_id = str(getattr(item, "sender_id", "") or "")
        name = await self.bot_sender_name(bot, sender_id, str(getattr(item, "sender_name", "") or ""))
        if name:
            return sender_id + "（" + name + "）"
        return sender_id

    botSenderName = bot_sender_name
    botSenderNote = bot_sender_note


def _identity_scope(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import identity_scope

        return identity_scope(bot)
    except Exception:
        fn = getattr(bot, "identity_scope", None)
        if callable(fn):
            return str(fn())
        return str(getattr(bot, "bot_id", "") or "")


async def bot_sender_name(handler: Any, bot: Any, sender_id: str, reported: str) -> str:
    return await BotChatActorMixin.bot_sender_name(handler, bot, sender_id, reported)


async def bot_sender_note(handler: Any, bot: Any, item: Any) -> str:
    return await BotChatActorMixin.bot_sender_note(handler, bot, item)


def register_routes(server: Any) -> None:
    return


__all__ = [
    "BotChatActor",
    "BotChatActorMixin",
    "bot_chat_actor_from",
    "bot_sender_name",
    "bot_sender_note",
    "register_routes",
    "with_bot_chat_actor",
]