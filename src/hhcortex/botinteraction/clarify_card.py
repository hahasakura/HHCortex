from __future__ import annotations

from typing import Any

from .. import locale
from ..domain.bot_clarify import bot_clarify_active, clarify_save_allowed, question_labels
from ..domain.constants import (
    BotChannelWeCom,
    BotClarifyAsking,
    BotClarifyConcluded,
    BotClarifyPaused,
)
from ..domain.models import BotClarifyPending, BotClarifySession, BotInteraction, Issue
from ..domain.notification import channel_kind, identity_scope
from ..domain.notification_template import notification_text
from ..domain.user import user_disabled
from ..repo.bot_interactions import BotSendRoutePushChat
from .cards import card_text, wait_sent
from .channel import InboundAck, InboundEvent
from .notification_delivery import notification_interaction_id
from .push_card import PushCard, PushCardAction

ActionClarifyPost = "clarify_post"
ActionChatPost = "chat_post"

ClarifyActionNext = "clarify_next"
ClarifyActionEnd = "clarify_end"
ClarifyActionSave = "clarify_save"
ClarifyActionSaveStart = "clarify_save_start"
ClarifyActionYes = "clarify_yes"
ClarifyActionNo = "clarify_no"

ClarifyPostQuestions = "questions"
ClarifyPostConclusion = "conclusion"
ClarifyPostNotice = "notice"


def clarify_action(key: str) -> bool:
    return key in (
        ClarifyActionNext,
        ClarifyActionEnd,
        ClarifyActionSave,
        ClarifyActionSaveStart,
        ClarifyActionYes,
        ClarifyActionNo,
    )


ClarifyAction = clarify_action


def clarify_action_label(lang: str, key: str) -> str:
    if key == ClarifyActionNext:
        return locale.text(lang, "提交回答，进入下一轮", "Submit answers and continue")
    if key == ClarifyActionEnd:
        return locale.text(lang, "结束澄清", "End clarification")
    if key == ClarifyActionSave:
        return locale.text(lang, "保存澄清结果", "Save clarification")
    if key == ClarifyActionSaveStart:
        return locale.text(lang, "保存并启动 LOOP", "Save and start LOOP")
    if key == ClarifyActionYes:
        return locale.text(lang, "是", "Yes")
    if key == ClarifyActionNo:
        return locale.text(lang, "不是", "No")
    return ""


ClarifyActionLabel = clarify_action_label


def clarify_post_card(lang: str, item: BotInteraction, text: str) -> PushCard | None:
    trimmed = (text or "").strip()
    head, _sep, body = trimmed.partition("\n")
    card = PushCard(clarify_id=item.delivery_id, title=head.strip(), body=body.strip())
    if item.quote == ClarifyPostQuestions:
        card.tag = locale.text(lang, "澄清问题", "Clarification questions")
        card.actions = [
            PushCardAction(
                key=ClarifyActionNext,
                text=clarify_action_label(lang, ClarifyActionNext),
                ref=item.id,
            ),
            PushCardAction(
                key=ClarifyActionEnd,
                text=clarify_action_label(lang, ClarifyActionEnd),
                danger=True,
                ref=item.id,
            ),
        ]
    elif item.quote == ClarifyPostConclusion:
        card.tag = locale.text(lang, "澄清结论", "Clarification conclusion")
        card.required = locale.text(
            lang,
            "需求负责人、发起人或项目维护者可以保存；同一份结论只保存一次",
            "The assignee, the person who started clarification, or a project maintainer may save this conclusion once.",
        )
        card.actions = [
            PushCardAction(
                key=ClarifyActionSave,
                text=clarify_action_label(lang, ClarifyActionSave),
                ref=item.id,
            ),
            PushCardAction(
                key=ClarifyActionSaveStart,
                text=clarify_action_label(lang, ClarifyActionSaveStart),
                ref=item.id,
            ),
            PushCardAction(
                key=ClarifyActionEnd,
                text=clarify_action_label(lang, ClarifyActionEnd),
                danger=True,
                ref=item.id,
            ),
        ]
    else:
        return None
    return card


def clarify_confirm_card(lang: str, session_id: str, p: BotClarifyPending) -> PushCard:
    label = question_labels([p.n])
    return PushCard(
        clarify_id=session_id,
        tag=locale.text(lang, "请确认", "Confirm"),
        title=locale.text(lang, "这是对 %s 的回答吗？", "Is this an answer to %s?") % label,
        body=locale.text(lang, "「%s」", "“%s”") % card_text(p.text, 200),
        required=locale.text(lang, "只有说这句话的人可以确认", "Only the sender can confirm."),
        actions=[
            PushCardAction(
                key=ClarifyActionYes,
                text=locale.text(lang, "是，记为 ", "Yes, record as ") + label,
                ref=p.id,
            ),
            PushCardAction(
                key=ClarifyActionNo,
                text=clarify_action_label(lang, ClarifyActionNo),
                danger=True,
                ref=p.id,
            ),
        ],
    )


async def clarify_card_for(svc: Any, item: BotInteraction) -> PushCard | None:
    if item.action == ActionClarifyPost:
        lang = ""
        try:
            sess = await svc.store.assistant.bot_clarify_session(item.delivery_id)
            lang = sess.language or ""
        except Exception:
            lang = ""
        return clarify_post_card(lang, item, item.reply)
    if item.action != "":
        return None
    sess = await svc.store.assistant.active_bot_clarify_session(item.conversation_id)
    if sess is None:
        return None
    for p in sess.pending:
        if p.id == item.id:
            return clarify_confirm_card(sess.language or "", sess.id, p)
    return None


async def chat_member(svc: Any, lang: str, bot: Any, sender: str) -> tuple[Any, str]:
    binding = await svc.store.users.bot_user_binding(identity_scope(bot), sender)
    if binding is None or (channel_kind(bot) != BotChannelWeCom and binding.config_id != bot.id):
        return None, locale.text(
            lang,
            "请先私聊机器人绑定平台账号",
            "Link your platform account in a private chat with the bot first.",
        )
    user = await svc.store.users.user(binding.user_id)
    if user is None:
        return user, locale.text(lang, "绑定的平台账号不可用", "The linked platform account is unavailable.")
    if user_disabled(user):
        return user, locale.text(lang, "绑定的平台账号已停用", "The linked platform account is disabled.")
    project = await svc.store.projects.project(bot.project_id)
    if project is None:
        return user, locale.text(lang, "机器人所属项目不存在", "The bot's project could not be found.")
    if project.owner_id == user.id or await svc.store.users.is_platform_admin(user.login_name):
        return user, ""
    for m in project.members or []:
        if m.user_id == user.id and (m.role or "").strip().lower() != "viewer":
            return user, ""
    return user, locale.text(
        lang,
        "你的平台账号没有该项目的执行权限",
        "Your platform account lacks execution permission for this project.",
    )


def display_name(u: Any) -> str:
    if u is None:
        return ""
    chinese = (u.chinese_name or "").strip()
    if chinese != "":
        return chinese
    return u.login_name or ""


DisplayName = display_name


async def accept_clarify_action(svc: Any, bot: Any, item: BotInteraction, ev: InboundEvent) -> InboundAck:
    try:
        sess = await svc.store.assistant.bot_clarify_session(ev.delivery_id)
    except Exception:
        sess = None
    if sess is None or sess.config_id != bot.id:
        return InboundAck(ignored="clarify_unknown", toast="这次澄清已失效")
    lang = sess.language or ""
    user, refusal = await chat_member(svc, lang, bot, ev.sender_id)
    if refusal != "":
        return InboundAck(ignored="not_member", toast=refusal)
    card: PushCard | None
    if ev.action in (ClarifyActionYes, ClarifyActionNo):
        pending: BotClarifyPending | None = None
        for p in sess.pending:
            if p.id == ev.option:
                pending = p
        if pending is None:
            return InboundAck(
                ignored="clarify_settled",
                toast=locale.text(lang, "这条消息已经确认过了", "This message has already been confirmed."),
            )
        if pending.sender != ev.sender_id:
            return InboundAck(
                ignored="not_speaker",
                toast=locale.text(lang, "只有说这句话的人可以确认", "Only the sender can confirm."),
            )
        card = clarify_confirm_card(lang, sess.id, pending)
    else:
        try:
            post = await svc.store.bot_interactions.bot_interaction(ev.option)
        except Exception:
            post = None
        if post is None or post.action != ActionClarifyPost or post.delivery_id != sess.id:
            return InboundAck(
                ignored="clarify_unknown",
                toast=locale.text(lang, "这张卡片已失效", "This card has expired."),
            )
        card = clarify_post_card(lang, post, post.reply)
        if card is None:
            return InboundAck(
                ignored="clarify_unknown",
                toast=locale.text(lang, "这张卡片已失效", "This card has expired."),
            )
        if not bot_clarify_active(sess.status):
            message = locale.text(lang, "这次澄清已结束", "This clarification has ended.")
            card.done(message)
            return InboundAck(ignored="clarify_closed", toast=message, card=card)
        if ev.action == ClarifyActionNext:
            if sess.status not in (BotClarifyAsking, BotClarifyPaused):
                return InboundAck(
                    ignored="clarify_state",
                    toast=locale.text(
                        lang, "当前不在收集回答的阶段", "This round is no longer collecting answers."
                    ),
                )
        elif ev.action in (ClarifyActionSave, ClarifyActionSaveStart):
            if sess.status != BotClarifyConcluded:
                return InboundAck(
                    ignored="clarify_state",
                    toast=locale.text(
                        lang,
                        "这份结论已在保存或已处理",
                        "This conclusion is being saved or has already been handled.",
                    ),
                )
            if not await clarify_saver(svc, bot, sess, user):
                return InboundAck(
                    ignored="not_saver",
                    toast=locale.text(
                        lang,
                        "只有需求负责人、发起澄清的人或项目维护者可以操作",
                        "Only the assignee, the starter, or a project maintainer can take this action.",
                    ),
                )
        elif ev.action == ClarifyActionEnd and not await clarify_saver(svc, bot, sess, user):
            return InboundAck(
                ignored="not_saver",
                toast=locale.text(
                    lang,
                    "只有需求负责人、发起澄清的人或项目维护者可以操作",
                    "Only the assignee, the starter, or a project maintainer can take this action.",
                ),
            )
    kind, chat = sess.chat_type, sess.chat_id
    item.content, item.content_length = "", 0
    item.delivery_id, item.quote = sess.id, ev.option
    item.reply_route = ev.route.message_id
    if item.reply_route == "":
        item.send_route = BotSendRoutePushChat
    inserted = await svc.store.bot_interactions.enqueue_bot_interaction(item, kind, chat)
    card.done(
        locale.text(lang, "%s 已选择「%s」", "%s selected %s.")
        % (display_name(user), clarify_action_label(lang, ev.action))
    )
    return InboundAck(
        accepted=inserted,
        interaction_id=item.id,
        toast=locale.text(lang, "已收到", "Received."),
        card=card,
    )


async def clarify_saver(svc: Any, bot: Any, sess: BotClarifySession, user: Any) -> bool:
    project = await svc.store.projects.project(bot.project_id)
    if project is None:
        return False
    issue = await svc.store.issues.issue(sess.issue_id)
    if issue is None:
        issue = Issue()
    return clarify_save_allowed(project, issue, sess, user.id)


async def send_chat_post(svc: Any, ctx: Any, bot: Any, delivery: Any, text: str) -> None:
    text = notification_text(text, 16000)
    item = BotInteraction(
        id=notification_interaction_id(bot.id, ActionChatPost, delivery),
        bot_id=bot.id,
        project_id=bot.project_id,
        sender_id=delivery.target_id,
        action=ActionChatPost,
        delivery_id=delivery.id,
        content=text,
        content_length=len(text),
        msg_type="text",
        send_route=BotSendRoutePushChat,
    )
    await svc.store.bot_interactions.enqueue_bot_interaction(item, delivery.target_type, delivery.target_id)
    await svc.store.bot_interactions.requeue_bot_card(item.id)
    _record, err = await wait_sent(svc, ctx, item.id, "消息")
    if err is not None:
        raise err


SendChatPost = send_chat_post
AcceptClarifyAction = accept_clarify_action
ClarifySaver = clarify_saver
ClarifyCardFor = clarify_card_for
ClarifyConfirmCard = clarify_confirm_card
ClarifyPostCard = clarify_post_card
ChatMember = chat_member


__all__ = [
    "ActionChatPost",
    "ActionClarifyPost",
    "ClarifyAction",
    "ClarifyActionEnd",
    "ClarifyActionLabel",
    "ClarifyActionNext",
    "ClarifyActionNo",
    "ClarifyActionSave",
    "ClarifyActionSaveStart",
    "ClarifyActionYes",
    "ClarifyPostConclusion",
    "ClarifyPostNotice",
    "ClarifyPostQuestions",
    "DisplayName",
    "SendChatPost",
    "accept_clarify_action",
    "chat_member",
    "clarify_action",
    "clarify_action_label",
    "clarify_card_for",
    "clarify_confirm_card",
    "clarify_post_card",
    "clarify_saver",
    "display_name",
    "send_chat_post",
]