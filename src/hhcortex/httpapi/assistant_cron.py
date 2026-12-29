"""Cron parsing helpers used by assistant schedules."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def _cronexpr() -> Any:
    from hhcortex import cronexpr

    return cronexpr


try:
    from hhcortex import cronexpr as _cronexpr_module

    ASSISTANT_CRON_LOCATION = getattr(_cronexpr_module, "LOCATION", UTC)
except Exception:
    ASSISTANT_CRON_LOCATION = UTC


def parse_assistant_cron(expr: str) -> Any:
    return _cronexpr().parse(expr)


def next_assistant_cron(expr: str, after: datetime) -> datetime:
    if after.tzinfo is None:
        after = after.replace(tzinfo=ASSISTANT_CRON_LOCATION or UTC)
    return _cronexpr().next_after(expr, after)


class AssistantCronMixin:
    """Marker mixin for cron helpers."""


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "ASSISTANT_CRON_LOCATION",
    "AssistantCronMixin",
    "next_assistant_cron",
    "parse_assistant_cron",
    "register_routes",
]