from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..domain.models import BotMentions


class ChannelNotReady(Exception):
    """Returned for a channel kind without a registered or fully configured adapter."""

    def __init__(self, message: str = "channel_not_ready") -> None:
        super().__init__(message)


ErrChannelNotReady = ChannelNotReady

ChannelWeCom = "wecom"
ChannelFeishu = "feishu"
ChannelDingTalk = "dingtalk"
# ChannelWeComWebhook only sends; it never connects.
ChannelWeComWebhook = "wecom_webhook"


@dataclass
class Credential:
    secret: str = ""


@dataclass
class Verification:
    tenant_key: str = ""
    tenant_name: str = ""


@dataclass
class ReplyRoute:
    request_id: str = ""
    message_id: str = ""
    webhook: str = ""
    expires_at: dt.datetime | None = None


@dataclass
class InboundEvent:
    channel: str = ""
    app_id: str = ""
    tenant_key: str = ""
    event_id: str = ""
    message_id: str = ""
    sender_id: str = ""
    sender_name: str = ""
    chat_id: str = ""
    chat_type: str = ""
    msg_type: str = ""
    text: str = ""
    quote: str = ""
    mentioned: bool = False
    option: str = ""
    card_chat_id: str = ""
    parent_id: str = ""
    selections: dict[str, str] = field(default_factory=dict)
    action: str = ""
    delivery_id: str = ""
    card_task_id: str = ""
    route: ReplyRoute = field(default_factory=ReplyRoute)


@dataclass
class InboundAck:
    accepted: bool = False
    interaction_id: str = ""
    ignored: str = ""
    card: Any = None
    toast: str = ""


InboundSink = Callable[[Any, InboundEvent], Awaitable[InboundAck] | InboundAck]


@dataclass
class OutboundMessage:
    interaction_id: str = ""
    action: str = ""
    chat_id: str = ""
    chat_type: str = ""
    text: str = ""
    send_key: str = ""
    route: ReplyRoute = field(default_factory=ReplyRoute)
    card: Any = None
    markdown: str = ""
    mentions: BotMentions = field(default_factory=BotMentions)


Delivered = "delivered"
NotDelivered = "not_delivered"
Rejected = "rejected"
Unknown = "unknown"


@dataclass
class SendResult:
    outcome: str = ""
    code: str = ""
    retryable: bool = False
    platform_message_id: str = ""
    safe_detail: str = ""

    def err(self) -> Exception:
        if self.safe_detail != "":
            return Exception(self.safe_detail)
        return Exception("回复发送失败：" + str(self.outcome))


def send_result(outcome: str, code: str = "", retryable: bool = False, platform_message_id: str = "", safe_detail: str = "") -> SendResult:
    return SendResult(
        outcome=outcome,
        code=code,
        retryable=retryable,
        platform_message_id=platform_message_id,
        safe_detail=safe_detail,
    )


class Channel:
    def kind(self) -> str:
        raise NotImplementedError

    async def verify(self, ctx: Any, bot: Any, cred: Credential) -> Verification:
        raise NotImplementedError

    async def connect(self, ctx: Any, bot: Any, cred: Credential, sink: InboundSink) -> Conn:
        raise NotImplementedError


class Conn:
    def done(self) -> Any:
        raise NotImplementedError

    async def reply(self, ctx: Any, msg: OutboundMessage) -> SendResult:
        raise NotImplementedError

    async def close(self) -> Exception | None:
        raise NotImplementedError


class PushSender:
    async def push(self, ctx: Any, bot: Any, cred: Credential, msg: OutboundMessage) -> SendResult:
        raise NotImplementedError