"""CLI session usage cursor accounting."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ASSISTANT_ENGINE_CLAUDE = "claude-code"
ASSISTANT_ENGINE_CODEBUDDY = "codebuddy"


def _token_usage() -> Any:
    from hhcortex.domain.models import TokenUsage

    return TokenUsage()


def _parse_token_usage(usage: Any) -> Any:
    from hhcortex.runtime.protocol_tools import parse_token_usage

    if not isinstance(usage, dict):
        return _token_usage()
    out = parse_token_usage(usage)
    # Cursor files use the TokenUsage wire shape (camelCase).  runtime
    # ParseTokenUsage only understands SQL/JSON token aliases plus
    # total_cost_usd, so fill in the remaining wire fields here.
    if "costUsd" in usage and "total_cost_usd" not in usage:
        try:
            out.cost_usd = float(usage.get("costUsd") or 0)
        except (TypeError, ValueError):
            out.cost_usd = 0.0
    if "costStatus" in usage and usage.get("costStatus") is not None:
        out.cost_status = str(usage.get("costStatus") or "")
    if "costPricingVersion" in usage and usage.get("costPricingVersion") is not None:
        out.cost_pricing_version = str(usage.get("costPricingVersion") or "")
    if out.reasoning_tokens == 0 and "reasoningTokens" in usage:
        try:
            out.reasoning_tokens = int(usage.get("reasoningTokens") or 0)
        except (TypeError, ValueError):
            out.reasoning_tokens = 0
    if out.total_tokens == 0 and "totalTokens" in usage:
        try:
            out.total_tokens = int(usage.get("totalTokens") or 0)
        except (TypeError, ValueError):
            out.total_tokens = 0
    if out.context_window == 0 and "contextWindow" in usage:
        try:
            out.context_window = int(usage.get("contextWindow") or 0)
        except (TypeError, ValueError):
            out.context_window = 0
    return out


def _usage_wire(usage: Any) -> dict[str, Any]:
    if hasattr(usage, "to_wire"):
        return usage.to_wire()
    if isinstance(usage, dict):
        return dict(usage)
    return {}


def _usage_from_wire(data: Any) -> Any:
    out = _token_usage()
    if isinstance(data, dict):
        usage = data.get("usage", data)
        parsed = _parse_token_usage(usage)
        return parsed
    return out


def _usage_value(usage: Any, attr: str) -> Any:
    if isinstance(usage, dict):
        camel = "".join(part.capitalize() if i else part for i, part in enumerate(attr.split("_")))
        for key in (attr, camel):
            if key in usage:
                return usage[key]
        return None
    return getattr(usage, attr, None)


def assistant_usage_reported(usage: Any) -> bool:
    for attr in (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "total_tokens",
        "reasoning_tokens",
    ):
        try:
            if int(_usage_value(usage, attr) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    try:
        return float(_usage_value(usage, "cost_usd") or 0) > 0
    except (TypeError, ValueError):
        return False


@dataclass
class AssistantUsageCursor:
    version: int = 0
    session: str = ""
    usage: Any = field(default_factory=_token_usage)


def reported_session_cost_delta(current: Any, previous: Any) -> tuple[float, bool]:
    cur_status = getattr(current, "cost_status", "")
    prev_status = getattr(previous, "cost_status", "")
    cur = float(getattr(current, "cost_usd", 0) or 0)
    prev = float(getattr(previous, "cost_usd", 0) or 0)
    if cur_status != "reported" or prev_status != "reported":
        return 0.0, False
    if prev < 0 or cur < prev or math.isnan(cur) or math.isnan(prev) or math.isinf(cur) or math.isinf(prev):
        return 0.0, False
    return cur - prev, True


def code_buddy_usage_delta(current: Any, previous: Any) -> tuple[Any, bool]:
    out = _token_usage()
    fields = (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "total_tokens",
    )
    for attr in fields:
        cur = int(getattr(current, attr, 0) or 0)
        prev = int(getattr(previous, attr, 0) or 0)
        if cur < prev or prev < 0:
            return _token_usage(), False
        setattr(out, attr, cur - prev)
    amount, ok = reported_session_cost_delta(current, previous)
    if ok:
        out.cost_usd = amount
        out.cost_status = "reported"
    return out, True


class AssistantSessionUsage:
    def __init__(self, root: str, session: str, resume: bool, provider: str) -> None:
        digest = hashlib.sha256(session.encode("utf-8")).hexdigest()
        self.path = os.path.join(root, f"{provider}-usage-{digest}.json")
        self.session = session
        self.resume = resume
        self.provider = provider
        self.previous: AssistantUsageCursor | None = None
        self.cumulative: Any = None
        self.turn: Any = None
        if resume:
            try:
                data = json.loads(Path(self.path).read_text(encoding="utf-8"))
            except Exception:
                data = None
            if isinstance(data, dict) and int(data.get("version", 0) or 0) == 1:
                self.previous = AssistantUsageCursor(
                    version=1,
                    session=str(data.get("session", "") or ""),
                    usage=_parse_token_usage(data.get("usage")),
                )
                self.session = self.previous.session

    def result(self, session: str, usage: Any, cost: float | None, meta: Any) -> None:
        if session:
            self.session = session
        self.turn = None
        if usage is not None or cost is not None:
            u = _parse_token_usage(usage)
            if cost is not None and (self.provider != ASSISTANT_ENGINE_CODEBUDDY or cost != 0):
                u.cost_usd = float(cost)
                u.cost_status = "reported"
            if (
                self.provider == ASSISTANT_ENGINE_CLAUDE
                and self.previous is not None
                and self.previous.session == self.session
                and u.cost_usd < float(getattr(self.previous.usage, "cost_usd", 0) or 0)
            ):
                u.cost_usd = 0.0
                u.cost_status = ""
            self.cumulative = u
            if self.provider == ASSISTANT_ENGINE_CLAUDE and usage is not None:
                turn = _parse_token_usage(_usage_wire(u))
                turn.cost_usd = 0.0
                turn.cost_status = ""
                if assistant_usage_reported(turn):
                    self.turn = turn
        if self.provider != ASSISTANT_ENGINE_CODEBUDDY:
            return
        if isinstance(meta, (bytes, bytearray, str)):
            try:
                snapshot = json.loads(meta)
            except Exception:
                return
        else:
            snapshot = meta
        if not isinstance(snapshot, dict):
            return
        total = snapshot.get("total")
        total_usage = total.get("usage") if isinstance(total, dict) else None
        if (
            int(snapshot.get("version", 0) or 0) == 1
            and snapshot.get("scope") == "turn"
            and snapshot.get("kind") == "snapshot"
            and total_usage is not None
        ):
            self.turn = _parse_token_usage(total_usage)

    def save(self, cursor: AssistantUsageCursor) -> None:
        parent = os.path.dirname(self.path) or "."
        fd, tmp_name = tempfile.mkstemp(prefix=f"{self.provider}-usage-", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"version": cursor.version, "session": cursor.session, "usage": _usage_wire(cursor.usage)},
                    handle,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                handle.write("\n")
            os.replace(tmp_name, self.path)
        finally:
            try:
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
            except OSError:
                pass

    def finish(self, messages: Any) -> Any:
        if self.cumulative is not None:
            cursor = AssistantUsageCursor(version=1, session=self.session, usage=self.cumulative)
            try:
                self.save(cursor)
            except Exception:
                return _token_usage()
        elif self.turn is not None or assistant_usage_reported(messages):
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass
            except OSError:
                return _token_usage()
        billed: Any = None
        if self.cumulative is not None and not self.resume:
            billed = self.cumulative
        elif self.cumulative is not None and self.previous is not None and self.previous.session == self.session:
            if self.provider == ASSISTANT_ENGINE_CLAUDE:
                amount, ok = reported_session_cost_delta(self.cumulative, self.previous.usage)
                if ok:
                    delta = _token_usage()
                    delta.cost_usd = amount
                    delta.cost_status = "reported"
                    billed = delta
            else:
                delta, ok = code_buddy_usage_delta(self.cumulative, self.previous.usage)
                if ok:
                    billed = delta
        if self.turn is not None:
            out = _parse_token_usage(_usage_wire(self.turn))
            if billed is not None:
                out.cost_usd = float(getattr(billed, "cost_usd", 0) or 0)
                out.cost_status = str(getattr(billed, "cost_status", "") or "")
            return out
        if billed is not None:
            return billed
        return messages


def new_assistant_session_usage(root: str, session: str, resume: bool, provider: str) -> AssistantSessionUsage:
    return AssistantSessionUsage(root, session, resume, provider)


class AssistantSessionUsageMixin:
    """Usage cursor helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "AssistantSessionUsage",
    "AssistantSessionUsageMixin",
    "AssistantUsageCursor",
    "assistant_usage_reported",
    "code_buddy_usage_delta",
    "new_assistant_session_usage",
    "register_routes",
    "reported_session_cost_delta",
]