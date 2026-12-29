"""Beijing clock helpers for assistant prompts."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

ASSISTANT_CLOCK = timezone(timedelta(hours=8), "Asia/Shanghai")


def _default_now() -> datetime:
    return datetime.now(UTC)


ASSISTANT_NOW = _default_now

UTC_TIMESTAMP_PATTERN = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z\b")
ASSISTANT_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def _rewrite_timestamp(raw: str) -> str:
    body = raw[:-1]
    fraction = ""
    if "." in body:
        body, fraction = body.split(".", 1)
    try:
        parsed = datetime.strptime(body, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return raw
    local = parsed.astimezone(ASSISTANT_CLOCK)
    out = local.strftime("%Y-%m-%dT%H:%M:%S")
    if fraction:
        trimmed = fraction.rstrip("0")
        if trimmed:
            out += "." + trimmed
    return out + "+08:00"


def beijing_timestamps(text: str) -> str:
    """Rewrite RFC3339 UTC timestamps to the same instant at +08:00."""
    if not text:
        return text
    return UTC_TIMESTAMP_PATTERN.sub(lambda m: _rewrite_timestamp(m.group(0)), text)


def assistant_platform_result_for_model(tool: str, text: str) -> str:
    if tool == "runs_artifact_get":
        return text
    converted = beijing_timestamps(text)
    try:
        from .assistant_tool_result import fit_assistant_tool_result
    except Exception:
        return converted
    try:
        return fit_assistant_tool_result(tool, converted)
    except Exception:
        return converted


def assistant_clock_note() -> str:
    now = ASSISTANT_NOW()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    local = now.astimezone(ASSISTANT_CLOCK)
    weekday = ASSISTANT_WEEKDAYS[local.weekday()]
    return (
        "\n当前北京时间："
        + local.strftime("%Y-%m-%d %H:%M")
        + "（星期"
        + weekday
        + "）。回复里的时间一律用北京时间（UTC+8）表述，不要写 UTC；"
        + "平台工具结果里的时间戳已换算为 +08:00，直接照读即可。"
    )


class AssistantTimeMixin:
    """Marker mixin for the assistant time helpers."""


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "ASSISTANT_CLOCK",
    "ASSISTANT_NOW",
    "UTC_TIMESTAMP_PATTERN",
    "AssistantTimeMixin",
    "assistant_clock_note",
    "assistant_platform_result_for_model",
    "beijing_timestamps",
    "register_routes",
]