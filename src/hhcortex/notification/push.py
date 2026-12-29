"""Feishu/DingTalk/WeCom webhook push helpers."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Any

from ..domain import BotChannelWeCom, models
from ..domain.notification import channel_kind, is_webhook

PUSH_IDEMPOTENCY_WINDOW_US = 55 * 60 * 1_000_000
PUSH_IDEMPOTENCY_WINDOW_SECONDS = 55 * 60

_PLAIN_LINK_PATTERN = re.compile(r"\[([^\]\n]*)\]\((https?://[^)\s]+)\)")
_PLAIN_HEADING_PATTERN = re.compile(r"(?m)^#{1,6}[ \t]+")
_PLAIN_QUOTE_PATTERN = re.compile(r"(?m)^>[ \t]?")
_PLAIN_FONT_PATTERN = re.compile(r"</?font[^>]*>")


@dataclass
class PushTargetError(Exception):
    """A failed trial send with the classified evidence."""

    result: Any = None

    def __str__(self) -> str:
        if self.result is not None and getattr(self.result, "safe_detail", ""):
            return self.result.safe_detail
        outcome = getattr(self.result, "outcome", "")
        return "试发失败：" + str(outcome)


def push_channel(bot: models.NotificationBot) -> bool:
    return channel_kind(bot) != BotChannelWeCom


def plain_notification_text(content: str) -> str:
    """Turn WeCom Markdown of rendered notifications into plain text.

    Links keep the URL on its own line so chat clients do not swallow
    surrounding characters.
    """
    content = content or ""

    def replace_link(match: re.Match[str]) -> str:
        label = match.group(1).strip()
        url = match.group(2)
        if label == "" or label == url:
            return "\n" + url + "\n"
        return label + "：\n" + url + "\n"

    out = _PLAIN_LINK_PATTERN.sub(replace_link, content)
    out = _PLAIN_HEADING_PATTERN.sub("", out)
    out = _PLAIN_QUOTE_PATTERN.sub("", out)
    out = _PLAIN_FONT_PATTERN.sub("", out)
    out = out.replace("**", "")
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    return out.strip()


def notification_backoff(attempts: int) -> float:
    """Return the retry delay in seconds (1<<min(attempts,6))*10 + jitter."""
    delay = (1 << min(attempts, 6)) * 10
    jitter = secrets.token_bytes(1)[0] % 10
    return float(delay + jitter)


def notification_backoff_us(attempts: int) -> int:
    return int(notification_backoff(attempts) * 1_000_000)


__all__ = [
    "PUSH_IDEMPOTENCY_WINDOW_SECONDS",
    "PUSH_IDEMPOTENCY_WINDOW_US",
    "PushTargetError",
    "is_webhook",
    "notification_backoff",
    "notification_backoff_us",
    "plain_notification_text",
    "push_channel",
]