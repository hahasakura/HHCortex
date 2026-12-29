from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any
from urllib.parse import urlparse

from ..domain.bot_node_question import node_answer_hint
from ..domain.constants import (
    BotCancelled,
    BotChannelWeCom,
    BotReplyFailed,
    BotReplyUnknown,
    BotTerminalNotificationExpired,
    BotTerminalTargetUnavailable,
    RunRecoveryMissingResult,
    RunRecoveryRepositoryMismatch,
)
from ..domain.notification_template import notification_text
from ..domain.run import node_run_question
from ..domain.run_eval import (
    node_run_awaiting_retry_decision,
    node_run_recovery_kind,
    node_run_recovery_summary,
)
from .channel import Rejected, SendResult
from .context import ctx_cancelled, ctx_error
from .notification_delivery import ErrWeComOriginUnavailable, notification_interaction_id
from .util import DefaultMessageError, utc_now


class CardExpired(DefaultMessageError):
    _default_message = "该节点已不再等待本次操作"


ErrCardExpired = CardExpired


class CardDeliveryUnknown(DefaultMessageError):
    _default_message = "企业微信消息送达结果待核对"


ErrCardDeliveryUnknown = CardDeliveryUnknown


def _snapshot_node(run: Any, node_id: str) -> tuple[Any, bool]:
    snapshot = run.workflow_snapshot
    if snapshot is None:
        return None, False
    for node in snapshot.nodes or []:
        if node.id == node_id:
            return node, True
    return None, False


snapshot_node = _snapshot_node


async def actions_for_delivery(store: Any, item: Any) -> list[dict[str, Any]]:
    run = await store.runs.run_state(item.run_id)
    if run is None:
        return []
    node = run.nodes.get(item.node_id)
    if (
        node is None
        or node.attempt != item.attempt
        or node.rework_count != item.rework_count
        or (item.event_type == "waiting" and node.status != "waiting_approval")
        or (item.event_type == "failed" and node.status != "failed")
    ):
        return []
    actions: list[dict[str, Any]] = []

    def button(text: str, key: str) -> None:
        style = 1
        if key in ("pass", "decline", "reject") or (key == "retry" and node.status == "waiting_approval"):
            style = 4
        actions.append({"text": text, "key": key, "style": style})

    if node.status == "waiting_approval":
        if run.cancel_requested or run.status not in ("waiting", "running"):
            return []
        if run.pause_requested or "用户暂停" in (node.activity or ""):
            button("继续", "resume")
        elif node_run_recovery_kind(node) == RunRecoveryRepositoryMismatch:
            button("修复工作区后重试", "retry")
        elif node_run_recovery_kind(node) == RunRecoveryMissingResult:
            button("重试节点", "retry")
        elif node_run_question(node) != "":
            button("提交答案", "answer")
        elif node_run_awaiting_retry_decision(node):
            button("重试", "retry")
            button("不重试", "decline")
        else:
            button("通过", "approve")
            if run.status != "running":
                button("重试", "retry")
            snapshot_node_def, ok = _snapshot_node(run, item.node_id)
            if ok and snapshot_node_def.reject_to:
                button("退回", "reject")
    elif node.status == "failed":
        if node_run_recovery_kind(node) == RunRecoveryRepositoryMismatch:
            button("修复工作区后重试", "retry")
        else:
            button("重试", "retry")
    else:
        return []
    return actions


ActionsForDelivery = actions_for_delivery


def handled_card(task_id: str, text: str) -> dict[str, Any]:
    return {
        "card_type": "button_interaction",
        "task_id": task_id,
        "main_title": {"title": text},
        "button_list": [{"text": "已收到", "key": "handled", "style": 3}],
    }


async def node_question(svc: Any, item: Any) -> str:
    """The question of a waiting-node delivery whose node still asks it at the
    notified attempt, or ``""``."""
    if item.event_type != "waiting" or item.node_id == "":
        return ""
    run = await svc.store.runs.run_state(item.run_id)
    if run is None:
        return ""
    nr = run.nodes.get(item.node_id)
    if nr is None or nr.attempt != item.attempt or nr.rework_count != item.rework_count:
        return ""
    return node_run_question(nr)


WeComNodeQuestionRefPrefix = "问题引用："


def with_node_question(content: str, question: str, delivery: Any) -> str:
    """Prepare the WeCom text including the delivery reference."""
    if question not in content:
        content = content.rstrip("\n") + "\n问题：" + notification_text(question, 1200)
    if "回答方式：" not in content:
        content += "\n" + node_answer_hint(BotChannelWeCom, delivery.target_type)
    return WeComNodeQuestionRefPrefix + delivery.id + "\n" + content


WithNodeQuestion = with_node_question


async def queue_notification_card(
    svc: Any, ctx: Any, bot: Any, item: Any, content: str, details_url: str = ""
) -> None:
    from ..domain.models import BotInteraction

    actions = await actions_for_delivery(svc.store, item)
    if len(actions) == 0:
        raise CardExpired()
    run = await svc.store.runs.run_state(item.run_id)
    if run is None:
        raise CardExpired()
    card = notification_card(run, item, actions, content)
    detail = notification_card_details(run, item, content, details_url)
    if detail != "":
        detail_item = BotInteraction(
            id=notification_interaction_id(bot.id, "notification_details", item),
            bot_id=bot.id,
            action="notification_details",
            delivery_id=item.id,
            content=detail,
        )
        await svc.store.bot_interactions.enqueue_bot_interaction(detail_item, item.target_type, item.target_id)
    if details_url != "":
        card["jump_list"] = [{"type": 1, "title": "查看详情", "url": details_url}]
    data = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
    interaction_id = notification_interaction_id(bot.id, "notification", item)
    card_item = BotInteraction(
        id=interaction_id,
        bot_id=bot.id,
        action="notification",
        delivery_id=item.id,
        content=content,
        quote=data,
    )
    await svc.store.bot_interactions.enqueue_bot_interaction(card_item, item.target_type, item.target_id)
    await svc.store.bot_interactions.requeue_bot_card(interaction_id)
    record, err = await wait_sent(svc, ctx, interaction_id, "卡片")
    if err is None and record.last_error != "":
        raise CardExpired()
    if err is not None:
        raise err


QueueNotificationCard = queue_notification_card


async def wait_sent(svc: Any, ctx: Any, item_id: str, what: str) -> tuple[Any, Exception | None]:
    """Wait for the send result of a queued platform message."""
    while True:
        try:
            record = await svc.store.bot_interactions.bot_interaction(item_id)
        except Exception as err:
            return None, err
        if record.status == BotReplyFailed:
            if record.terminal_reason == BotTerminalTargetUnavailable:
                return record, ErrWeComOriginUnavailable()
            if record.terminal_reason == BotTerminalNotificationExpired:
                return record, CardExpired()
            return record, Exception("企业微信" + what + "发送失败，请检查会话和 Bot 授权")
        if record.status == BotReplyUnknown:
            return record, CardDeliveryUnknown()
        if record.status == BotCancelled:
            return record, Exception("机器人已停用或删除，" + what + "未发送")
        if record.status == "replied":
            return record, None
        if ctx_cancelled(ctx):
            err = ctx_error(ctx)
            return record, err if isinstance(err, Exception) else Exception(str(err))
        await asyncio.sleep(0.3)


WaitSent = wait_sent


async def notification_card_task(svc: Any, bot: Any, item: Any, conv: Any) -> tuple[Any, Exception | None]:
    try:
        delivery = await svc.store.notifications.notification_delivery(item.delivery_id)
    except Exception:
        return None, CardExpired()
    if delivery.bot_id != bot.id or delivery.project_id != bot.project_id:
        return delivery, CardExpired()
    if item.card_task_id != "" and not await svc.notification_card_task_matches(bot.id, delivery, item.card_task_id):
        return delivery, CardExpired()
    created = delivery.created_at
    expired = created is None or (utc_now() - created) > dt.timedelta(hours=24)
    if delivery.target_id != conv.chat_id or delivery.target_type != conv.chat_type or expired:
        return delivery, CardExpired()
    if delivery.status not in ("sent", "sending", "pending"):
        return delivery, CardExpired()
    allowed = await actions_for_delivery(svc.store, delivery)
    for action in allowed:
        if action["key"] == item.action:
            return delivery, None
    return delivery, CardExpired()


NotificationCardTask = notification_card_task


def action_label(action: str) -> str:
    return {"approve": "通过并继续", "retry": "重试节点", "pass": "手动通过"}.get(action.strip(), "")


ActionLabel = action_label


def notification_card(run: Any, item: Any, actions: list[dict[str, Any]], content: str) -> dict[str, Any]:
    reason, required = card_reason(run, item, content)
    body = "原因：" + card_text(reason, 76)
    if required != "":
        body += "\n待处理：" + card_text(required, 27)
    issue = notification_card_issue(content)
    title = issue
    workflow_name = run.workflow_snapshot.name if run.workflow_snapshot is not None else ""
    if title == "未关联需求":
        title = workflow_name
    rows = [
        {"keyname": "需求", "value": card_text(issue, 26)},
        {"keyname": "节点", "value": card_text(item.source_name, 26)},
        {"keyname": "LOOP", "value": card_text(workflow_name, 26)},
    ]
    for action in actions:
        if action["key"] == "reject":
            target = card_rework_target(run, item.node_id)
            if target != "":
                rows.append({"keyname": "返工到", "value": card_text(target, 26)})
            break
    buttons, menu = notification_card_actions(actions)
    card: dict[str, Any] = {
        "card_type": "button_interaction",
        "task_id": item.id,
        "source": {
            "desc": {"waiting": "待人工确认", "failed": "执行失败"}.get(item.event_type, ""),
            "desc_color": 2,
        },
        "main_title": {
            "title": card_text(title, 26),
            "desc": "节点：" + card_text(item.source_name, 26),
        },
        "sub_title_text": body,
        "horizontal_content_list": rows,
        "button_list": buttons,
    }
    if menu is not None:
        card["action_menu"] = menu
    return card


NotificationCard = notification_card


def card_reason(run: Any, item: Any, content: str) -> tuple[str, str]:
    reason, required = "", ""
    node = run.nodes.get(item.node_id)
    if node is not None:
        summary, action = node_run_recovery_summary(node)
        if summary != "":
            return summary, action
        if node.gate_result is not None:
            reason = node.gate_result.summary
            if reason.strip() == "":
                reason = node.gate_result.reason
            required = node.gate_result.action_required
        if reason.strip() == "":
            reason = node.error or ""
    if reason.strip() == "":
        for line in content.split("\n"):
            line = line.strip()
            if line == "" or line.startswith(("#", "需求：", "LOOP：", "SOP：", "节点：", "查看详情：")):
                continue
            reason = line
            break
    if reason.strip() == "":
        if item.event_type == "waiting":
            reason = "流程在此设置了人工确认，请确认后继续。"
        else:
            reason = "节点执行失败，请查看运行详情。"
    return reason, required


CardReason = card_reason


def notification_card_issue(content: str) -> str:
    for line in content.split("\n"):
        trimmed = line.strip()
        if trimmed.startswith("需求："):
            issue = trimmed[len("需求：") :]
            if issue.strip() != "":
                return issue.strip()
    return "未关联需求"


NotificationCardIssue = notification_card_issue


def notification_card_details(run: Any, item: Any, content: str, details_url: str = "") -> str:
    node = run.nodes.get(item.node_id)
    if node is None:
        return ""
    reason, required = node.error or "", ""
    findings: list[Any] = []
    if node.gate_result is not None:
        if (node.gate_result.reason or "").strip() != "":
            reason = node.gate_result.reason
        required = node.gate_result.action_required
        findings = node.gate_result.findings or []
    if len(reason) <= 76 and len(required) <= 28 and len(findings) == 0:
        return ""
    workflow_name = run.workflow_snapshot.name if run.workflow_snapshot is not None else ""
    text = (
        "### "
        + notification_card_issue(content)
        + "\n节点："
        + item.source_name
        + "\nLOOP："
        + workflow_name
        + "\n\n**原因**\n"
        + reason
    )
    if required != "":
        text += "\n\n**需要处理**\n" + required
    for finding in findings:
        text += "\n\n- " + finding.title + "\n" + finding.evidence
    text += "\n\n请使用随后发送的操作卡片处理。"
    footer = ""
    if details_url != "":
        try:
            link = urlparse(details_url)
            if link.scheme in ("http", "https") and link.netloc != "":
                footer = "\n\n[查看运行详情](" + details_url + ")"
        except ValueError:
            footer = ""
    return notification_text(text, 16000 - len(footer.encode("utf-8"))) + footer


NotificationCardDetails = notification_card_details


def card_text(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    text = text.replace("**", "").replace("`", "")
    if limit <= 0:
        return ""
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


CardText = card_text


async def update_action_card(ws: Any, ctx: Any, item: Any, result: str, finish: bool) -> None:
    state = ws.stream_state(item.id)
    async with state.lock:
        if state.finished:
            return
        card = handled_card(item.card_task_id, "正在处理，请稍候")
        if finish:
            title = "操作未完成"
            if "操作已完成" in result:
                title = "操作已完成"
            elif "过期" in result:
                title = "提醒已失效"
            card["main_title"] = {"title": title, "desc": card_text(result, 30)}
            card["sub_title_text"] = card_text(result, 112)
            card["button_list"] = [{"text": title, "key": "handled", "style": 4}]
        await ws.request(
            ctx,
            "aibot_respond_update_msg",
            item.request_id,
            {"response_type": "update_template_card", "template_card": card},
        )
        state.finished = finish


UpdateActionCard = update_action_card


def notification_card_actions(
    actions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    labels = {
        "answer": "提交答案",
        "approve": "通过并继续",
        "retry": "重新执行",
        "reject": "返工",
        "pass": "手动通过",
        "resume": "继续运行",
        "decline": "不再重试",
    }
    if len(actions) > 2:
        labels = {
            "answer": "提交答案",
            "approve": "通过",
            "retry": "重试",
            "reject": "返工",
            "pass": "放行",
            "resume": "继续",
            "decline": "不重试",
        }
    buttons: list[dict[str, Any]] = []
    for action in actions:
        key = action.get("key", "")
        text = labels.get(key, "")
        if text == "":
            text = action.get("text", "")
        button = dict(action)
        button["text"] = text
        buttons.append(button)
    return buttons, None


NotificationCardActions = notification_card_actions


def card_rework_target(run: Any, node_id: str) -> str:
    node, ok = _snapshot_node(run, node_id)
    if not ok or not node.reject_to:
        return ""
    target, ok = _snapshot_node(run, node.reject_to)
    if ok:
        return target.name
    return ""


CardReworkTarget = card_rework_target


__all__ = [
    "ActionsForDelivery",
    "CardDeliveryUnknown",
    "CardExpired",
    "ErrCardDeliveryUnknown",
    "ErrCardExpired",
    "NotificationCard",
    "NotificationCardActions",
    "NotificationCardDetails",
    "NotificationCardTask",
    "QueueNotificationCard",
    "Rejected",
    "SendResult",
    "WeComNodeQuestionRefPrefix",
    "WithNodeQuestion",
    "actions_for_delivery",
    "card_reason",
    "card_rework_target",
    "card_text",
    "handled_card",
    "node_question",
    "notification_card",
    "notification_card_actions",
    "notification_card_details",
    "notification_card_issue",
    "notification_card_task",
    "snapshot_node",
    "update_action_card",
    "wait_sent",
    "with_node_question",
]