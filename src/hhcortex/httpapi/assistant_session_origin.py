"""Assistant session origin context."""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import Any


@dataclass
class AssistantSessionOrigin:
    source: str = ""
    task_id: str = ""


_ORIGIN: contextvars.ContextVar[AssistantSessionOrigin | None] = contextvars.ContextVar(
    "hhcortex_assistant_session_origin", default=None
)


def with_assistant_session_origin(ctx: Any, source: str, task_id: str) -> Any:
    origin = AssistantSessionOrigin(source=(source or "").strip(), task_id=(task_id or "").strip())
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["assistant_session_origin"] = origin
        return out
    _ORIGIN.set(origin)
    return ctx


def assistant_session_origin_from(ctx: Any = None) -> AssistantSessionOrigin:
    if isinstance(ctx, dict):
        value = ctx.get("assistant_session_origin")
        if isinstance(value, AssistantSessionOrigin):
            return value
        if isinstance(value, dict):
            return AssistantSessionOrigin(
                source=str(value.get("source", "") or ""),
                task_id=str(value.get("task_id", value.get("taskId", "")) or ""),
            )
        return AssistantSessionOrigin()
    return _ORIGIN.get() or AssistantSessionOrigin()


class AssistantSessionOriginMixin:
    """Marker mixin for session origin helpers."""


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "AssistantSessionOrigin",
    "AssistantSessionOriginMixin",
    "assistant_session_origin_from",
    "register_routes",
    "with_assistant_session_origin",
]