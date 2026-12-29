from __future__ import annotations

import asyncio
import logging
from typing import Any

from .cards import card_text
from .channel import Delivered
from .push_card import DraftActionCancel, PushCard, PushCardOption, PushCardSelect
from .util import random_id

logger = logging.getLogger(__name__)

DraftActionSubmit = "draft_submit"
draftOpKey = "draft_op"
wecomSelectLimit = 10


def wecom_card_task_id(card: PushCard) -> str:
    nonce = random_id()[:12]
    if card.clarify_id != "":
        ref = ""
        if len(card.actions) > 0:
            ref = card.actions[0].ref
        return card.clarify_id + "_" + ref + "_" + nonce
    return card.draft_id + "_" + nonce


WeComCardTaskID = wecom_card_task_id


def wecom_select_options(sel: PushCardSelect) -> tuple[list[dict[str, str]], bool]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(o: PushCardOption) -> None:
        if o.value in seen or len(out) == wecomSelectLimit:
            return
        seen.add(o.value)
        out.append({"id": o.value, "text": card_text(o.text, 30)})

    if len(sel.options) > 0:
        add(sel.options[0])
    for o in sel.options:
        if o.value == sel.initial:
            add(o)
    for o in sel.options:
        add(o)
    return out, len(sel.options) > len(out)


WeComSelectOptions = wecom_select_options


def wecom_card(card: PushCard, task_id: str) -> dict[str, Any]:
    title = card_text(card.header_title(), 26)
    choices = card.selects
    if len(choices) == 0:
        choices = card.locked_selects
    if len(choices) > 0 and card.draft_id != "":
        selects: list[dict[str, Any]] = []
        truncated = False
        for sel in choices:
            options, cut = wecom_select_options(sel)
            truncated = truncated or cut
            item: dict[str, Any] = {
                "question_key": sel.key,
                "title": sel.label,
                "option_list": options,
            }
            if sel.initial != "":
                item["selected_id"] = sel.initial
            selects.append(item)
        if len(card.actions) > 0:
            op: dict[str, Any] = {
                "question_key": draftOpKey,
                "title": "提交后",
                "selected_id": card.actions[0].key,
            }
            options = []
            for a in card.actions:
                text = a.text
                if a.key == DraftActionCancel:
                    text = "取消，不执行"
                options.append({"id": a.key, "text": text})
            op["option_list"] = options
            selects.append(op)
        desc = "选好后点“提交”"
        if truncated:
            desc = "选项未列全时，请用上方链接在平台确认"
        out: dict[str, Any] = {
            "card_type": "multiple_interaction",
            "task_id": task_id,
            "main_title": {"title": title, "desc": desc},
            "submit_button": {"text": "提交", "key": DraftActionSubmit},
        }
        if card.status != "":
            out["main_title"] = {"title": title, "desc": card_text(card.status, 44)}
            out["replace_text"] = card_text(card.status, 20)
            for s in selects:
                s["disable"] = True
        out["select_list"] = selects
        return out
    body = card.body.strip()
    if card.reason != "":
        body = (body + "\n原因：" + card.reason).strip()
    if card.required != "":
        body = (body + "\n" + card.required).strip()
    out = {
        "card_type": "button_interaction",
        "task_id": task_id,
        "main_title": {"title": title, "desc": card_text(card.tag, 26)},
    }
    if body != "":
        out["sub_title_text"] = card_text(body, 112)
    rows: list[dict[str, str]] = []
    for row in card.rows:
        if len(rows) == 6:
            break
        rows.append({"keyname": card_text(row[0], 5), "value": card_text(row[1], 26)})
    if len(rows) > 0:
        out["horizontal_content_list"] = rows
    buttons: list[dict[str, Any]] = []
    for a in card.actions:
        style = 1
        if a.danger:
            style = 4
        buttons.append({"text": card_text(a.text, 10), "key": a.key, "style": style})
    if card.status != "":
        out["sub_title_text"] = card_text(card.status, 112)
        buttons = [{"text": card_text(card.status, 10), "key": "handled", "style": 3}]
    if len(buttons) > 6:
        buttons = buttons[:6]
    out["button_list"] = buttons
    if card.details_url != "":
        label = card.details_label or "查看详情"
        out["jump_list"] = [{"type": 1, "title": label, "url": card.details_url}]
    return out


WeComCard = wecom_card


async def send_wecom_card(ctx: Any, conn: Any, chat_id: str, card: PushCard | None) -> None:
    send_card = getattr(conn, "send_card", None) or getattr(conn, "sendCard", None)
    if send_card is None or card is None:
        return
    result = send_card(ctx, chat_id, wecom_card(card, wecom_card_task_id(card)))
    if hasattr(result, "__await__"):
        result = await result
    if result is not None and getattr(result, "outcome", None) != Delivered:
        logger.info(
            "wecom card not sent outcome=%s code=%s", getattr(result, "outcome", ""), getattr(result, "code", "")
        )


SendWeComCard = send_wecom_card


async def wecom_card_answer(ctx: Any, ws: Any, ev: Any, ack: Any) -> None:
    if ws is None or getattr(ws, "conn", None) is None or ev.route.request_id == "":
        return
    card = getattr(ack, "card", None)
    if card is not None and card.status != "" and (card.draft_id != "" or card.clarify_id != ""):
        if getattr(ack, "interaction_id", "") != "":
            state = ws.stream_state(ack.interaction_id)
            async with state.lock:
                taken = state.finished
                state.finished = True
            if taken:
                return
        rendered = wecom_card(card, ev.card_task_id)

        async def update() -> None:
            try:
                await ws.request(
                    ctx,
                    "aibot_respond_update_msg",
                    ev.route.request_id,
                    {"response_type": "update_template_card", "template_card": rendered},
                )
            except Exception:
                logger.info("wecom card update failed action=%s", ev.action)

        asyncio.ensure_future(update())
        return
    if getattr(ack, "ignored", "") != "" and getattr(ack, "toast", "") != "" and ev.chat_id != "":

        async def refuse() -> None:
            try:
                await ws.send(ctx, ev.chat_id, ack.toast)
            except Exception:
                logger.info("wecom card refusal not sent action=%s", ev.action)

        asyncio.ensure_future(refuse())


WeComCardAnswer = wecom_card_answer


def wecom_card_selections(items: list[dict[str, Any]] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        option_ids = item.get("option_ids")
        option_id: list[Any] = []
        if isinstance(option_ids, dict) and isinstance(option_ids.get("option_id"), list):
            option_id = option_ids["option_id"]
        question_key = str(item.get("question_key", "") or "")
        if len(option_id) > 0 and question_key != "":
            out[question_key] = str(option_id[0] or "").strip()
    return out


WeComCardSelections = wecom_card_selections


__all__ = [
    "DraftActionSubmit",
    "SendWeComCard",
    "WeComCard",
    "WeComCardAnswer",
    "WeComCardSelections",
    "WeComCardTaskID",
    "WeComSelectOptions",
    "draftOpKey",
    "send_wecom_card",
    "wecomCardAnswer",
    "wecomSelectLimit",
    "wecom_card",
    "wecom_card_answer",
    "wecom_card_selections",
    "wecom_card_task_id",
    "wecom_select_options",
]

wecomCard = wecom_card
wecomCardTaskID = wecom_card_task_id
wecomSelectOptions = wecom_select_options
wecomCardSelections = wecom_card_selections
sendWeComCard = send_wecom_card
wecomCardAnswer = wecom_card_answer