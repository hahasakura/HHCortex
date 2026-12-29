"""Assistant CLI usage accumulation."""

from __future__ import annotations

import json
from typing import Any

from .assistant_session_usage import assistant_usage_reported


def _token_usage() -> Any:
    from hhcortex.domain.models import TokenUsage

    return TokenUsage()


def _as_usage_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "to_wire"):
        wire = value.to_wire()
        return wire if isinstance(wire, dict) else {}
    return {}


class AssistantTurnUsage:
    """Sums the usage of every CLI invocation behind one reply."""

    def __init__(self) -> None:
        self.total = _token_usage()

    def add(self, usage: Any) -> None:
        if isinstance(usage, dict):
            from hhcortex.runtime.protocol_tools import parse_token_usage

            usage = parse_token_usage(usage)
        first = not assistant_usage_reported(self.total)
        if first:
            self.total.cost_pricing_version = str(getattr(usage, "cost_pricing_version", "") or "")
        elif self.total.cost_pricing_version != str(getattr(usage, "cost_pricing_version", "") or ""):
            self.total.cost_pricing_version = ""
        self.total.input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
        self.total.output_tokens += int(getattr(usage, "output_tokens", 0) or 0)
        self.total.cache_read_tokens += int(getattr(usage, "cache_read_tokens", 0) or 0)
        self.total.cache_write_tokens += int(getattr(usage, "cache_write_tokens", 0) or 0)
        self.total.reasoning_tokens += int(getattr(usage, "reasoning_tokens", 0) or 0)
        self.total.cost_usd += float(getattr(usage, "cost_usd", 0) or 0)
        status = str(getattr(usage, "cost_status", "") or "")
        total_status = str(self.total.cost_status or "")
        if first:
            self.total.cost_status = status
        elif total_status in ("", "unknown") or status in ("", "unknown"):
            self.total.cost_status = "unknown"
        elif total_status == "estimated" or status == "estimated":
            self.total.cost_status = "estimated"
        self.total.total_tokens += int(getattr(usage, "total_tokens", 0) or 0)

    def snapshot(self) -> Any:
        if not assistant_usage_reported(self.total):
            return None
        from hhcortex.domain.models import TokenUsage

        total = self.total
        return TokenUsage(
            input_tokens=total.input_tokens,
            output_tokens=total.output_tokens,
            cache_read_tokens=total.cache_read_tokens,
            cache_write_tokens=total.cache_write_tokens,
            total_tokens=total.total_tokens,
            cost_usd=total.cost_usd,
            reasoning_tokens=total.reasoning_tokens,
            context_window=total.context_window,
            cost_status=total.cost_status,
            cost_pricing_version=total.cost_pricing_version,
        )


def _parse_usage_dict(value: Any) -> Any:
    from hhcortex.runtime.protocol_tools import parse_token_usage

    raw = value if isinstance(value, dict) else _as_usage_dict(value)
    return parse_token_usage(raw)


class AssistantCLIUsage:
    def __init__(self, session: Any = None) -> None:
        self.session = session
        self.final: Any = None
        self.messages: dict[str, dict[str, Any]] = {}
        self.active = ""
        self.anonymous = False
        self.next = 0

    def consume(self, line: str) -> None:
        try:
            frame = json.loads(line)
        except Exception:
            return
        if not isinstance(frame, dict):
            return
        if str(frame.get("parent_tool_use_id") or "") != "":
            return
        kind = str(frame.get("type") or "")
        if kind in ("result", "error", "usage"):
            if self.session is not None:
                if kind == "result":
                    meta = frame.get("_meta") if isinstance(frame.get("_meta"), dict) else {}
                    cost = frame.get("total_cost_usd")
                    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
                        cost = None
                    else:
                        cost = float(cost)
                    usage = frame.get("usage")
                    if not isinstance(usage, dict):
                        usage = None
                    try:
                        self.session.result(
                            str(frame.get("session_id") or ""),
                            usage,
                            cost,
                            meta.get("codebuddy.ai/turnUsage"),
                        )
                    except Exception:
                        pass
                return
            usage = _parse_usage_dict(frame.get("usage"))
            cost = frame.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                usage.cost_usd = float(cost)
                usage.cost_status = "reported"
            if assistant_usage_reported(usage):
                self.final = usage
        elif kind == "assistant":
            message = frame.get("message") if isinstance(frame.get("message"), dict) else {}
            msg_id = str(message.get("id") or "")
            if msg_id == "":
                msg_id = self.active
                if msg_id == "":
                    self.next += 1
                    msg_id = f"anonymous-{self.next}"
            elif self.anonymous and self.active != "":
                self.message(msg_id, self.messages.get(self.active, {}))
                self.messages.pop(self.active, None)
            self.message(msg_id, message.get("usage"))
            self.active, self.anonymous = "", False
        elif kind == "stream_event":
            event = frame.get("event") if isinstance(frame.get("event"), dict) else {}
            etype = str(event.get("type") or "")
            if etype == "message_start":
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                self.active = str(message.get("id") or "")
                self.anonymous = self.active == ""
                if self.anonymous:
                    self.next += 1
                    self.active = f"anonymous-{self.next}"
                self.message(self.active, message.get("usage"))
            elif etype == "message_delta":
                self.message(self.active, event.get("usage"))

    def message(self, msg_id: str, usage: Any) -> None:
        if not isinstance(usage, dict) or not usage:
            return
        if msg_id == "":
            msg_id = self.active
        bucket = self.messages.setdefault(msg_id, {})
        bucket.update(usage)

    def snapshot(self) -> Any:
        if self.final is not None:
            return self.final
        total = AssistantTurnUsage()
        for message in self.messages.values():
            total.add(_parse_usage_dict(message))
        usage = total.snapshot() or _token_usage()
        if self.session is not None:
            return self.session.finish(usage)
        return usage


class AssistantCliUsageMixin:
    """CLI usage helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AssistantCLIUsage",
    "AssistantCliUsageMixin",
    "AssistantTurnUsage",
    "register_routes",
]
