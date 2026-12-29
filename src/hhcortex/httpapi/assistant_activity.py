"""Assistant activity trace log and reply helpers."""

from __future__ import annotations

import copy
import datetime as dt
import re
import threading
from typing import Any

from . import gin_helpers as gh

ASSISTANT_ACTIVITY_BYTE_LIMIT = 512 << 10


def _as_event(event: Any) -> Any:
    if isinstance(event, dict):
        from hhcortex.domain.models import AssistantActivityEvent

        try:
            return AssistantActivityEvent.from_wire(event)
        except Exception:
            out = AssistantActivityEvent()
            for name in (
                "kind",
                "text",
                "tool",
                "detail",
                "id",
                "failed",
                "full",
                "parent",
                "subagent",
                "role",
                "agent_id",
                "outcome",
                "model",
                "input",
                "output",
            ):
                if name in event:
                    setattr(out, name, event[name])
            if "agentId" in event:
                out.agent_id = event["agentId"]
            return out
    return copy.copy(event)


def _get(event: Any, name: str, default: Any = "") -> Any:
    if isinstance(event, dict):
        return event.get(name, default)
    return getattr(event, name, default)


def _set(event: Any, name: str, value: Any) -> None:
    if isinstance(event, dict):
        event[name] = value
    else:
        setattr(event, name, value)


def _byte_len(text: str) -> int:
    return len((text or "").encode("utf-8"))


def limit_runes(text: str, maximum: int) -> str:
    value = text or ""
    if len(value) <= maximum:
        return value
    return value[:maximum] + "…"


def truncate_runes(text: str, maximum: int) -> str:
    return limit_runes((text or "").strip(), maximum)


def _redact(text: str, user: Any) -> str:
    if not text:
        return text
    mod = None
    try:
        from . import assistant_mcp as mod  # type: ignore[no-redef]
    except Exception:
        mod = None
    if mod is not None:
        fn = getattr(mod, "redact_assistant_secrets", None)
        if callable(fn):
            try:
                return fn(text, user)
            except Exception:
                pass
    out = text
    if user is not None:
        secrets: list[str] = []
        claude_raw = str(getattr(user, "claude_code_api_key", "") or "")
        claude_secret = claude_raw.split(":", 1)[0] if ":" in claude_raw else claude_raw
        for value in (
            getattr(user, "code_buddy_api_key", ""),
            getattr(user, "codex_api_key", ""),
            claude_secret,
            getattr(user, "git_token", ""),
        ):
            value = str(value or "").strip()
            if value:
                secrets.append(value)
        credentials = getattr(user, "agent_cli_credentials", None)
        if isinstance(credentials, dict):
            for credential in credentials.values():
                value = str(getattr(credential, "api_key", "") or "").strip()
                if value:
                    secrets.append(value)
        for secret in sorted(set(secrets), key=len, reverse=True):
            out = out.replace(secret, "[redacted]")
    try:
        from .assistant_native_approval import redact_secret_values

        out = redact_secret_values(out)
    except Exception:
        pass
    return out


def _reply_compact(text: str) -> str:
    return "".join((text or "").split())


def reply_compact(text: str) -> str:
    return _reply_compact(text)


class AssistantActivityLog:
    """Coalesces token deltas while retaining thinking, tool and status order."""

    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.events: list[Any] = []
        self.leading_space = ""
        self.bytes = 0
        self.truncated = False
        self.complete = False

    def add(self, raw_event: Any) -> None:
        event = _as_event(raw_event)
        kind = _get(event, "kind", "")
        if kind == "answerReset":
            with self.mu:
                self._drop_text_locked()
            return
        if kind in ("answer", "text"):
            with self.mu:
                self._append_text_locked(event)
            return
        if kind not in ("thinkingStart", "thinking", "tool", "toolDone", "status", "agentText", "agentModel"):
            return
        with self.mu:
            self.leading_space = ""
            starting = kind == "thinkingStart"
            if starting:
                _set(event, "kind", "thinking")
                _set(event, "id", f"thinking-{len(self.events)}")
                _set(event, "text", "")
            if (
                not starting
                and _get(event, "kind", "") == "thinking"
                and self.events
                and _get(self.events[-1], "kind", "") == "thinking"
                and _get(self.events[-1], "parent", "") == _get(event, "parent", "")
            ):
                last = self.events[-1]
                text = _get(event, "text", "") or ""
                if _get(event, "full", False) and text.strip() in (_get(last, "text", "") or ""):
                    return
                if not self.complete and (
                    len(_get(last, "text", "") or "") + len(text) > 32000
                    or self.bytes + _byte_len(text) > ASSISTANT_ACTIVITY_BYTE_LIMIT
                ):
                    self.truncated = True
                    return
                self._append_activity_text_locked(last, text)
                return
            if _get(event, "kind", "") == "agentText":
                if self.events and not _get(event, "full", False):
                    last = self.events[-1]
                    if (
                        _get(last, "kind", "") == _get(event, "kind", "")
                        and _get(last, "parent", "") == _get(event, "parent", "")
                        and _get(last, "id", "") == _get(event, "id", "")
                        and not _get(last, "full", False)
                    ):
                        text = _get(event, "text", "") or ""
                        if not self.complete and (
                            len(_get(last, "text", "") or "") + len(text) > 32000
                            or self.bytes + _byte_len(text) > ASSISTANT_ACTIVITY_BYTE_LIMIT
                        ):
                            self.truncated = True
                            return
                        self._append_activity_text_locked(last, text)
                        return
                if _get(event, "full", False):
                    for existing in self.events:
                        if (
                            _get(existing, "kind", "") == "agentText"
                            and _get(existing, "parent", "") == _get(event, "parent", "")
                            and _get(existing, "text", "") == _get(event, "text", "")
                        ):
                            return
            if not self.complete:
                _set(event, "input", truncate_runes(_get(event, "input", "") or "", 8000))
                _set(event, "output", truncate_runes(_get(event, "output", "") or "", 8000))
                _set(event, "text", truncate_runes(_get(event, "text", "") or "", 32000))
                _set(event, "detail", truncate_runes(_get(event, "detail", "") or "", 4000))
            if (
                _get(event, "kind", "") == "tool"
                and _get(event, "tool", "") == "workspace_docker_build"
                and _get(event, "id", "") != ""
            ):
                for index in range(len(self.events) - 1, -1, -1):
                    step = self.events[index]
                    if (
                        _get(step, "kind", "") == "tool"
                        and _get(step, "tool", "") == _get(event, "tool", "")
                        and _get(step, "id", "") == _get(event, "id", "")
                    ):
                        detail = _get(event, "detail", "") or ""
                        total = self.bytes - _byte_len(_get(step, "detail", "") or "") + _byte_len(detail)
                        if not self.complete and total > ASSISTANT_ACTIVITY_BYTE_LIMIT:
                            self.truncated = True
                            return
                        self.bytes = total
                        _set(step, "detail", detail)
                        return
            if _get(event, "kind", "") != "agentText":
                _set(event, "full", False)
            size = assistant_activity_detail_bytes(event)
            if not self.complete and self.bytes + size > ASSISTANT_ACTIVITY_BYTE_LIMIT:
                self.truncated = True
                if not assistant_activity_keeps_tool_state(_get(event, "kind", "")):
                    return
                _set(event, "text", "")
                _set(event, "detail", "")
                _set(event, "input", "")
                _set(event, "output", "")
                size = 0
            self.events.append(event)
            self.bytes += size

    def _append_activity_text_locked(self, last: Any, text: str) -> None:
        _set(last, "text", (_get(last, "text", "") or "") + text)
        self.bytes += _byte_len(text)

    def _append_text_locked(self, event: Any) -> None:
        text = _get(event, "text", "") or ""
        if text == "":
            return
        continues = bool(self.events) and _get(self.events[-1], "kind", "") == "text"
        trimmed = text.strip()
        full = bool(_get(event, "full", False))
        if not continues and trimmed == "":
            if not full and (self.complete or len(self.leading_space) + len(text) <= 32000):
                self.leading_space += text
            return
        if not full:
            text = self.leading_space + text
        self.leading_space = ""
        if full and trimmed != "":
            for existing in self.events:
                if _get(existing, "kind", "") == "text" and trimmed in (_get(existing, "text", "") or ""):
                    return
            if continues:
                last = self.events[-1]
                previous = (_get(last, "text", "") or "").strip()
                if previous != "" and (
                    trimmed.startswith(previous)
                    or _reply_compact(trimmed).startswith(_reply_compact(previous))
                ):
                    if not self.complete and (
                        len(text) > 32000
                        or self.bytes - _byte_len(_get(last, "text", "") or "") + _byte_len(text)
                        > ASSISTANT_ACTIVITY_BYTE_LIMIT
                    ):
                        self.truncated = True
                        return
                    self.bytes += _byte_len(text) - _byte_len(_get(last, "text", "") or "")
                    _set(last, "text", text)
                    return
        if continues:
            last = self.events[-1]
            if not self.complete and (
                len(_get(last, "text", "") or "") + len(text) > 32000
                or self.bytes + _byte_len(text) > ASSISTANT_ACTIVITY_BYTE_LIMIT
            ):
                self.truncated = True
                return
            self._append_activity_text_locked(last, text)
            return
        _set(event, "kind", "text")
        _set(event, "full", False)
        _set(event, "tool", "")
        _set(event, "detail", "")
        _set(event, "text", text)
        if not self.complete:
            _set(event, "text", limit_runes(text, 32000))
        if _get(event, "id", "") == "":
            _set(event, "id", f"text-{len(self.events)}")
        size = assistant_activity_detail_bytes(event)
        if not self.complete and self.bytes + size > ASSISTANT_ACTIVITY_BYTE_LIMIT:
            self.truncated = True
            return
        self.events.append(event)
        self.bytes += size

    def _drop_text_locked(self) -> None:
        kept: list[Any] = []
        used = 0
        for event in self.events:
            if _get(event, "kind", "") == "text":
                continue
            kept.append(event)
            used += assistant_activity_detail_bytes(event)
        self.events = kept
        self.bytes = used
        self.leading_space = ""

    def snapshot(self) -> list[Any]:
        with self.mu:
            out = [copy.copy(event) for event in self.events]
            if self.truncated:
                out.append(_new_event(kind="status", text="部分执行记录超过保存上限，已省略。"))
            return out

    def for_user(self, user: Any) -> list[Any]:
        out = self.snapshot()
        return [public_assistant_event(event, user) for event in out]


def _new_event(**fields: Any) -> Any:
    from hhcortex.domain.models import AssistantActivityEvent

    return AssistantActivityEvent(**fields)


def assistant_activity_keeps_tool_state(kind: str) -> bool:
    return kind in ("tool", "toolDone", "agentModel")


def assistant_activity_detail_bytes(event: Any) -> int:
    size = (
        _byte_len(_get(event, "text", "") or "")
        + _byte_len(_get(event, "detail", "") or "")
        + _byte_len(_get(event, "input", "") or "")
        + _byte_len(_get(event, "output", "") or "")
    )
    if not assistant_activity_keeps_tool_state(_get(event, "kind", "")):
        size += (
            _byte_len(_get(event, "kind", "") or "")
            + _byte_len(_get(event, "id", "") or "")
            + _byte_len(_get(event, "parent", "") or "")
        )
    return size


def trim_assistant_reply_text(text: str) -> str:
    value = (text or "").rstrip()
    while True:
        if "\n" not in value:
            return value
        line, rest = value.split("\n", 1)
        if line.strip() != "":
            return value
        value = rest


def reply_richer(primary: str, alternate: str) -> str:
    return alternate if len(alternate) > len(primary) else primary


def reply_paragraphs(text: str) -> list[str]:
    return [part for part in (text or "").split("\n\n") if part.strip() != ""]


def drop_repeated_reply(text: str) -> str:
    parts = reply_paragraphs(text)
    original_count = len(parts)
    while len(parts) >= 2 and _reply_compact(parts[-1]) == _reply_compact(parts[-2]):
        parts = parts[:-1]
    if len(parts) >= 2 and len(parts) % 2 == 0:
        mid = len(parts) // 2
        if _reply_compact("\n\n".join(parts[:mid])) == _reply_compact("\n\n".join(parts[mid:])):
            parts = parts[:mid]
    if len(parts) == original_count and original_count > 0:
        return text
    return "\n\n".join(parts)


def _assistant_cli_notice_text(text: str) -> bool:
    return assistant_cli_notice_text(text)


_CLI_NOTICE_RE = re.compile(r'^Tool "[^"]+" does not exist in the current tool set\.?$')


def assistant_cli_notice_text(text: str) -> bool:
    return _CLI_NOTICE_RE.match((text or "").strip()) is not None


def assistant_visible_reply(final: str, events: list[Any] | None) -> str:
    final = strip_assistant_cli_notices(final or "")
    parts: list[str] = []
    for event in events or []:
        if _get(event, "kind", "") != "text":
            continue
        text = (_get(event, "text", "") or "").strip()
        if text != "" and not assistant_cli_notice_text(text):
            parts.append((_get(event, "text", "") or "").strip("\r\n"))
    joined = "\n\n".join(parts)
    final = trim_assistant_reply_text(final)
    if joined == "":
        return drop_repeated_reply(final)
    compact_joined = _reply_compact(joined)
    compact_final = _reply_compact(final)
    if (
        final == ""
        or compact_final == ""
        or compact_final == compact_joined + compact_joined
        or final in joined
    ):
        return joined
    if compact_final == compact_joined:
        return reply_richer(joined, final)
    if final.startswith(joined) or compact_final.startswith(compact_joined):
        repeated = drop_repeated_reply(final)
        if _reply_compact(repeated) == compact_joined:
            return reply_richer(joined, repeated)
        return repeated
    last = parts[-1]
    if _reply_compact(final) == _reply_compact(last):
        if len(final) > len(last) and joined.endswith(last):
            return joined[: -len(last)] + final
        return joined
    if final.startswith(last):
        suffix = trim_assistant_reply_text(final[len(last) :])
        if suffix == "" or _reply_compact(suffix) == _reply_compact(last):
            return joined
        return drop_repeated_reply(joined + "\n\n" + suffix)
    return drop_repeated_reply(joined + "\n\n" + final)


def strip_assistant_cli_notices(text: str) -> str:
    if "does not exist in the current tool set" not in (text or ""):
        return text
    lines = (text or "").split("\n")
    kept = [line for line in lines if not assistant_cli_notice_text(line)]
    stripped = trim_assistant_reply_text("\n".join(kept))
    if stripped == "":
        return text
    return stripped


def transcript_worth_keeping(text: str, events: list[Any] | None) -> bool:
    if (text or "").strip() != "":
        return True
    for event in events or []:
        kind = _get(event, "kind", "")
        if kind in ("text", "thinking") and (_get(event, "text", "") or "").strip() != "":
            return True
        if kind in ("tool", "toolDone"):
            return True
    return False


def public_assistant_event(event: Any, user: Any) -> Any:
    out = _as_event(event)
    if _get(out, "at", None) is None:
        _set(out, "at", dt.datetime.now(dt.UTC))
    for name in ("text", "detail", "input", "output"):
        _set(out, name, _redact(_get(out, name, "") or "", user))
    return out


def assistant_activity_events_wire(events: list[Any] | None) -> str:
    return gh.go_json_marshal([_wire_event(event) for event in (events or [])])


def _wire_event(event: Any) -> dict[str, Any]:
    to_wire = getattr(event, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if isinstance(event, dict):
        return dict(event)
    return gh._wire_value(event)


def assistant_prompt_messages(messages: list[Any]) -> list[Any]:
    out: list[Any] = []
    for original in messages or []:
        message = copy.copy(original)
        for name in ("activity", "run_ids", "assets", "knowledge_reads"):
            if hasattr(message, name):
                try:
                    setattr(message, name, None if name != "activity" else [])
                except Exception:
                    pass
        if isinstance(message, dict):
            message = dict(message)
            for name in (
                "activity",
                "activityRef",
                "runIds",
                "assets",
                "knowledgeReads",
                "model",
                "usage",
            ):
                message.pop(name, None)
            if message.get("unfinished"):
                try:
                    from .assistant_unfinished import assistant_unfinished_prompt_content

                    message["content"] = assistant_unfinished_prompt_content(original)
                except Exception:
                    pass
                message["unfinished"] = ""
        else:
            for name in (
                "activity",
                "activity_ref",
                "run_ids",
                "assets",
                "knowledge_reads",
                "model",
                "usage",
            ):
                if name == "activity":
                    message.activity = []
                elif name == "activity_ref":
                    message.activity_ref = ""
                elif name == "run_ids":
                    message.run_ids = []
                elif name == "assets":
                    message.assets = []
                elif name == "knowledge_reads":
                    message.knowledge_reads = []
                elif name == "model":
                    message.model = ""
                elif name == "usage":
                    message.usage = None
            if (getattr(message, "unfinished", "") or "") != "":
                try:
                    from .assistant_unfinished import assistant_unfinished_prompt_content

                    message.content = assistant_unfinished_prompt_content(original)
                except Exception:
                    pass
                message.unfinished = ""
        out.append(message)
    return out


class AssistantActivityMixin:
    """Activity helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this module."""


__all__ = [
    "ASSISTANT_ACTIVITY_BYTE_LIMIT",
    "AssistantActivityLog",
    "AssistantActivityMixin",
    "assistant_activity_detail_bytes",
    "assistant_activity_events_wire",
    "assistant_activity_keeps_tool_state",
    "assistant_cli_notice_text",
    "assistant_prompt_messages",
    "assistant_visible_reply",
    "drop_repeated_reply",
    "limit_runes",
    "public_assistant_event",
    "register_routes",
    "reply_compact",
    "reply_paragraphs",
    "reply_richer",
    "strip_assistant_cli_notices",
    "transcript_worth_keeping",
    "trim_assistant_reply_text",
    "truncate_runes",
]