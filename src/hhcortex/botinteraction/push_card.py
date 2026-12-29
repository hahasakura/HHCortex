from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from ..repo.bot_pending_drafts import (
    BOT_DRAFT_CANCELLED,
    BOT_DRAFT_EXECUTED,
    BOT_DRAFT_EXECUTING,
    BOT_DRAFT_EXPIRED,
    BOT_DRAFT_FAILED,
    BOT_DRAFT_PENDING,
    BOT_DRAFT_TTL,
)
from .channel import Delivered, NotDelivered, Rejected, SendResult, Unknown
from .util import truncate_runes, truncate_utf8

PushCardKeys = ["approve", "retry", "reject", "pass", "resume", "decline", "answer"]
PushCardAnswerField = "answer"

DraftActionConfirm = "draft_confirm"
DraftActionConfirmStart = "draft_confirm_start"
DraftActionCancel = "draft_cancel"
DraftActionSOP = "draft_sop"
DraftActionRepo = "draft_repo"

DRAFT_ACTION_CONFIRM = DraftActionConfirm
DRAFT_ACTION_CONFIRM_START = DraftActionConfirmStart
DRAFT_ACTION_CANCEL = DraftActionCancel
DRAFT_ACTION_SOP = DraftActionSOP
DRAFT_ACTION_REPO = DraftActionRepo


def draft_action(key: str) -> bool:
    return key in (
        DraftActionConfirm,
        DraftActionConfirmStart,
        DraftActionCancel,
        DraftActionSOP,
        DraftActionRepo,
    )


DraftAction = draft_action


def draft_select_action(key: str) -> bool:
    return key in (DraftActionSOP, DraftActionRepo)


DraftSelectAction = draft_select_action


@dataclass
class PushCardOption:
    value: str = ""
    text: str = ""


@dataclass
class PushCardSelect:
    key: str = ""
    label: str = ""
    placeholder: str = ""
    initial: str = ""
    options: list[PushCardOption] = field(default_factory=list)


@dataclass
class PushCardAction:
    key: str = ""
    text: str = ""
    danger: bool = False
    ref: str = ""


@dataclass
class PushCard:
    delivery_id: str = ""
    draft_id: str = ""
    body: str = ""
    details_label: str = ""
    title: str = ""
    tag: str = ""
    reason: str = ""
    required: str = ""
    rows: list[tuple[str, str]] = field(default_factory=list)
    actions: list[PushCardAction] = field(default_factory=list)
    details_url: str = ""
    selects: list[PushCardSelect] = field(default_factory=list)
    status: str = ""
    clarify_id: str = ""
    hint: str = ""
    required_label: str = ""
    locked_selects: list[PushCardSelect] = field(default_factory=list)

    def done(self, status: str) -> None:
        if len(self.selects) > 0:
            self.locked_selects = self.selects
        self.status, self.actions, self.selects, self.hint = status, [], [], ""

    Done = done

    def plain_text(self) -> str:
        lines = [self.tag + "：" + self.title, "原因：" + self.reason]
        if self.required != "":
            lines.append(self.required_label_text() + "：" + self.required)
        for row in self.rows:
            lines.append(row[0] + "：" + row[1])
        if self.hint != "":
            lines.append(self.hint)
        if self.details_url != "":
            lines.append("查看详情：")
            lines.append(self.details_url)
        return "\n".join(lines)

    PlainText = plain_text

    def required_label_text(self) -> str:
        if self.required_label != "":
            return self.required_label
        return "待处理"

    def header_title(self) -> str:
        tag = self.tag
        if self.status != "":
            tag = "已处理"
        return tag + "：" + self.title

    headerTitle = header_title


def push_card_key(key: str) -> bool:
    if draft_action(key):
        return True
    from .clarify_card import clarify_action

    if clarify_action(key):
        return True
    return key in PushCardKeys


def feishu_card_json(c: PushCard) -> bytes:
    def plain(text: str) -> dict[str, Any]:
        return {"tag": "plain_text", "content": text}

    elements: list[Any] = []
    if c.body != "":
        elements.append({"tag": "div", "text": plain(c.body)})
    if c.reason != "":
        elements.append({"tag": "div", "text": plain("原因：" + c.reason)})
    if c.required != "":
        elements.append({"tag": "div", "text": plain(c.required_label_text() + "：" + c.required)})
    fields: list[Any] = []
    for row in c.rows:
        fields.append({"is_short": True, "text": plain(row[0] + "：" + row[1])})
    if fields:
        elements.append({"tag": "div", "fields": fields})
    if c.hint != "":
        elements.append({"tag": "div", "text": plain(c.hint)})

    def value(key: str, ref: str) -> dict[str, str]:
        if c.clarify_id != "":
            return {"af_action": key, "af_clarify": c.clarify_id, "af_ref": ref}
        if c.draft_id != "":
            return {"af_action": key, "af_draft": c.draft_id}
        return {"af_action": key, "af_delivery": c.delivery_id}

    for choice in c.selects:
        options = [{"text": plain(o.text), "value": o.value} for o in choice.options]
        sel: dict[str, Any] = {
            "tag": "select_static",
            "placeholder": plain(choice.placeholder),
            "options": options,
            "value": value(choice.key, ""),
        }
        if choice.initial != "":
            sel["initial_option"] = choice.initial
        elements.append({"tag": "div", "text": plain(choice.label)})
        elements.append({"tag": "action", "actions": [sel]})
    if c.status != "":
        elements.append({"tag": "note", "elements": [plain(c.status)]})
    buttons: list[Any] = []
    for a in c.actions:
        if a.key == "answer":
            # Card JSON 1.0 form: the input comes back as form_value.
            elements.append(
                {
                    "tag": "form",
                    "name": "af_answer_form",
                    "elements": [
                        {
                            "tag": "input",
                            "name": PushCardAnswerField,
                            "placeholder": plain("填写答案"),
                            "max_length": 1000,
                            "width": "fill",
                        },
                        {
                            "tag": "button",
                            "text": plain(a.text),
                            "type": "primary",
                            "action_type": "form_submit",
                            "name": "af_answer_submit",
                            "value": value(a.key, a.ref),
                        },
                    ],
                }
            )
            continue
        kind = "primary"
        if a.danger:
            kind = "danger"
        buttons.append({"tag": "button", "text": plain(a.text), "type": kind, "value": value(a.key, a.ref)})
    if c.details_url != "":
        label = c.details_label
        if label == "":
            label = "查看详情"
        buttons.append({"tag": "button", "text": plain(label), "type": "default", "url": c.details_url})
    if buttons:
        elements.append({"tag": "action", "actions": buttons})
    template = "orange"
    if c.status != "":
        template = "grey"
    elif c.tag == "执行失败":
        template = "red"
    elif c.draft_id != "" or c.clarify_id != "":
        template = "blue"
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"template": template, "title": plain(c.header_title())},
        "elements": elements,
    }
    return json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def feishu_card_object(c: PushCard) -> dict[str, Any]:
    return json.loads(feishu_card_json(c).decode("utf-8"))


def dingtalk_card_params(c: PushCard) -> dict[str, str]:
    lines = ["**原因**：" + dingtalk_markdown_text(c.reason)]
    if c.required != "":
        lines.append("**" + c.required_label_text() + "**：" + dingtalk_markdown_text(c.required))
    for row in c.rows:
        lines.append("**" + row[0] + "**：" + dingtalk_markdown_text(row[1]))
    if c.hint != "":
        lines.append(dingtalk_markdown_text(c.hint))
    params: dict[str, str] = {
        "title": c.tag + "：" + c.title,
        "content": "\n\n".join(lines),
        "detail_url": c.details_url,
        "status": "",
    }
    for key in PushCardKeys:
        params["show_" + key] = "false"
    for a in c.actions:
        params["show_" + a.key] = "true"
        params["text_" + a.key] = a.text
    return params


_DINGTALK_REPLACER = [
    ("*", "＊"),
    ("_", "＿"),
    ("[", "［"),
    ("]", "］"),
    ("#", "＃"),
    ("`", "'"),
    ("<", "＜"),
    (">", "＞"),
]


def dingtalk_markdown_text(text: str) -> str:
    out = text
    for old, new in _DINGTALK_REPLACER:
        out = out.replace(old, new)
    return out


def dingtalk_card_track(msg: Any) -> str:
    key = msg.send_key
    if len(key) > 12:
        key = key[:12]
    return msg.card.delivery_id + "." + key


def dingtalk_card_delivery(track: str) -> str:
    i = track.rfind(".")
    if i > 0:
        return track[:i]
    return track


def classify_ding_talk_card(status: int, data: bytes | str) -> SendResult:
    out: dict[str, Any] = {}
    try:
        parsed = json.loads(data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else data)
        if isinstance(parsed, dict):
            out = parsed
    except (ValueError, UnicodeDecodeError):
        pass
    code = str(out.get("code", "") or "") if isinstance(out.get("code"), str) else ""
    if status == 429:
        return SendResult(outcome=NotDelivered, code="429", retryable=True, safe_detail="钉钉限流，稍后重试")
    if status >= 500:
        return SendResult(
            outcome=Unknown, code=str(status), safe_detail="钉钉返回服务端错误，卡片送达结果未知"
        )
    if status == 401 or (status >= 400 and "accesstoken" in code.lower()):
        return SendResult(
            outcome=NotDelivered, code="token_invalid", retryable=True, safe_detail="钉钉访问凭证已失效，稍后重试"
        )
    if status != 200:
        code = code or str(status)
        detail = "钉钉拒绝了这张卡片（" + truncate_bytes(code, 64) + "）"
        if "template" in code:
            detail += "：请检查互动卡片模板 ID 是否正确、模板是否已发布"
        return SendResult(outcome=Rejected, code=truncate_bytes(code, 64), safe_detail=detail)
    result = out.get("result") if isinstance(out.get("result"), dict) else {}
    deliver_results = result.get("deliverResults") if isinstance(result.get("deliverResults"), list) else []
    if not deliver_results:
        return SendResult(outcome=Unknown, code="unparsed", safe_detail="钉钉卡片响应无法识别，送达结果未知")
    first = deliver_results[0] if isinstance(deliver_results[0], dict) else {}
    if not first.get("success"):
        error_msg = str(first.get("errorMsg", "") or "")
        return SendResult(
            outcome=Rejected,
            code="deliver_failed",
            safe_detail="钉钉未能投放卡片：" + truncate_bytes(error_msg, 120),
        )
    carrier_id = str(first.get("carrierId", "") or "")
    return SendResult(outcome=Delivered, platform_message_id=truncate_bytes(carrier_id, 191))


def truncate_bytes(value: str, limit: int) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    return raw[:limit].decode("utf-8", errors="ignore")


draftConfirmMarker = "\n\n以下操作需要你在平台确认后才会执行"

draftChoiceSuffix = re.compile(r"(（仓库：[^）]*）)?（(?:LOOP|SOP)：[^）]*）$")


def draft_status_line(d: Any) -> str:
    status = d.status
    if status == BOT_DRAFT_EXECUTING:
        return "正在执行，结果会回复在会话里"
    if status == BOT_DRAFT_EXECUTED:
        return "已执行，结果见会话里的回复"
    if status == BOT_DRAFT_FAILED:
        return "已处理，部分或全部未完成，详情见会话里的回复"
    if status == BOT_DRAFT_CANCELLED:
        return "已取消，没有执行"
    if status == BOT_DRAFT_EXPIRED:
        return "已过期，没有执行"
    return "这份操作已处理"


draftStatusLine = draft_status_line


def draft_card(draft: Any, reply: str, public_url: str) -> PushCard:
    body = reply
    i = body.find(draftConfirmMarker)
    if i >= 0:
        body = body[:i]
    ops = draft.summary.strip().split("\n")
    card = PushCard(
        draft_id=draft.id,
        tag="待你确认",
        title=f"{len(ops)} 项操作",
        body=body.strip(),
    )
    from ..domain.bot_identity import (
        pending_draft_selected,
        pending_draft_selected_repository,
    )
    from ..domain.constants import BotDraftDefaultSOP

    for i, op in enumerate(ops):
        op = op.strip()
        if op == "":
            continue
        if draft.sop is not None and i == draft.sop.index:
            # The LOOP is chosen in the selection below.
            op = draftChoiceSuffix.sub("", op)
        card.rows.append(("操作", op))
    if draft.sop is not None:
        sop = draft.sop
        if len(sop.repositories) > 0:
            default = "不绑定仓库（项目未设默认仓库）"
            if sop.default_repository_name != "":
                default = "项目默认仓库（" + sop.default_repository_name + "）"
            repo_select = PushCardSelect(
                key=DraftActionRepo,
                label="仓库",
                initial=pending_draft_selected_repository(draft),
                placeholder="选择仓库",
            )
            repo_select.options.append(PushCardOption(value=BotDraftDefaultSOP, text=default))
            for r in sop.repositories:
                repo_select.options.append(PushCardOption(value=r.id, text=r.name))
            card.selects.append(repo_select)
        sel = PushCardSelect(
            key=DraftActionSOP,
            label="LOOP",
            initial=pending_draft_selected(draft),
            placeholder="选择 LOOP",
        )
        sel.options.append(PushCardOption(value=BotDraftDefaultSOP, text="项目默认 LOOP（" + sop.default_name + "）"))
        for wf in sop.workflows:
            sel.options.append(PushCardOption(value=wf.id, text=wf.name))
        card.selects.append(sel)
    minutes = int(BOT_DRAFT_TTL.total_seconds() // 60)
    card.required = f"{minutes} 分钟内有效，只有发起人可以确认；每份操作只执行一次"
    card.actions = [PushCardAction(key=DraftActionConfirm, text="确认执行")]
    if "（LOOP：" in draft.summary or "（SOP：" in draft.summary:
        card.actions.append(PushCardAction(key=DraftActionConfirmStart, text="确认并启动 LOOP"))
    card.actions.append(PushCardAction(key=DraftActionCancel, text="取消", danger=True))
    base = public_url.rstrip("/")
    if base != "":
        card.details_url = base + "/bot-approve.html#draft=" + draft.id
        card.details_label = "在平台确认"
    if draft.status != BOT_DRAFT_PENDING:
        card.done(draft_status_line(draft))
    return card


def validate_public_url(raw: str) -> str:
    raw = raw.strip()
    if raw == "":
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return raw


async def draft_card_for(svc: Any, item: Any, public_url: str) -> PushCard | None:
    draft = await svc.store.assistant.bot_pending_draft_for_interaction(item.id)
    if draft is None:
        return None
    return draft_card(draft, item.reply, public_url)


async def draft_card_by_id(svc: Any, draft: Any) -> PushCard:
    reply = ""
    try:
        item = await svc.store.bot_interactions.bot_interaction(draft.interaction_id)
        reply = item.reply
    except Exception:
        pass
    return draft_card(draft, reply, await svc.public_url_value())


__all__ = [
    "DRAFT_ACTION_CANCEL",
    "DRAFT_ACTION_CONFIRM",
    "DRAFT_ACTION_CONFIRM_START",
    "DRAFT_ACTION_REPO",
    "DRAFT_ACTION_SOP",
    "DraftAction",
    "DraftActionCancel",
    "DraftActionConfirm",
    "DraftActionConfirmStart",
    "DraftActionRepo",
    "DraftActionSOP",
    "DraftSelectAction",
    "PushCard",
    "PushCardAction",
    "PushCardAnswerField",
    "PushCardKeys",
    "PushCardOption",
    "PushCardSelect",
    "classify_ding_talk_card",
    "dingtalk_card_delivery",
    "dingtalk_card_params",
    "dingtalk_card_track",
    "dingtalk_markdown_text",
    "draftConfirmMarker",
    "draft_card",
    "draft_card_by_id",
    "draft_card_for",
    "draft_choice_suffix",
    "draft_status_line",
    "feishu_card_json",
    "feishu_card_object",
    "push_card_key",
    "truncate_runes",
    "truncate_utf8",
]

# Lowercase alias used in tests.
draft_choice_suffix = draftChoiceSuffix