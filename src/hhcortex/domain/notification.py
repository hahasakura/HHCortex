"""Notification bot channel, identity and delivery-table helpers."""

from __future__ import annotations

import hashlib

from .constants import (
    BotChannelDingTalk,
    BotChannelFeishu,
    BotChannelWeCom,
    BotChannelWeComWebhook,
    BotWriteAuto,
    BotWriteConfirm,
    BotWriteReadOnly,
)
from .models import BotChat, NotificationBot

NotificationDeliveryTableName = "notification_deliveries"


def _bool_flag(value: bool) -> str:
    return "1" if value else "0"


def channel_kind(bot: NotificationBot) -> str:
    """Normalized channel; legacy records are WeCom."""
    channel = (bot.channel or "").strip()
    if channel == BotChannelFeishu:
        return BotChannelFeishu
    if channel == BotChannelDingTalk:
        return BotChannelDingTalk
    if channel == BotChannelWeComWebhook:
        return BotChannelWeComWebhook
    return BotChannelWeCom


def is_webhook(bot: NotificationBot) -> bool:
    """Reports a send-only WeCom group webhook configuration."""
    return channel_kind(bot) == BotChannelWeComWebhook


def identity_scope(bot: NotificationBot) -> str:
    """Namespaces platform identities (bindings, message de-duplication)."""
    if channel_kind(bot) == BotChannelWeCom:
        return bot.bot_id
    return bot.id


def receive_slot(bot: NotificationBot) -> str:
    """Identifies one receiving application within a deployment."""
    digest = hashlib.sha256((bot.bot_id or "").encode("utf-8")).hexdigest()
    return channel_kind(bot) + ":" + digest


def lease_key(bot: NotificationBot) -> str:
    """The bot_connections.bot_id of the receiving connection."""
    if channel_kind(bot) == BotChannelWeCom:
        return bot.bot_id
    return receive_slot(bot)


def effective_write_approval(bot: NotificationBot) -> str:
    """Maps legacy WeCom records without the field to automatic execution."""
    if bot.write_approval in (BotWriteReadOnly, BotWriteAuto, BotWriteConfirm):
        return bot.write_approval
    if channel_kind(bot) == BotChannelWeCom:
        return BotWriteAuto
    return BotWriteReadOnly


def connection_fingerprint(bot: NotificationBot) -> str:
    """Covers only the fields that require reconnecting."""
    return "|".join(
        [
            channel_kind(bot),
            bot.bot_id or "",
            str(bot.credential_version),
            _bool_flag(bot.enabled),
            _bool_flag(bot.interaction_enabled),
        ]
    )


def wecom_webhook_target() -> BotChat:
    """Fixed receiver of a WeCom group webhook: the group the webhook was added to."""
    return BotChat(id="webhook", name="Webhook 所在群聊", type="group")


def notification_delivery_table_name() -> str:
    return NotificationDeliveryTableName


__all__ = [
    "NotificationDeliveryTableName",
    "channel_kind",
    "connection_fingerprint",
    "effective_write_approval",
    "identity_scope",
    "is_webhook",
    "lease_key",
    "notification_delivery_table_name",
    "receive_slot",
    "wecom_webhook_target",
]