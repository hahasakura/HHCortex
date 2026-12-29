"""Shared helpers for the evolution package.

Rounding, UTC time handling, compact JSON marshalling and signal kinds.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any

SignalNodeFailed = "node_failed"
SignalRework = "rework"
SignalEvalLow = "eval_low"
SignalUserFeedback = "user_feedback"
SignalSOPDetection = "sop_detection"
SignalSOPPreference = "sop_preference"

_GO_JSON_ESCAPES = (
    ("<", "\\u003c"),
    (">", "\\u003e"),
    ("&", "\\u0026"),
    ("\u2028", "\\u2028"),
    ("\u2029", "\\u2029"),
)


def go_round(value: float) -> float:
    """Round half away from zero."""
    if value >= 0:
        return float(math.floor(value + 0.5))
    return float(math.ceil(value - 0.5))


def round1(value: float) -> float:
    return go_round(value * 10) / 10


def round2(value: float) -> float:
    return go_round(value * 100) / 100


def round4(value: float) -> float:
    return go_round(value * 10000) / 10000


def pct(rate: float) -> str:
    return f"{rate * 100:.0f}%"


def utc_now() -> dt.datetime:
    """Current UTC time as a naive datetime (matching model storage)."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def as_utc(value: dt.datetime | None) -> dt.datetime | None:
    """Normalize a datetime to naive UTC (None stays None)."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def truncate_day(value: dt.datetime) -> dt.datetime:
    value = as_utc(value) or value
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def duration_ms(delta: dt.timedelta) -> int:
    """Whole milliseconds truncating toward zero like time.Duration.Milliseconds."""
    total = delta.days * 86400 + delta.seconds
    return total * 1000 + int(delta.microseconds / 1000)


def go_json_marshal(value: Any) -> str:
    """Compact JSON encoding that keeps UTF-8 and escapes HTML characters."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    for char, escape in _GO_JSON_ESCAPES:
        text = text.replace(char, escape)
    return text


def extract_json_object(raw: str) -> str:
    raw = raw.strip()
    if raw == "":
        return ""
    if raw.startswith("```"):
        for prefix in ("```json", "```JSON", "```"):
            if raw.startswith(prefix):
                raw = raw[len(prefix) :]
                break
        idx = raw.rfind("```")
        if idx >= 0:
            raw = raw[:idx]
        raw = raw.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return ""
    return raw[start : end + 1]


def first_text(*values: str | None) -> str:
    for value in values:
        if value is not None and value.strip() != "":
            return value.strip()
    return ""