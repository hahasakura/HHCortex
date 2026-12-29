from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from .. import credcrypt, locale
from ..domain.constants import BotChannelWeCom, BotTenantLocked
from ..domain.models import BotInteraction
from ..domain.notification import channel_kind, identity_scope, lease_key
from ..repo.bot_pending_drafts import (
    BOT_DRAFT_PENDING,
)
from ..repo.bot_pending_drafts import (
    BotDraftNotPendingError as _DraftNotPending,
)
from .cards import card_text
from .cards import node_question as _node_question
from .channel import ChannelWeCom, InboundAck, InboundEvent
from .clarify_card import (
    accept_clarify_action,
    chat_member,
    clarify_action,
    display_name,
)
from .delivery import actionSystemNotice
from .push_card import (
    DraftActionCancel,
    DraftActionConfirm,
    DraftActionConfirmStart,
    DraftActionRepo,
    DraftActionSOP,
    draft_action,
    draft_status_line,
    push_card_key,
)
from .util import truncate_bytes, utc_now

logger = logging.getLogger(__name__)

unsupportedMessageText = "[不支持的消息类型，请发送文字]"
channelTextLimit = 8000

noticeTenantPending = (
    "机器人正在完成企业确认：请 Bot 管理员在平台「项目 → 机器人」打开本 Bot，到第②步「企业确认」点击“确认企业”，然后重发消息。"
)
noticeUnsupported = "目前只支持文字消息，请发送文字。"
noticeTooLong = "消息超过 8000 字，请精简后重新发送。"


def interaction_from_event(bot: Any, ev: InboundEvent) -> tuple[BotInteraction, str]:
    if ev.app_id != bot.bot_id:
        return BotInteraction(), "app_mismatch"
    if ev.message_id == "" or ev.sender_id == "":
        return BotInteraction(), "missing_identity"
    if ev.chat_id == "" or ev.chat_type not in ("single", "group"):
        return BotInteraction(), "invalid_chat"
    if len(ev.chat_id.encode("utf-8")) > 191 or len(ev.sender_id.encode("utf-8")) > 191:
        return BotInteraction(), "identity_too_long"
    if ev.text.strip() == "" and ev.action == "" and (ev.channel == "" or ev.channel == ChannelWeCom):
        return BotInteraction(), "empty"
    from ..repo.bot_interactions import bot_message_id

    item = BotInteraction(
        id=bot_message_id(identity_scope(bot), ev.message_id),
        bot_id=bot.id,
        project_id=bot.project_id,
        sender_id=ev.sender_id,
        sender_name=ev.sender_name,
        request_id=ev.route.request_id,
        content=ev.text,
        quote=ev.quote,
        action=ev.action,
        delivery_id=ev.delivery_id,
        card_task_id=ev.card_task_id,
        platform_event_id=truncate_bytes(ev.event_id, 191),
        msg_type=truncate_bytes(ev.msg_type, 32),
        content_length=len(ev.text),
        reply_route=ev.route.message_id,
        reply_to=truncate_bytes(ev.parent_id, 191),
    )
    return item, ""


InteractionFromEvent = interaction_from_event


def truncate(s: str, n: int) -> str:
    """Truncate a string to at most ``n`` UTF-8 bytes."""
    return truncate_bytes(s, n)


async def accept(svc: Any, ctx: Any, connected: Any, ev: InboundEvent) -> InboundAck:
    """The common inbound sink: validate against the current configuration,
    classify and enqueue in one bounded transaction."""
    bot = await svc.store.notifications.notification_bot(connected.id)
    if (
        not bot.enabled
        or not bot.interaction_enabled
        or bot.bot_id != connected.bot_id
        or channel_kind(bot) != channel_kind(connected)
    ):
        return svc.ignore(ev, "bot_inactive")
    item, reason = interaction_from_event(bot, ev)
    if reason != "":
        return svc.ignore(ev, reason)
    if ev.route.webhook != "":
        # An authorization-bearing session webhook is stored sealed and
        # bound to this interaction; its expiry decides route_expired.
        item.reply_route = await svc.store.users.seal_bot_route(bot.id, item.id, ev.route.webhook)
        if ev.route.expires_at is not None and ev.route.expires_at.year > 1:
            expires = ev.route.expires_at
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=dt.UTC)
            item.route_expires_at_us = int(expires.timestamp() * 1_000_000)
    if channel_kind(bot) != BotChannelWeCom:
        unmentioned = ev.chat_type == "group" and not ev.mentioned and ev.action == ""
        await svc.store.bot_interactions.note_bot_connection_event(lease_key(bot), unmentioned)
        if unmentioned and not await replies_to_node_question(svc, bot, ev):
            return svc.ignore(ev, "group_not_mentioned")
        notice, gated, err = await tenant_gate(svc, bot, ev)
        if err is not None:
            raise err
        if gated:
            if notice == "":
                return svc.ignore(ev, "tenant_mismatch")
            return await enqueue_notice(svc, item, ev, notice)
        if ev.action != "":
            return await accept_card_action(svc, bot, item, ev)
        if ev.msg_type != "text":
            return await enqueue_notice(svc, item, ev, noticeUnsupported)
        if item.content_length > channelTextLimit:
            return await enqueue_notice(svc, item, ev, noticeTooLong)
        if ev.text.strip() == "":
            return svc.ignore(ev, "empty")
    if channel_kind(bot) == BotChannelWeCom and (draft_action(ev.action) or clarify_action(ev.action)):
        return await accept_card_action(svc, bot, item, ev)
    inserted = await svc.store.bot_interactions.enqueue_bot_interaction(item, ev.chat_type, ev.chat_id)
    return InboundAck(accepted=inserted, interaction_id=item.id)


Accept = accept


async def replies_to_node_question(svc: Any, bot: Any, ev: InboundEvent) -> bool:
    if ev.parent_id == "":
        return False
    delivery = await svc.store.notifications.notification_delivery_by_platform_message(bot.id, ev.parent_id)
    if delivery is None:
        post = await svc.store.assistant.bot_interaction_by_platform_message(bot.id, ev.parent_id)
        if post is None or post.action != "notification" or post.delivery_id == "":
            return False
        try:
            delivery = await svc.store.notifications.notification_delivery(post.delivery_id)
        except Exception:
            return False
    return (
        delivery.project_id == bot.project_id
        and delivery.target_type == "group"
        and delivery.target_id == ev.chat_id
        and await _node_question(svc, delivery) != ""
    )


RepliesToNodeQuestion = replies_to_node_question


async def accept_card_action(svc: Any, bot: Any, item: BotInteraction, ev: InboundEvent) -> InboundAck:
    if not push_card_key(ev.action) or ev.delivery_id == "":
        return svc.ignore(ev, "unknown_action")
    if draft_action(ev.action):
        return await accept_draft_action(svc, bot, item, ev)
    if clarify_action(ev.action):
        return await accept_clarify_action(svc, bot, item, ev)
    if ev.action == "answer" and ev.text.strip() == "":
        return InboundAck(ignored="empty_answer", toast="请先填写答案")
    delivery = None
    try:
        delivery = await svc.store.notifications.notification_delivery(ev.delivery_id)
    except Exception:
        delivery = None
    own = delivery is not None and delivery.bot_id == bot.id and delivery.project_id == bot.project_id
    if own and delivery.target_type == "group" and (ev.card_chat_id == "" or ev.card_chat_id == delivery.target_id):
        return await accept_group_card_action(svc, bot, item, ev, delivery)
    chat = ev.sender_id
    if own and delivery.target_type == "single" and delivery.target_id == ev.sender_id:
        chat = delivery.target_id
    clear_card_content(item)
    from ..repo.bot_interactions import BotSendRoutePush

    item.send_route = BotSendRoutePush
    inserted = await svc.store.bot_interactions.enqueue_bot_interaction(item, "single", chat)
    ack = InboundAck(accepted=inserted, interaction_id=item.id, toast="已收到，处理结果会以消息发给你")
    if delivery is not None:
        card = await svc.push_card_for(delivery, delivery.content, "")
        if card is not None:
            card.done(card_action_status("", ev) + "，处理结果会以消息发给你")
            ack.card = card
    return ack


AcceptCardAction = accept_card_action


async def accept_group_card_action(
    svc: Any, bot: Any, item: BotInteraction, ev: InboundEvent, delivery: Any
) -> InboundAck:
    lang = locale.for_message(delivery.content)
    user, refusal = await chat_member(svc, lang, bot, ev.sender_id)
    if refusal != "":
        return InboundAck(ignored="not_member", toast=refusal)
    clear_card_content(item)
    item.reply_route = ev.route.message_id
    if item.reply_route == "":
        from ..repo.bot_interactions import BotSendRoutePushChat

        item.send_route = BotSendRoutePushChat
    inserted = await svc.store.bot_interactions.enqueue_bot_interaction(item, "group", delivery.target_id)
    status = card_action_status(display_name(user) + " ", ev) + "，结果会发在群里"
    ack = InboundAck(accepted=inserted, interaction_id=item.id, toast=status)
    card = await svc.push_card_for(delivery, delivery.content, "")
    if card is not None:
        card.done(status)
        ack.card = card
    return ack


AcceptGroupCardAction = accept_group_card_action


def clear_card_content(item: BotInteraction) -> None:
    if item.action != "answer":
        item.content, item.content_length = "", 0
    item.quote = ""


ClearCardContent = clear_card_content


def card_action_status(who: str, ev: InboundEvent) -> str:
    if ev.action == "answer":
        return who + "已提交答案：" + card_text(ev.text, 100)
    return who + "已提交「" + push_card_action_label(ev.action) + "」"


CardActionStatus = card_action_status


def push_card_action_label(key: str) -> str:
    label = {
        "answer": "提交答案",
        "approve": "通过",
        "retry": "重试",
        "reject": "返工",
        "pass": "手动通过",
        "resume": "继续",
        "decline": "不重试",
    }.get(key, "")
    if label != "":
        return label
    return key


PushCardActionLabel = push_card_action_label


async def accept_draft_action(svc: Any, bot: Any, item: BotInteraction, ev: InboundEvent) -> InboundAck:
    from ..domain.bot_identity import pending_draft_selected, pending_draft_selected_repository
    from ..repo.bot_interactions import BotSendRoutePush
    from ..repo.bot_pending_drafts import BotDraftNotPendingError

    now = utc_now()
    draft = None
    try:
        draft = await svc.store.assistant.bot_pending_draft(ev.delivery_id, now)
    except Exception:
        draft = None
    if draft is None or draft.config_id != bot.id:
        return InboundAck(ignored="draft_unknown", toast="这张卡片已失效，请重新发起")
    if draft.sender_id != ev.sender_id:
        return InboundAck(ignored="not_requester", toast="只有发起人可以确认这份操作")
    if draft.status != BOT_DRAFT_PENDING:
        return InboundAck(
            ignored="draft_settled",
            toast=draft_status_line(draft),
            card=await svc.draft_card_by_id(draft),
        )
    if len(ev.selections) > 0:
        pick = ev.selections.get(DraftActionRepo, "")
        if pick != "" and pick != pending_draft_selected_repository(draft):
            try:
                draft = await svc.store.assistant.set_bot_pending_draft_repository(
                    draft.id, bot.id, ev.sender_id, pick, now
                )
            except Exception:
                return InboundAck(ignored="repo_refused", toast="所选仓库不可用，请重新发起")
        pick = ev.selections.get(DraftActionSOP, "")
        if pick != "" and pick != pending_draft_selected(draft):
            try:
                draft = await svc.store.assistant.set_bot_pending_draft_choice(
                    draft.id, bot.id, ev.sender_id, pick, now
                )
            except Exception:
                return InboundAck(ignored="sop_refused", toast="所选 LOOP 不可用，请重新发起")
    if ev.action == DraftActionSOP:
        try:
            picked = await svc.store.assistant.set_bot_pending_draft_choice(
                draft.id, bot.id, ev.sender_id, ev.option.strip(), now
            )
        except (BotDraftNotPendingError, _DraftNotPending):
            return InboundAck(
                ignored="sop_refused",
                toast="这个 LOOP 不可选",
                card=await svc.draft_card_by_id(draft),
            )
        return InboundAck(toast="已选择 LOOP", card=await svc.draft_card_by_id(picked))
    if ev.action == DraftActionRepo:
        try:
            picked = await svc.store.assistant.set_bot_pending_draft_repository(
                draft.id, bot.id, ev.sender_id, ev.option.strip(), now
            )
        except (BotDraftNotPendingError, _DraftNotPending):
            return InboundAck(
                ignored="repo_refused",
                toast="这个仓库不可选",
                card=await svc.draft_card_by_id(draft),
            )
        return InboundAck(toast="已选择仓库", card=await svc.draft_card_by_id(picked))
    # Answer where the request was made: its conversation, threaded under
    # the card (or the request when the card's message is unknown).
    kind, chat = "single", ev.sender_id
    route = ev.route.message_id
    try:
        origin = await svc.store.bot_interactions.bot_interaction(draft.interaction_id)
        try:
            conv = await svc.store.bot_interactions.bot_conversation(origin.conversation_id)
            if conv.bot_id == bot.id:
                kind, chat = conv.chat_type, conv.chat_id
        except Exception:
            pass
        if route == "":
            route = origin.reply_route
    except Exception:
        pass
    item.content, item.quote, item.content_length = "", "", 0
    if credcrypt.is_sealed(route):
        # A sealed session webhook belongs to the original interaction.
        route = ""
    item.reply_route = route
    if route == "" and channel_kind(bot) != BotChannelWeCom:
        item.send_route = BotSendRoutePush
        kind, chat = "single", ev.sender_id
    inserted = await svc.store.bot_interactions.enqueue_bot_interaction(item, kind, chat)
    status = {
        DraftActionConfirm: "已提交「确认执行」，正在执行，结果会回复在会话里",
        DraftActionConfirmStart: "已提交「确认并启动 LOOP」，正在执行，结果会回复在会话里",
        DraftActionCancel: "已取消，没有执行",
    }.get(ev.action, "")
    card = await svc.draft_card_by_id(draft)
    card.done(status)
    return InboundAck(accepted=inserted, interaction_id=item.id, toast="已收到", card=card)


AcceptDraftAction = accept_draft_action


async def tenant_gate(svc: Any, bot: Any, ev: InboundEvent) -> tuple[str, bool, Exception | None]:
    if bot.tenant_state == BotTenantLocked:
        if ev.tenant_key == "" or ev.tenant_key != bot.tenant_key:
            return "", True, None
        return "", False, None
    if ev.tenant_key == "":
        return "", True, None
    try:
        state = await svc.store.notifications.record_bot_tenant_candidate(
            bot.id, ev.tenant_key, ev.event_id, bot.credential_version
        )
    except Exception as err:
        return "", True, err
    if state == BotTenantLocked:
        # Locked concurrently: apply the locked rule to the current value.
        try:
            current = await svc.store.notifications.notification_bot(bot.id)
        except Exception as err:
            return "", True, err
        if current.tenant_key == ev.tenant_key:
            return "", False, None
        return "", True, None
    return noticeTenantPending, True, None


TenantGate = tenant_gate


async def enqueue_notice(svc: Any, item: BotInteraction, ev: InboundEvent, notice: str) -> InboundAck:
    item.action = actionSystemNotice
    item.content = notice
    item.quote = ""
    inserted = await svc.store.bot_interactions.enqueue_bot_interaction(item, ev.chat_type, ev.chat_id)
    return InboundAck(accepted=inserted, interaction_id=item.id)


EnqueueNotice = enqueue_notice


def ignore(ev: InboundEvent, reason: str) -> InboundAck:
    logger.info("%s inbound ignored reason=%s", channel_label(ev.channel), reason)
    return InboundAck(ignored=reason)


def channel_label(kind: str) -> str:
    if kind == "":
        return ChannelWeCom
    return kind


ChannelLabel = channel_label


__all__ = [
    "Accept",
    "AcceptCardAction",
    "AcceptDraftAction",
    "AcceptGroupCardAction",
    "CardActionStatus",
    "ChannelLabel",
    "ClearCardContent",
    "EnqueueNotice",
    "InteractionFromEvent",
    "PushCardActionLabel",
    "RepliesToNodeQuestion",
    "TenantGate",
    "accept",
    "accept_card_action",
    "accept_draft_action",
    "accept_group_card_action",
    "card_action_status",
    "channelTextLimit",
    "clear_card_content",
    "enqueue_notice",
    "ignore",
    "interaction_from_event",
    "noticeTenantPending",
    "noticeTooLong",
    "noticeUnsupported",
    "push_card_action_label",
    "replies_to_node_question",
    "tenant_gate",
    "truncate",
    "unsupportedMessageText",
]