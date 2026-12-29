"""Streaming secret redaction across deltas."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class AssistantSecretFragment:
    event: Any = None
    text: str = ""


def _field(obj: Any, name: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _set_field(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def mask_project_secrets(text: str, secrets: list[str] | None) -> str:
    out = text or ""
    for value in secrets or []:
        if value:
            out = out.replace(value, "[redacted]")
    return out


def _mask_project_event(event: Any, secrets: list[str] | None) -> Any:
    out = copy.copy(event)
    for name in ("text", "detail", "input", "output"):
        value = _field(out, name, "")
        if isinstance(value, str):
            _set_field(out, name, mask_project_secrets(value, secrets))
    return out


def assistant_secret_field(event: Any) -> str | None:
    kind = _field(event, "kind", "")
    if kind in ("answer", "thinking", "agentText"):
        return "text"
    if kind == "draftDelta":
        return "detail"
    return None


def _redact_secrets(text: str, user: Any) -> str:
    from .assistant_mcp import redact_assistant_secrets as _redact

    return _redact(text, user)


def _public_event(event: Any, user: Any) -> Any:
    try:
        from .assistant_secret_stream import public_assistant_event as _pub
    except ImportError:
        _pub = None
    if _pub is not None and _pub is not _public_event:
        return _pub(event, user)
    try:
        from .assistant_activity import public_assistant_event as _pub2
    except Exception:
        _pub2 = None
    if _pub2 is not None:
        return _pub2(event, user)
    return copy.copy(event)


def _user_secrets(user: Any) -> list[str]:
    secrets: list[str] = []
    claude_raw = _field(user, "claude_code_api_key", "") or ""
    claude_secret = claude_raw
    try:
        from hhcortex.domain import assistant as domain_assistant

        splitter = getattr(domain_assistant, "split_claude_code_credential", None)
        if splitter is not None:
            claude_secret = splitter(claude_raw)[0]
    except Exception:
        if ":" in claude_raw:
            claude_secret = claude_raw.split(":", 1)[0]
    for value in (
        _field(user, "code_buddy_api_key", ""),
        _field(user, "codex_api_key", ""),
        claude_secret,
        _field(user, "git_token", ""),
    ):
        value = (value or "").strip()
        if value:
            secrets.append(value)
    return secrets


class AssistantSecretStream:
    def __init__(self, project_secrets: Callable[[], list[str]] | None = None) -> None:
        self._lock = threading.Lock()
        self.pending: dict[str, AssistantSecretFragment] = {}
        self.project_secrets = project_secrets

    def scoped_secrets(self) -> list[str]:
        if self.project_secrets is None:
            return []
        try:
            return list(self.project_secrets() or [])
        except Exception:
            return []

    def push(self, event: Any, user: Any) -> list[Any]:
        with self._lock:
            project_secrets = self.scoped_secrets()
            kind = _field(event, "kind", "")
            if kind == "answerReset" or kind == "draftStart":
                for key in list(self.pending):
                    if key.startswith("draftDelta\x00") or (
                        kind == "answerReset" and key.startswith("answer\x00")
                    ):
                        del self.pending[key]
            field = assistant_secret_field(event)
            if field is None:
                return [_public_event(_mask_project_event(event, project_secrets), user)]
            key = f"{kind}\x00{_field(event, 'parent', '')}\x00{_field(event, 'id', '')}"
            if bool(_field(event, "full", False)):
                self.pending.pop(key, None)
                return [_public_event(_mask_project_event(event, project_secrets), user)]
            text = _redact_secrets(self.pending.get(key, AssistantSecretFragment()).text + (_field(event, field, "") or ""), user)
            text = mask_project_secrets(text, project_secrets)
            secrets = [*_user_secrets(user), *project_secrets]
            keep = 0
            for secret in secrets:
                if not secret:
                    continue
                upper = min(len(secret) - 1, len(text))
                for n in range(upper, keep, -1):
                    if text.endswith(secret[:n]):
                        keep = n
                        break
            _set_field(event, field, text[: len(text) - keep])
            if keep > 0:
                self.pending[key] = AssistantSecretFragment(event=copy.copy(event), text=text[len(text) - keep :])
            else:
                self.pending.pop(key, None)
            if _field(event, field, "") == "":
                return []
            return [_public_event(_mask_project_event(event, project_secrets), user)]

    def flush(self, user: Any) -> list[Any]:
        with self._lock:
            keys = sorted(self.pending)
            project_secrets = self.scoped_secrets()
            events: list[Any] = []
            for key in keys:
                fragment = self.pending[key]
                field = assistant_secret_field(fragment.event)
                if field is not None:
                    _set_field(fragment.event, field, fragment.text)
                    events.append(_public_event(_mask_project_event(fragment.event, project_secrets), user))
            self.pending = {}
            return events


def mask_project_event(event: Any, secrets: list[str] | None) -> Any:
    return _mask_project_event(event, secrets)


class AssistantSecretStreamMixin:
    """Secret stream helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AssistantSecretFragment",
    "AssistantSecretStream",
    "AssistantSecretStreamMixin",
    "assistant_secret_field",
    "mask_project_event",
    "mask_project_secrets",
    "register_routes",
]