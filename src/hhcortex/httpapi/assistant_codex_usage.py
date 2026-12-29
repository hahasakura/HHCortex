"""Codex app-server token usage collection."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


@dataclass
class CodexTokenUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0

    def to_wire(self) -> dict[str, int]:
        return {
            "inputTokens": self.input_tokens,
            "cachedInputTokens": self.cached_input_tokens,
            "cacheWriteInputTokens": self.cache_write_input_tokens,
            "outputTokens": self.output_tokens,
            "reasoningOutputTokens": self.reasoning_tokens,
            "totalTokens": self.total_tokens,
        }


def _as_usage(value: Any) -> CodexTokenUsage | None:
    if value is None:
        return None
    if isinstance(value, CodexTokenUsage):
        return value
    if isinstance(value, dict):
        return CodexTokenUsage(
            input_tokens=int(value.get("inputTokens", value.get("input_tokens", 0)) or 0),
            cached_input_tokens=int(value.get("cachedInputTokens", value.get("cached_input_tokens", 0)) or 0),
            cache_write_input_tokens=int(
                value.get("cacheWriteInputTokens", value.get("cache_write_input_tokens", 0)) or 0
            ),
            output_tokens=int(value.get("outputTokens", value.get("output_tokens", 0)) or 0),
            reasoning_tokens=int(
                value.get("reasoningOutputTokens", value.get("reasoning_tokens", 0)) or 0
            ),
            total_tokens=int(value.get("totalTokens", value.get("total_tokens", 0)) or 0),
        )
    return CodexTokenUsage(
        input_tokens=int(getattr(value, "input_tokens", getattr(value, "inputTokens", 0)) or 0),
        cached_input_tokens=int(
            getattr(value, "cached_input_tokens", getattr(value, "cachedInputTokens", 0)) or 0
        ),
        cache_write_input_tokens=int(
            getattr(value, "cache_write_input_tokens", getattr(value, "cacheWriteInputTokens", 0)) or 0
        ),
        output_tokens=int(getattr(value, "output_tokens", getattr(value, "outputTokens", 0)) or 0),
        reasoning_tokens=int(
            getattr(value, "reasoning_tokens", getattr(value, "reasoningOutputTokens", 0)) or 0
        ),
        total_tokens=int(getattr(value, "total_tokens", getattr(value, "totalTokens", 0)) or 0),
    )


def collect_usage(server: Any, last: Any, total: Any) -> list[str]:
    """Collect one Codex model call's usage delta and return NDJSON lines."""
    last_u = _as_usage(last) or CodexTokenUsage()
    total_u = _as_usage(total)
    previous = getattr(server, "usage_total", None)
    delta = CodexTokenUsage(**last_u.__dict__)
    if total_u is not None and previous is not None:
        prev = _as_usage(previous) or CodexTokenUsage()
        if (
            total_u.input_tokens < prev.input_tokens
            or total_u.output_tokens < prev.output_tokens
            or total_u.cached_input_tokens < prev.cached_input_tokens
            or total_u.cache_write_input_tokens < prev.cache_write_input_tokens
            or total_u.total_tokens < prev.total_tokens
        ):
            return []
        delta = CodexTokenUsage(
            input_tokens=total_u.input_tokens - prev.input_tokens,
            cached_input_tokens=total_u.cached_input_tokens - prev.cached_input_tokens,
            cache_write_input_tokens=total_u.cache_write_input_tokens - prev.cache_write_input_tokens,
            output_tokens=total_u.output_tokens - prev.output_tokens,
            total_tokens=total_u.total_tokens - prev.total_tokens,
            reasoning_tokens=max(0, total_u.reasoning_tokens - prev.reasoning_tokens),
        )
    if total_u is not None:
        server.usage_total = CodexTokenUsage(**total_u.__dict__)
    if delta.total_tokens == 0:
        delta.total_tokens = delta.input_tokens + delta.output_tokens
    sum_u = getattr(server, "usage_sum", None) or CodexTokenUsage()
    sum_u.input_tokens += delta.input_tokens
    sum_u.cached_input_tokens += delta.cached_input_tokens
    sum_u.cache_write_input_tokens += delta.cache_write_input_tokens
    sum_u.output_tokens += delta.output_tokens
    sum_u.reasoning_tokens += delta.reasoning_tokens
    sum_u.total_tokens += delta.total_tokens
    server.usage_sum = sum_u
    usage = {
        "input_tokens": sum_u.input_tokens,
        "cached_input_tokens": sum_u.cached_input_tokens,
        "cache_creation_input_tokens": sum_u.cache_write_input_tokens,
        "output_tokens": sum_u.output_tokens,
        "reasoning_tokens": sum_u.reasoning_tokens,
        "total_tokens": sum_u.total_tokens,
    }
    server.usage = usage
    payload = {"type": "usage", "usage": usage}
    try:
        from .assistant_engine_codex import codex_line
    except Exception:
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        text = (
            text.replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        return [text]
    return [codex_line(payload)]


class AssistantCodexUsageMixin:
    """Codex usage helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


__all__ = [
    "AssistantCodexUsageMixin",
    "CodexTokenUsage",
    "collect_usage",
    "register_routes",
]