from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any

from ..domain.models import BotInteraction
from ..domain.notification_template import notification_text
from .channel import (
    ChannelWeCom,
    Credential,
    Delivered,
    InboundAck,
    InboundEvent,
    NotDelivered,
    OutboundMessage,
    Rejected,
    ReplyRoute,
    SendResult,
    Unknown,
    Verification,
)
from .clarify_card import clarify_action
from .progress import StreamUnavailable
from .push_card import draft_action, draft_select_action
from .socket import Frame, Incoming, ReplyError, SendError, SendPhase, dial
from .wecom_card import DraftActionSubmit, draftOpKey, wecom_card_selections

logger = logging.getLogger(__name__)

unsupportedMessageText = "[不支持的消息类型，请发送文字]"


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class wecomChannel:
    """Wraps the existing WeCom AI Bot long-connection protocol."""

    def __init__(self, svc: Any, verify: Any = None, push: Any = None) -> None:
        self.svc = svc
        self._verify = verify
        self._push = push

    @property
    def verify_credentials(self) -> Any:
        return self._verify

    @property
    def push_message(self) -> Any:
        return self._push

    def kind(self) -> str:
        return ChannelWeCom

    Kind = kind

    async def verify(self, ctx: Any, bot: Any, cred: Credential) -> Verification:
        if self._verify is None:
            from .channel import ErrChannelNotReady

            raise ErrChannelNotReady()
        result = self._verify(ctx, bot.bot_id, cred.secret)
        await _maybe_await(result)
        return Verification()

    Verify = verify

    async def push(self, ctx: Any, bot: Any, cred: Credential, msg: OutboundMessage) -> SendResult:
        if self._push is None:
            return SendResult(outcome=NotDelivered, code="channel_not_ready", safe_detail="企业微信主动发送未配置")
        result = self._push(ctx, bot.bot_id, cred.secret, msg.chat_id, msg.text)
        result = await _maybe_await(result)
        return result if isinstance(result, SendResult) else SendResult()

    Push = push

    async def connect(self, ctx: Any, bot: Any, cred: Credential, sink: Any) -> wecomConn:
        async def on_frame(received: Any, f: Frame) -> Any:
            result = self.svc.wecom_frame(ctx, bot, f, received, sink)
            await _maybe_await(result)
            return None

        ws = await dial(ctx, self.svc.url, bot.bot_id, cred.secret, on_frame)
        return wecomConn(ws)

    Connect = connect


class wecomConn:
    """Adapts a socket to Conn and exposes progress and card capabilities."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self._closed = False

    def done(self) -> asyncio.Event:
        return self.ws.done

    Done = done

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.ws.close()

    Close = close

    @property
    def streams(self) -> dict[str, Any]:
        return self.ws.streams

    def stream_state(self, item_id: str) -> Any:
        return self.ws.stream_state(item_id)

    async def stream(self, ctx: Any, item: Any, content: str, finish: bool) -> None:
        await self.ws.stream(ctx, item, content, finish)

    async def stream_with_state(self, ctx: Any, item: Any, content: str, finish: bool, state: Any) -> None:
        await self.ws.stream_with_state(ctx, item, content, finish, state)

    def progress_turn(self, ctx: Any, item: Any) -> tuple[Any, Any]:
        return self.ws.progress_turn(ctx, item)

    progressTurn = progress_turn

    def update_action_card(self, ctx: Any, item: Any, result: str, finish: bool) -> Any:
        from .cards import update_action_card

        return update_action_card(self, ctx, item, result, finish)

    updateActionCard = update_action_card

    async def request(self, ctx: Any, cmd: str, req_id: str = "", body: Any = None) -> None:
        await self.ws.request(ctx, cmd, req_id, body)

    async def send(self, ctx: Any, chat_id: str, text: str) -> None:
        await self.ws.send(ctx, chat_id, text)

    async def reply(self, ctx: Any, msg: OutboundMessage) -> SendResult:
        try:
            if msg.action != "":
                try:
                    await self.ws.send(ctx, msg.chat_id, msg.text)
                    return classify_we_com_send(None)
                except Exception as err:
                    return classify_we_com_send(err)
            item = BotInteraction(id=msg.interaction_id, request_id=msg.route.request_id)
            try:
                await self.ws.stream(ctx, item, msg.text, True)
                streamed = classify_we_com_send(None)
            except Exception as err:
                streamed = classify_we_com_send(err)
            if streamed.outcome in (Delivered, Unknown):
                return streamed
            try:
                await self.ws.send(ctx, msg.chat_id, msg.text)
                return classify_we_com_send(None)
            except Exception as err:
                return classify_we_com_send(err)
        finally:
            self.ws.streams.pop(msg.interaction_id, None)

    Reply = reply

    async def send_card(self, ctx: Any, chat_id: str, card: dict[str, Any]) -> SendResult:
        try:
            await self.ws.request(
                ctx,
                "aibot_send_msg",
                "",
                {"chatid": chat_id, "msgtype": "template_card", "template_card": card},
            )
            return classify_we_com_send(None)
        except Exception as err:
            return classify_we_com_send(err)

    sendCard = send_card


def classify_we_com_send(err: BaseException | None) -> SendResult:
    """Maps socket errors to delivery outcomes by how far the request got."""
    if err is None:
        return SendResult(outcome=Delivered)
    if isinstance(err, ReplyError):
        return SendResult(outcome=Rejected, code=str(err.code), safe_detail=str(err))
    if isinstance(err, StreamUnavailable):
        return SendResult(outcome=NotDelivered, code="stream_unavailable", retryable=True, safe_detail=str(err))
    if isinstance(err, SendError):
        if err.phase == SendPhase.PHASE_BEFORE_WRITE:
            return SendResult(outcome=NotDelivered, code="not_written", retryable=True, safe_detail=str(err))
        if err.phase == SendPhase.PHASE_WRITE:
            return SendResult(outcome=Unknown, code="write_interrupted", safe_detail=str(err))
        return SendResult(outcome=Unknown, code="receipt_missing", safe_detail=str(err))
    return SendResult(outcome=Unknown, code="unclassified", safe_detail=str(err))


classifyWeComSend = classify_we_com_send


def wecom_event(bot: Any, f: Frame) -> tuple[InboundEvent, bool]:
    """Converts one WeCom callback frame into a channel-neutral event."""
    incoming = Incoming.from_body(f.body_object)
    if (
        incoming is None
        or incoming.bot_id != bot.bot_id
        or incoming.message_id == ""
        or incoming.user_id == ""
    ):
        return InboundEvent(), False
    event_key = incoming.event_key
    task_id = incoming.event_task_id
    if incoming.card_event_key != "":
        event_key = incoming.card_event_key
    if incoming.card_event_task_id != "":
        task_id = incoming.card_event_task_id
    chat = incoming.chat_id
    kind = incoming.chat_type
    if kind == "" and f.cmd == "aibot_event_callback":
        kind = "single"
        if incoming.chat_id != "":
            kind = "group"
    if kind == "single":
        chat = incoming.user_id
    text = incoming.text_content
    if incoming.msg_type == "voice":
        text = incoming.voice_content
    action, delivery, option = "", "", ""
    selections: dict[str, str] = {}
    if f.cmd == "aibot_event_callback":
        if incoming.event_type != "template_card_event":
            return InboundEvent(), False
        action, delivery = event_key, task_id
        if "_" in delivery:
            prefix, _sep, rest = delivery.partition("_")
            delivery = prefix
            if clarify_action(action):
                option = rest.partition("_")[0]
        if action == DraftActionSubmit:
            selections = wecom_card_selections(incoming.selected_items)
            action = selections.pop(draftOpKey, "")
            if not draft_action(action) or draft_select_action(action):
                return InboundEvent(), False
        if action == "" or action == "handled" or delivery == "" or (clarify_action(action) and option == ""):
            return InboundEvent(), False
    elif incoming.msg_type != "text" and incoming.msg_type != "voice":
        text = unsupportedMessageText
    return (
        InboundEvent(
            channel=ChannelWeCom,
            app_id=incoming.bot_id,
            message_id=incoming.message_id,
            sender_id=incoming.user_id,
            chat_id=chat,
            chat_type=kind,
            msg_type=incoming.msg_type,
            text=notification_text(text, 16000),
            quote=notification_text(incoming.quote_content, 8000),
            action=action,
            delivery_id=delivery,
            option=option,
            selections=selections,
            card_task_id=task_id,
            route=ReplyRoute(request_id=f.request_id),
        ),
        True,
    )


wecomEvent = wecom_event


def normalize_incoming(bot: Any, f: Frame) -> tuple[BotInteraction, str, str, bool]:
    """Kept for the WeCom frame tests: the interaction the common inbound path
    would persist for this frame."""
    from .inbound import interaction_from_event

    ev, ok = wecom_event(bot, f)
    if not ok:
        return BotInteraction(), "", "", False
    item, reason = interaction_from_event(bot, ev)
    if reason != "":
        return BotInteraction(), "", "", False
    return item, ev.chat_type, ev.chat_id, True


normalizeIncoming = normalize_incoming


async def receive(svc: Any, ctx: Any, bot: Any, f: Frame, ws: Any) -> None:
    async def sink(sink_ctx: Any, ev: InboundEvent) -> InboundAck:
        return await svc.accept(sink_ctx, bot, ev)

    await svc.wecom_frame(ctx, bot, f, ws, sink)


__all__ = [
    "DraftActionSubmit",
    "classifyWeComSend",
    "classify_we_com_send",
    "normalizeIncoming",
    "normalize_incoming",
    "receive",
    "unsupportedMessageText",
    "wecomChannel",
    "wecomConn",
    "wecomEvent",
    "wecom_event",
]

