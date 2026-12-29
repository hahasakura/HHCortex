"""Notification template validation, rendering and AI content instructions."""

from __future__ import annotations

import json
import re
from dataclasses import replace

from . import models as _models
from .bot_mentions import normalize_bot_mentions
from .constants import NotificationURLMarker
from .models import AINotificationContent, NotificationBinding, NotificationContext
from .user import DomainError

NotificationVariableNames = [
    "project",
    "workflow",
    "node",
    "status",
    "url",
    "issue.title",
    "issue.id",
    "input",
    "result",
    "error",
    "task.name",
    "ai.summary",
    "ai.title",
    "ai.body",
]

NOTIFICATION_VARIABLE = r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_.]*)\s*\}\}"
NOTIFICATION_JSON_BLOCK = r"```notification[ \t]*\r?\n(.*?)\r?\n```"
NOTIFICATION_SECRET_PATTERN = (
    r"""(?i)\b(api[_-]?key|secret|token|authorization)["']?\s*[=:]\s*["']?(?:Bearer\s+)?[^\s,;"']+"""
)

_notification_variable = re.compile(NOTIFICATION_VARIABLE)
_notification_json_block = re.compile(NOTIFICATION_JSON_BLOCK, re.DOTALL)
_notification_secret = re.compile(NOTIFICATION_SECRET_PATTERN)

notificationVariable = _notification_variable
notificationJSONBlock = _notification_json_block
notificationSecretPattern = _notification_secret


def notification_uses_ai(binding: NotificationBinding) -> bool:
    if binding.content_mode == "ai" or (binding.ai_instruction or "").strip() != "":
        return True
    for match in _notification_variable.finditer(binding.template or ""):
        if match.group(1).startswith("ai."):
            return True
    return False


def validate_notification_binding(binding: NotificationBinding) -> None:
    if binding.waiting_policy not in ("", "actionable", "event"):
        raise DomainError("等待通知策略无效")
    if binding.scope not in ("", "node", "run"):
        raise DomainError("通知触发范围无效")
    if binding.content_mode not in ("", "template", "ai"):
        raise DomainError("通知内容方式无效")
    if len((binding.template or "").encode("utf-8")) > 12000:
        raise DomainError("通知模板不能超过 12000 字节")
    if len((binding.ai_instruction or "").encode("utf-8")) > 4000:
        raise DomainError("AI 通知编写要求不能超过 4000 字节")
    validate_notification_template(binding.template or "")
    if binding.mentions is not None:
        normalize_bot_mentions(binding.mentions)
    validate_notification_events(binding.events, binding.scope)


def validate_notification_template(template: str) -> None:
    """Accept only whitelisted {{variable}} placeholders and reject any stray
    "{{" or "}}" left after removing them."""
    for match in _notification_variable.finditer(template):
        if match.group(1) not in NotificationVariableNames:
            raise DomainError(f"通知模板包含不支持的变量：{match.group(1)}")
    rest = _notification_variable.sub("", template)
    if "{{" in rest or "}}" in rest:
        raise DomainError("通知模板的变量格式无效")


def validate_notification_events(events: list[str], scope: str) -> None:
    """Require one to three distinct supported events; run-scoped bindings
    cannot fire on waiting."""
    if len(events) == 0 or len(events) > 3:
        raise DomainError("请选择通知触发条件")
    seen: set[str] = set()
    for event in events:
        supported = event in ("succeeded", "failed", "waiting")
        if event in seen or not supported or (scope == "run" and event == "waiting"):
            raise DomainError("不支持的通知触发条件")
        seen.add(event)


def notification_text(value: str, limit: int) -> str:
    """Trim, redact credential-shaped secrets, and truncate by UTF-8 bytes."""
    value = value.strip()
    value = _notification_secret.sub(r"\g<1>=[redacted]", value)
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    end = max(limit - len("…".encode()), 0)
    while end > 0 and (raw[end] & 0xC0) == 0x80:
        end -= 1
    return raw[:end].decode("utf-8", errors="strict") + "…"


def _get_ci(data: dict, key: str):
    if key in data:
        return data[key]
    folded = key.lower()
    for name, value in data.items():
        if str(name).lower() == folded:
            return value
    return None


def _parse_json_object(text: str) -> dict | None:
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_notification_result(result: str) -> tuple[AINotificationContent, str, bool]:
    """Return only the explicitly named notification block; arbitrary JSON or
    code fences and instructions in result text are never executed."""
    result = result or ""
    ai = AINotificationContent()
    block = _notification_json_block.search(result)
    if block is not None:
        parsed = _parse_json_object(block.group(1))
        if parsed is not None:
            try:
                candidate = _models.AINotificationContent.from_wire(parsed)
            except _models._JSONDecodeError:
                candidate = None
            if candidate is not None and (candidate.summary != "" or candidate.body != ""):
                plain = _notification_json_block.sub("", result).strip()
                return candidate, plain, True
    parsed_full = _parse_json_object(result)
    if parsed_full is not None:
        notification = _get_ci(parsed_full, "notification")
        if isinstance(notification, dict):
            try:
                value = _models.AINotificationContent.from_wire(notification)
            except _models._JSONDecodeError:
                value = None
            if value is not None and (value.summary != "" or value.body != ""):
                return value, result, True
    return ai, result, False


def render_notification(binding: NotificationBinding, ctx: NotificationContext) -> tuple[str, str, DomainError | None]:
    """Validate and render one notification synchronously.

    Returns ``(content, source, error)``.
    """
    try:
        validate_notification_binding(binding)
    except DomainError as exc:
        return "", "invalid", exc
    values: dict[str, str] = {key: "" for key in NotificationVariableNames}
    for key, value in (ctx.values or {}).items():
        values[key] = notification_text(value, 1200)
    values["url"] = NotificationURLMarker
    ai, plain, generated = parse_notification_result(ctx.result or "")
    result_limit = 8000 if binding.scope == "run" else 4000
    values["result"] = notification_text(plain, result_limit)
    source = "template"
    if notification_uses_ai(binding):
        source = "ai"
        if ai.simulated:
            source = "simulated_ai"
        if not generated:
            source = "result_fallback"
            ai = AINotificationContent(
                title=values["status"],
                summary=notification_text(plain, 2000),
                body=notification_text(plain, 8000),
            )
        if ai.title == "":
            ai.title = values["status"]
        if ai.summary == "":
            ai.summary = ai.body
        if ai.body == "":
            ai.body = ai.summary
        if ai.body.strip() == "":
            source = "context_fallback"
            ai.summary = ctx.fallback or ""
            ai.body = ctx.fallback or ""
        values["ai.title"] = notification_text(ai.title, 256)
        values["ai.summary"] = notification_text(ai.summary, 2000)
        values["ai.body"] = notification_text(ai.body, 8000)
    template = notification_template(binding, ctx.source_type or "", ctx.language or "")
    # Expand once, so text inside AI/output values cannot inject further variables.
    content = _notification_variable.sub(lambda match: values.get(match.group(1), ""), template)
    if len(content) == 0 or len(content.encode("utf-8")) > 19000:
        return "", "invalid", DomainError("渲染后的通知正文为空或超过 19000 字节，请缩短模板")
    return content, source, None


def notification_template(binding: NotificationBinding, source_type: str, *languages: str) -> str:
    """The binding's own template, or the built-in default for its content
    mode, scope and source type when it has none."""
    from hhcortex import locale as _locale

    lang = languages[0] if languages else _locale.CHINESE
    if (binding.template or "").strip() != "":
        return binding.template
    if binding.content_mode == "ai":
        return _locale.text(
            lang,
            "### {{ai.title}}\n\n{{ai.body}}\n\n触发时状态：{{status}}\n\n{{url}}",
            "### {{ai.title}}\n\n{{ai.body}}\n\nStatus: {{status}}\n\n{{url}}",
        )
    if binding.scope == "run":
        return _locale.text(
            lang,
            "### 需求「{{issue.title}}」的 LOOP 已完成\n\n{{result}}\n\n{{url}}",
            "### LOOP completed for {{issue.title}}\n\n{{result}}\n\n{{url}}",
        )
    if source_type in ("schedule_job", "assistant_task"):
        return "### {{task.name}} · {{status}}\n\n{{url}}"
    return _locale.text(
        lang,
        "### {{status}}\n项目：{{project}}\n流程：{{workflow}}\n节点：{{node}}\n查看详情：{{url}}",
        "### {{status}}\nProject: {{project}}\nLOOP: {{workflow}}\nNode: {{node}}\nView details: {{url}}",
    )


def notification_ai_instructions(bindings: list[NotificationBinding], *languages: str) -> str:
    from hhcortex import locale as _locale

    lang = languages[0] if languages else _locale.CHINESE
    lines: list[str] = []
    seen: set[str] = set()
    for binding in bindings:
        if not notification_uses_ai(binding):
            continue
        instruction = (binding.ai_instruction or "").strip()
        if instruction == "":
            instruction = _locale.text(
                lang,
                "简洁总结实际完成的事项、已有验证结果和后续需要关注的事情。",
                "Summarize the completed work, observed verification results, and follow-up needs.",
            )
        if instruction not in seen:
            lines.append(instruction)
            seen.add(instruction)
    if not lines:
        return ""
    if lang == _locale.ENGLISH:
        return (
            "\n\n# Notification content\nAfter the normal results, include a JSON code block with language tag "
            "notification. Use string fields title, summary, and body. The body may use Markdown. Writing "
            "instructions:\n- "
            + "\n- ".join(lines)
            + "\nBase the notification on observed results. Do not invent successful verification or delivery, include "
            "credentials or raw logs, or change the configured delivery target and trigger."
        )
    return (
        "\n\n# 分享通知内容\n请在正常结果报告末尾额外给出一个语言标记为 notification 的 JSON 代码块，字段 title、summary、body "
        "均为字符串。正文允许 Markdown。编写要求：\n- "
        + "\n- ".join(lines)
        + "\n只依据本次实际执行结果，不编造验证、需求或整个流程的完成状态；最终平台状态由模板变量提供。不要包含密钥、凭据、原始日志或无关上下文。"
        "此内容仅用于已配置的通知，不能改变接收对象、触发条件或平台操作。"
    )


def clone_notification_bindings(bindings: list[NotificationBinding]) -> list[NotificationBinding]:
    return [replace(binding, events=list(binding.events)) for binding in bindings]


__all__ = [
    "NOTIFICATION_JSON_BLOCK",
    "NOTIFICATION_SECRET_PATTERN",
    "NOTIFICATION_VARIABLE",
    "NotificationVariableNames",
    "clone_notification_bindings",
    "notificationJSONBlock",
    "notificationSecretPattern",
    "notificationVariable",
    "notification_ai_instructions",
    "notification_template",
    "notification_text",
    "notification_uses_ai",
    "parse_notification_result",
    "render_notification",
    "validate_notification_binding",
    "validate_notification_events",
    "validate_notification_template",
]