"""Agent CLI stream translation helpers."""

from __future__ import annotations

import json
import re
from typing import Any

NATIVE_CONVERSATION_UUID = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def _go_trim_space(text: str) -> str:
    start = 0
    end = len(text)
    while start < end and _is_go_space(text[start]):
        start += 1
    while end > start and _is_go_space(text[end - 1]):
        end -= 1
    return text[start:end]


def _is_go_space(ch: str) -> bool:
    if ch in "\t\n\v\f\r \x85\xa0":
        return True
    if ch in "\x1c\x1d\x1e\x1f":
        return False
    return ch.isspace()


JSON_NULL = object()


def _default_json(value: Any) -> Any:
    if value is JSON_NULL:
        return None
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_default_json,
    )
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def _string_value(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _slice_value(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _int64_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, float):
        return int(value)
    if isinstance(value, int):
        return value
    return 0


def _dict_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first_non_empty(*values: str) -> str:
    for value in values:
        if _go_trim_space(value) != "":
            return _go_trim_space(value)
    return ""


class ClaudeStream:
    """Render the Claude-style stream-json lines shared by LOOP and AI 对话."""

    def __init__(self, parent: str = "") -> None:
        self.session_id = ""
        self.parent = parent
        # Latest finished assistant text, the turn's answer when the CLI
        # reports none of its own.
        self.last_text = ""
        self.block = ""
        self.started: dict[str, bool] = {}
        self.usage: dict[str, int] | None = None
        self.done = False

    def line(self, value: dict[str, Any]) -> str:
        if self.session_id != "":
            value["session_id"] = self.session_id
        if self.parent != "":
            value["parent_tool_use_id"] = self.parent
        return _go_json_marshal(value)

    def init(self, session_id: str, model: str) -> list[str]:
        session_id = _go_trim_space(session_id)
        if session_id != "":
            self.session_id = session_id
        event: dict[str, Any] = {"type": "system", "subtype": "init"}
        if model != "":
            event["model"] = model
        return [self.line(event)]

    def delta(self, key: str, kind: str, text: str) -> list[str]:
        if text == "":
            return []
        out: list[str] = []
        if self.block != key:
            out = list(self.close_block())
            out.append(
                self.line(
                    {
                        "type": "stream_event",
                        "event": {
                            "type": "content_block_start",
                            "content_block": {"type": kind},
                        },
                    }
                )
            )
            self.block = key
        delta: dict[str, Any] = {"type": "text_delta", "text": text}
        if kind == "thinking":
            delta = {"type": "thinking_delta", "thinking": text}
        event: dict[str, Any] = {"type": "content_block_delta", "delta": delta}
        if self.parent != "":
            event["block_id"] = key
        out.append(self.line({"type": "stream_event", "event": event}))
        return out

    def close_block(self) -> list[str]:
        if self.block == "":
            return []
        self.block = ""
        return [self.line({"type": "stream_event", "event": {"type": "content_block_stop"}})]

    def assistant(self, block: dict[str, Any]) -> list[str]:
        return list(self.close_block()) + [
            self.line(
                {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [block]},
                }
            )
        ]

    def text(self, text: str) -> list[str]:
        if _go_trim_space(text) == "":
            return self.close_block()
        self.last_text = text
        return self.assistant({"type": "text", "text": text})

    def thinking(self, text: str) -> list[str]:
        if _go_trim_space(text) == "":
            return self.close_block()
        return self.assistant({"type": "thinking", "thinking": text})

    def tool_use(self, call_id: str, name: str, input_value: Any) -> list[str]:
        if call_id == "" or name == "":
            return []
        if self.started.get(call_id):
            return []
        self.started[call_id] = True
        if input_value is None:
            input_value = {}
        return self.assistant({"type": "tool_use", "id": call_id, "name": name, "input": input_value})

    def tool_result(self, call_id: str, failed: bool, content: str) -> list[str]:
        if call_id == "":
            return []
        return list(self.close_block()) + [
            self.line(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": call_id,
                                "is_error": failed,
                                "content": content,
                            }
                        ],
                    },
                }
            )
        ]

    def subagent_update(self, call_id: str, task_id: str, status: str, summary: str) -> list[str]:
        if task_id == "":
            return []
        event: dict[str, Any] = {"type": "system", "tool_use_id": call_id, "task_id": task_id}
        if status == "running":
            event["subtype"] = "task_started"
            event["is_backgrounded"] = True
        elif status in ("completed", "failed", "stopped", "killed", "cancelled", "canceled", "interrupted"):
            event["subtype"] = "task_notification"
            event["status"] = status
            event["summary"] = summary
        else:
            return []
        return [self.line(event)]

    def add_usage(self, input_tokens: int, output_tokens: int, cache_read: int, cache_write: int, reasoning: int) -> None:
        if self.usage is None:
            self.usage = {}
        self.usage["input_tokens"] = self.usage.get("input_tokens", 0) + input_tokens
        self.usage["output_tokens"] = self.usage.get("output_tokens", 0) + output_tokens
        self.usage["cache_read_input_tokens"] = self.usage.get("cache_read_input_tokens", 0) + cache_read
        self.usage["cache_creation_input_tokens"] = self.usage.get("cache_creation_input_tokens", 0) + cache_write
        self.usage["reasoning_tokens"] = self.usage.get("reasoning_tokens", 0) + reasoning

    def set_usage(self, input_tokens: int, output_tokens: int, cache_read: int, cache_write: int, reasoning: int) -> None:
        self.usage = None
        self.add_usage(input_tokens, output_tokens, cache_read, cache_write, reasoning)

    def result(self, text: str, failed: bool) -> list[str]:
        if self.done:
            return []
        self.done = True
        if _go_trim_space(text) == "" and not failed:
            text = self.last_text
        subtype = "error" if failed else "success"
        event: dict[str, Any] = {
            "type": "result",
            "subtype": subtype,
            "is_error": failed,
            "result": text,
        }
        if self.usage is not None:
            event["usage"] = self.usage
        return list(self.close_block()) + [self.line(event)]

    def finished(self) -> bool:
        return self.done


def new_agent_cli_translator(kind: str):
    """Return the translator from native headless output to ClaudeStream lines."""
    from .agent_cli import (
        AGENT_CLI_ANTIGRAVITY,
        AGENT_CLI_CURSOR,
        AGENT_CLI_DEEP_SEEK,
        AGENT_CLI_KIMI,
        AGENT_CLI_OPEN_CODE,
        AGENT_CLI_PI,
        AGENT_CLI_Z_CODE,
    )
    from .agent_cli_zcode import zcode_stream

    if kind == AGENT_CLI_OPEN_CODE:
        target: Any = OpenCodeStream()
    elif kind == AGENT_CLI_CURSOR:
        target = CursorStream()
    elif kind == AGENT_CLI_ANTIGRAVITY:
        target = AntigravityStream()
    elif kind == AGENT_CLI_KIMI:
        target = KimiStream()
    elif kind == AGENT_CLI_PI:
        target = PiStream()
    elif kind == AGENT_CLI_DEEP_SEEK:
        target = DshStream()
    elif kind == AGENT_CLI_Z_CODE:
        target = zcode_stream()
    else:
        return None
    stream = ClaudeStream()

    def translate(line: str) -> list[str]:
        line = _go_trim_space(line)
        if line == "" or line[0] != "{":
            return []
        try:
            raw = json.loads(line)
        except (ValueError, TypeError):
            return []
        if not isinstance(raw, dict):
            return []
        if raw.get("event") == "hhcortex_subagent_activity":
            frame = raw.get("frame")
            if isinstance(frame, dict):
                return [json_text(frame)]
            return []
        return list(target.translate(stream, raw))

    return translate


def raw_field_value(value: Any) -> Any:
    """Raw JSON field decoded from an outer JSON object."""
    if value is None:
        return JSON_NULL
    return value


def raw_json_value(value: Any) -> Any:
    """Raw JSON field values passed through ``any``."""
    if value is None:
        return JSON_NULL
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return value
        if parsed is None:
            return JSON_NULL
        return parsed
    return value


def json_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return _go_json_marshal(value)


def content_text(value: Any) -> str:
    """Join the text parts of an MCP / chat content value."""
    if isinstance(value, str):
        return value
    parts: list[str] = []
    for item in _slice_value(value):
        if isinstance(item, dict):
            text = _string_value(item.get("text"))
            if text != "":
                parts.append(text)
    if len(parts) == 0 and value is not None:
        return json_text(value)
    return "\n".join(parts)


def error_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("message", "error"):
            text = error_text(value.get(key))
            if text != "":
                return text
        data = value.get("data")
        if isinstance(data, dict):
            text = error_text(data)
            if text != "":
                return text
        name = _string_value(value.get("name"))
        if name != "":
            return name
    return ""


class OpenCodeStream:
    """`opencode run --format json` reports finished parts."""

    def __init__(self) -> None:
        self.started = False
        self.native = False
        self.failure = ""
        self.children: dict[str, ClaudeStream] = {}
        self.pending: dict[str, list[dict[str, Any]]] = {}

    def translate(self, s: ClaudeStream, raw: dict[str, Any]) -> list[str]:
        kind = _string_value(raw.get("type"))
        observed = raw.get("hhcortex_native") is True
        if kind == "hhcortex_opencode_observer" and observed:
            self.native = True
        if self.native and not observed:
            return []
        out: list[str] = []
        session = _string_value(raw.get("sessionID"))
        if not self.started and session != "":
            self.started = True
            out = s.init(session, "")
        if session != "" and s.session_id != "" and session != s.session_id:
            child = self.children.get(session)
            if child is not None:
                return self.part(child, raw)
            if observed:
                self.pending.setdefault(session, []).append(raw)
            return []
        return out + self.part(s, raw)

    def part(self, s: ClaudeStream, raw: dict[str, Any]) -> list[str]:
        out: list[str] = []
        kind = _string_value(raw.get("type"))
        part = _dict_value(raw.get("part"))
        if kind == "reasoning":
            out.extend(s.thinking(_string_value(part.get("text"))))
        elif kind == "text":
            out.extend(s.text(_string_value(part.get("text"))))
        elif kind == "text_delta":
            out.extend(s.delta(_string_value(part.get("id")), "text", _string_value(part.get("text"))))
        elif kind == "reasoning_delta":
            out.extend(s.delta(_string_value(part.get("id")), "thinking", _string_value(part.get("text"))))
        elif kind == "tool_use":
            state = _dict_value(part.get("state"))
            call_id = _string_value(part.get("callID"))
            tool = _string_value(part.get("tool"))
            out.extend(s.tool_use(call_id, tool, state.get("input")))
            if tool == "task":
                metadata = _dict_value(state.get("metadata"))
                child_id = _string_value(metadata.get("sessionId"))
                if child_id != "" and call_id != "":
                    return out + self.subagent(s, call_id, child_id, state)
            status = _string_value(state.get("status"))
            if status == "completed":
                out.extend(s.tool_result(call_id, False, json_text(state.get("output"))))
            elif status == "error":
                out.extend(s.tool_result(call_id, True, json_text(state.get("error"))))
        elif kind == "step_finish":
            if s.parent != "":
                return out
            tokens = _dict_value(part.get("tokens"))
            cache = _dict_value(tokens.get("cache"))
            s.add_usage(
                _int64_value(tokens.get("input")),
                _int64_value(tokens.get("output")),
                _int64_value(cache.get("read")),
                _int64_value(cache.get("write")),
                _int64_value(tokens.get("reasoning")),
            )
            reason = _string_value(part.get("reason"))
            if not self.native and reason != "tool-calls" and reason != "":
                out.extend(s.result("", self.failure != "" and s.last_text == ""))
        elif kind == "result":
            if self.native and s.parent == "":
                out.extend(s.result("", self.failure != "" and s.last_text == ""))
        elif kind == "error":
            if s.parent != "":
                return out
            self.failure = error_text(raw.get("error"))
            if self.failure == "":
                self.failure = "OpenCode 运行失败"
            out.extend(s.result(self.failure, True))
        return out

    def subagent(
        self, s: ClaudeStream, call_id: str, child_id: str, state: dict[str, Any]
    ) -> list[str]:
        child = self.children.get(child_id)
        out: list[str] = []
        if child is None or child.parent != call_id:
            child = ClaudeStream(parent=call_id)
            self.children[child_id] = child
            out.extend(s.subagent_update(call_id, child_id, "running", ""))
            for frame in self.pending.get(child_id, []):
                out.extend(self.part(child, frame))
            self.pending.pop(child_id, None)
        status = _string_value(state.get("status"))
        if status == "completed":
            report = child.last_text
            if report == "":
                report = json_text(state.get("output"))
            out.extend(s.subagent_update(call_id, child_id, "completed", report))
        elif status == "error":
            out.extend(s.subagent_update(call_id, child_id, "failed", json_text(state.get("error"))))
        return out


class CursorStream:
    """`cursor-agent -p --output-format stream-json --stream-partial-output`."""

    def __init__(self) -> None:
        self.segment = 0
        self.partial = ""
        self.thinking = ""
        # A timestamped assistant chunk identical to the text already
        # streamed. cursor-agent also resends that whole buffer before a tool
        # call; the next event decides which it was.
        self.hold = ""
        self.held = False
        self.routes = CursorRouteFilter()

    def flush_text(self, s: ClaudeStream) -> list[str]:
        text = strip_cursor_auto_route(self.partial)
        self.reset_partial()
        return s.text(text)

    def reset_partial(self) -> None:
        self.partial = ""
        self.routes = CursorRouteFilter()
        self.segment += 1

    def release_hold(self, discard: bool) -> str:
        if not self.held:
            return ""
        text = self.hold
        self.hold = ""
        self.held = False
        if discard:
            return ""
        return self.append_partial(text)

    def accept_partial(self, text: str) -> str:
        accumulated = self.partial
        if accumulated != "" and text == accumulated:
            self.hold = text
            self.held = True
            return ""
        return self.append_partial(text)

    def append_partial(self, text: str) -> str:
        self.partial += text
        return self.routes.feed(text)

    def flush_thinking(self, s: ClaudeStream) -> list[str]:
        text = self.thinking
        self.thinking = ""
        if text == "":
            return []
        self.segment += 1
        return s.thinking(text)

    def translate(self, s: ClaudeStream, raw: dict[str, Any]) -> list[str]:
        kind = _string_value(raw.get("type"))
        prelude: list[str] = []
        text = self.release_hold(kind == "tool_call")
        if text != "":
            prelude = s.delta(f"text#{self.segment}", "text", text)
        return prelude + self.translate_event(s, raw)

    def translate_event(self, s: ClaudeStream, raw: dict[str, Any]) -> list[str]:
        kind = _string_value(raw.get("type"))
        if kind == "system":
            if _string_value(raw.get("subtype")) == "init":
                return s.init(_string_value(raw.get("session_id")), _string_value(raw.get("model")))
        elif kind == "thinking":
            if _string_value(raw.get("subtype")) == "delta":
                text = _string_value(raw.get("text"))
                self.thinking += text
                return s.delta(f"thinking#{self.segment}", "thinking", text)
            return self.flush_thinking(s)
        elif kind == "assistant":
            message = _dict_value(raw.get("message"))
            text = content_text(message.get("content"))
            out = self.flush_thinking(s)
            if "timestamp_ms" in raw:
                text = self.accept_partial(text)
                if text != "":
                    return out + s.delta(f"text#{self.segment}", "text", text)
                return out
            self.reset_partial()
            return out + s.text(strip_cursor_auto_route(text))
        elif kind == "tool_call":
            out = self.flush_thinking(s) + self.flush_text(s)
            call_id = _string_value(raw.get("call_id"))
            name, input_value, result = cursor_tool_call(raw)
            out.extend(s.tool_use(call_id, name, input_value))
            if _string_value(raw.get("subtype")) == "completed":
                body_result = result if isinstance(result, dict) else {}
                success = body_result.get("success")
                failure = body_result.get("error")
                if "success" not in body_result and failure is None:
                    failure = body_result.get("rejected")
                if failure is not None:
                    out.extend(s.tool_result(call_id, True, json_text(failure)))
                else:
                    body = success if isinstance(success, dict) else {}
                    if name == "Task":
                        child = _string_value(body.get("agentId"))
                        if child != "":
                            if body.get("isBackground") is True:
                                return out + s.subagent_update(call_id, child, "running", "")
                            return out + s.subagent_update(
                                call_id, child, "completed", cursor_task_report(body)
                            )
                    content = body.get("content")
                    if content is None:
                        content = success
                    out.extend(s.tool_result(call_id, False, content_text(content)))
            return out
        elif kind == "result":
            out = self.flush_thinking(s) + self.flush_text(s)
            usage = _dict_value(raw.get("usage"))
            s.set_usage(
                _int64_value(usage.get("inputTokens")),
                _int64_value(usage.get("outputTokens")),
                _int64_value(usage.get("cacheReadTokens")),
                _int64_value(usage.get("cacheWriteTokens")),
                0,
            )
            failed = raw.get("is_error") is True
            text = strip_cursor_auto_route(_string_value(raw.get("result")))
            if failed and text == "":
                text = error_text(raw.get("error"))
            return out + s.result(text, failed)
        return []


def cursor_tool_call(raw: dict[str, Any]) -> tuple[str, Any, Any]:
    call = _dict_value(raw.get("tool_call"))
    for key, value in call.items():
        if not key.endswith("ToolCall"):
            continue
        body = _dict_value(value)
        args = _dict_value(body.get("args"))
        result = body.get("result")
        if key == "mcpToolCall":
            server = _string_value(args.get("providerIdentifier"))
            if server == "":
                server = _string_value(args.get("serverIdentifier"))
            return "mcp__" + server + "__" + _string_value(args.get("toolName")), args.get("args"), result
        if key == "shellToolCall":
            return "Bash", {"command": args.get("command")}, result
        if key == "taskToolCall":
            kind = args.get("subagentType")
            if isinstance(kind, dict) and len(kind) == 1:
                for name in kind:
                    args["subagent_type"] = name
            return "Task", args, result
        name = key[: -len("ToolCall")]
        if name != "":
            name = name[:1].upper() + name[1:]
        args.pop("toolCallId", None)
        return name, args, result
    return "", None, None


def cursor_task_report(result: dict[str, Any]) -> str:
    steps = _slice_value(result.get("conversationSteps"))
    for item in reversed(steps):
        step = _dict_value(item)
        message = _dict_value(step.get("assistantMessage"))
        text = _string_value(message.get("text"))
        if _go_trim_space(text) != "":
            return text
    return content_text(result.get("content"))


CURSOR_AUTO_ROUTE_PREFIX = "Auto routed to "

# The notice ends the line: either the whole line, or glued on with ">"
# ("回复。> Auto routed to GPT-5.6 Luna"). The model is a few ASCII words
# with a version digit, so prose that mentions the phrase is kept.
CURSOR_AUTO_ROUTE_NOTICE_RE = re.compile(
    r"(?:^|[ \t]*>)[ \t]*Auto routed to ([A-Za-z][A-Za-z0-9.\-]*(?: [A-Za-z0-9][A-Za-z0-9.\-]*){0,4})[ \t]*$"
)
CURSOR_AUTO_ROUTE_MODEL_RE = re.compile(r"^[A-Za-z0-9.\- ]{0,64}$")


def cursor_auto_route_notice(line: str) -> tuple[str, bool]:
    match = CURSOR_AUTO_ROUTE_NOTICE_RE.search(line)
    if match is None:
        return "", False
    model = match.group(1)
    if not any(ch in "0123456789" for ch in model) or model.endswith("."):
        return "", False
    return line[: match.start()], True


def cursor_auto_route_may_start(rest: str, after_marker: bool) -> bool:
    rest = rest.lstrip(" \t")
    if len(rest) <= len(CURSOR_AUTO_ROUTE_PREFIX):
        return CURSOR_AUTO_ROUTE_PREFIX.startswith(rest) and (after_marker or rest != "")
    return rest.startswith(CURSOR_AUTO_ROUTE_PREFIX) and (
        CURSOR_AUTO_ROUTE_MODEL_RE.fullmatch(rest[len(CURSOR_AUTO_ROUTE_PREFIX) :]) is not None
    )


class CursorRouteFilter:
    """Drops Cursor Auto's routing notice from streaming assistant text."""

    def __init__(self) -> None:
        self.line = ""
        self.shown = 0
        self.open = False
        self.any = False
        self.last = ""
        self.anchor = ""
        self.pending = False
        self.blanks: list[str] | None = None

    def feed(self, text: str) -> str:
        out: list[str] = []
        while True:
            index = text.find("\n")
            if index < 0:
                break
            self.line += text[:index]
            text = text[index + 1 :]
            self.end_line(out)
        self.line += text
        safe = self.safe()
        if safe > self.shown:
            self.start_line(out)
            out.append(self.line[self.shown : safe])
            self.shown = safe
            self.pending = False
        return "".join(out)

    def finish(self) -> str:
        out: list[str] = []
        self.end_line(out)
        return "".join(out)

    def safe(self) -> int:
        line = self.line
        if self.pending and not self.open:
            trimmed = _go_trim_space(line)
            if trimmed == "" or (self.anchor != "" and self.anchor.startswith(trimmed)):
                return 0
        if not self.open and cursor_auto_route_may_start(line, False):
            return 0
        limit = len(line.rstrip(" \t"))
        for index in range(self.shown, limit):
            if line[index] == ">" and cursor_auto_route_may_start(line[index + 1 :], True):
                return min(limit, len(line[:index].rstrip(" \t")))
        return limit

    def start_line(self, out: list[str]) -> None:
        if self.open:
            return
        for blank in self.blanks or []:
            self.newline(out)
            out.append(blank)
        self.blanks = None
        self.newline(out)
        self.open = True

    def newline(self, out: list[str]) -> None:
        if self.any:
            out.append("\n")
        self.any = True

    def end_line(self, out: list[str]) -> None:
        line = self.line
        shown = self.shown
        try:
            before, ok = cursor_auto_route_notice(line)
            if ok:
                trimmed = _go_trim_space(before)
                if trimmed != "":
                    self.start_line(out)
                    out.append(before[shown:])
                    self.last = trimmed
                self.anchor, self.pending, self.blanks = self.last, True, None
                return
            trimmed = _go_trim_space(line)
            if self.pending and not self.open:
                if trimmed == "":
                    if self.blanks is None:
                        self.blanks = []
                    self.blanks.append(line)
                    return
                self.pending = False
                if self.anchor != "" and trimmed == self.anchor:
                    self.blanks = None
                    return
            self.pending = False
            self.start_line(out)
            out.append(line[shown:])
            if trimmed != "":
                self.last = trimmed
        finally:
            self.line = ""
            self.shown = 0
            self.open = False


def strip_cursor_auto_route(text: str) -> str:
    if CURSOR_AUTO_ROUTE_PREFIX not in text:
        return text
    route_filter = CursorRouteFilter()
    return route_filter.feed(text) + route_filter.finish()


class AntigravityStream:
    """`agy -p --output-format stream-json`."""

    def __init__(self) -> None:
        self.text = ""
        self.failure = ""

    def translate(self, s: ClaudeStream, raw: dict[str, Any]) -> list[str]:
        event = _string_value(raw.get("event"))
        if event == "init":
            init = _dict_value(raw.get("init"))
            return s.init(_string_value(raw.get("conversation_id")), _string_value(init.get("model")))
        if event == "step_update":
            step = _dict_value(raw.get("step_update"))
            return self.translate_step(s, step)
        if event == "hhcortex_subagent_outcome":
            return s.subagent_update(
                _string_value(raw.get("call_id")),
                _string_value(raw.get("task_id")),
                _string_value(raw.get("status")),
                _string_value(raw.get("summary")),
            )
        if event == "result":
            result = _dict_value(raw.get("result"))
            failed = _string_value(result.get("status")) != "SUCCESS"
            text = _string_value(result.get("response"))
            if failed:
                text = error_text(result.get("error"))
                if text == "":
                    text = self.failure
                if text == "":
                    text = "Antigravity 运行失败"
            usage = result.get("usage")
            if isinstance(usage, dict):
                s.set_usage(
                    _int64_value(usage.get("input_tokens")),
                    _int64_value(usage.get("output_tokens")),
                    _int64_value(usage.get("cache_read_tokens")),
                    0,
                    _int64_value(usage.get("thinking_tokens")),
                )
            return s.result(text, failed)
        return []

    def translate_step(self, s: ClaudeStream, step: dict[str, Any]) -> list[str]:
        index = _int64_value(step.get("step_index"))
        done = _string_value(step.get("state")) == "DONE"
        step_type = _string_value(step.get("step_type"))
        if step_type == "agent_response":
            return self.response_step(s, step, index, done)
        if step_type == "tool":
            return antigravity_tool_step(s, step, index, done)
        if step_type == "subagent":
            from .agent_cli_antigravity_subagents import antigravity_subagents

            return antigravity_subagents(s, step, index)
        if step_type == "error_message":
            text = error_text(step.get("error"))
            if text != "":
                self.failure = text
        return []

    def response_step(self, s: ClaudeStream, step: dict[str, Any], index: int, done: bool) -> list[str]:
        delta = _string_value(step.get("text_delta"))
        self.text += delta
        out = s.delta(f"text#{index}", "text", delta)
        if done:
            usage = step.get("usage")
            if isinstance(usage, dict):
                s.add_usage(
                    _int64_value(usage.get("input_tokens")),
                    _int64_value(usage.get("output_tokens")),
                    _int64_value(usage.get("cache_read_tokens")),
                    0,
                    _int64_value(usage.get("thinking_tokens")),
                )
            out = out + s.text(self.text)
            self.text = ""
        return out


def antigravity_tool_step(s: ClaudeStream, step: dict[str, Any], index: int, done: bool) -> list[str]:
    info = _dict_value(step.get("tool_info"))
    call_id = f"{_string_value(step.get('conversation_id'))}#{index}"
    name = _string_value(info.get("name"))
    input_value = info.get("parameters")
    if isinstance(input_value, dict) and name == "call_mcp_tool":
        name = "mcp__" + _string_value(input_value.get("ServerName")) + "__" + _string_value(
            input_value.get("ToolName")
        )
        input_value = input_value.get("Arguments")
    out = s.tool_use(call_id, name, input_value)
    if done:
        failure = error_text(info.get("error"))
        if failure != "":
            out = out + s.tool_result(call_id, True, failure)
        else:
            out = out + s.tool_result(call_id, False, json_text(info.get("output")))
    return out


class KimiStream:
    """`kimi -p --output-format stream-json` prints whole messages."""

    def __init__(self) -> None:
        self.started = False
        self.agent_calls: dict[str, bool] = {}

    def translate(self, s: ClaudeStream, raw: dict[str, Any]) -> list[str]:
        out: list[str] = []
        if not self.started:
            self.started = True
            out = s.init("", "")
        role = _string_value(raw.get("role"))
        if role == "assistant":
            content = raw.get("content")
            if isinstance(content, str):
                out.extend(s.text(content))
            for item in _slice_value(content):
                part = _dict_value(item)
                part_type = _string_value(part.get("type"))
                if part_type == "text":
                    out.extend(s.text(_string_value(part.get("text"))))
                elif part_type in ("think", "thinking"):
                    text = _string_value(part.get("think"))
                    if text == "":
                        text = _string_value(part.get("thinking"))
                    out.extend(s.thinking(text))
            for item in _slice_value(raw.get("tool_calls")):
                call = _dict_value(item)
                function = _dict_value(call.get("function"))
                input_value: Any = {}
                arguments = _string_value(function.get("arguments"))
                if arguments != "":
                    try:
                        input_value = json.loads(arguments)
                    except (ValueError, TypeError):
                        pass
                call_id = _string_value(call.get("id"))
                name = _string_value(function.get("name"))
                if name == "Agent":
                    self.agent_calls[call_id] = True
                out.extend(s.tool_use(call_id, name, input_value))
        elif role == "tool":
            call_id = _string_value(raw.get("tool_call_id"))
            content = content_text(raw.get("content"))
            failed = raw.get("is_error") is True
            if self.agent_calls.get(call_id):
                self.agent_calls.pop(call_id, None)
                task, status, summary = kimi_agent_outcome(content)
                if task != "":
                    return out + s.subagent_update(call_id, task, status, summary)
                failed = failed or content.startswith("subagent error:")
            out.extend(s.tool_result(call_id, failed, content))
        elif role == "meta":
            if _string_value(raw.get("type")) == "session.resume_hint":
                s.session_id = _string_value(raw.get("session_id"))
                out.extend(s.init(s.session_id, ""))
                out.extend(s.result("", False))
        return out


def kimi_agent_outcome(content: str) -> tuple[str, str, str]:
    """Kimi wraps Agent output in a native status header, followed by the report."""
    if not content.startswith("agent_id: ") and not content.startswith("task_id: "):
        return "", "", ""
    header, _, report = content.partition("\n\n")
    fields: dict[str, str] = {}
    for line in header.split("\n"):
        key, sep, value = line.partition(": ")
        if sep:
            fields[key] = _go_trim_space(value)
    task_id = _first_non_empty(fields.get("task_id", ""), fields.get("agent_id", ""))
    status = fields.get("status", "")
    if status == "failed":
        stop_reason = fields.get("stop_reason", "")
        if stop_reason in ("cancelled", "stopped"):
            status = stop_reason
    if status in ("running", "completed", "failed", "cancelled", "stopped"):
        if status == "running" and fields.get("task_id", "") == "":
            return "", "", ""
    else:
        return "", "", ""
    summary = report.removeprefix("[summary]\n").partition("\nresume_hint:")[0]
    return task_id, status, _go_trim_space(summary)


class PiStream:
    """`pi --mode json` streams deltas per content index and reports messages."""

    def __init__(self) -> None:
        self.turn = 0
        self.failure = ""

    def translate(self, s: ClaudeStream, raw: dict[str, Any]) -> list[str]:
        kind = _string_value(raw.get("type"))
        if kind == "session":
            return s.init(_string_value(raw.get("id")), "")
        if kind == "turn_start":
            self.turn += 1
            return []
        if kind == "message_update":
            event = _dict_value(raw.get("assistantMessageEvent"))
            key = f"{self.turn}#{_int64_value(event.get('contentIndex'))}"
            event_type = _string_value(event.get("type"))
            if event_type == "text_delta":
                return s.delta(key, "text", _string_value(event.get("delta")))
            if event_type == "thinking_delta":
                return s.delta(key, "thinking", _string_value(event.get("delta")))
            return []
        if kind == "message_end":
            message = _dict_value(raw.get("message"))
            if _string_value(message.get("role")) != "assistant":
                return []
            usage = _dict_value(message.get("usage"))
            s.add_usage(
                _int64_value(usage.get("input")),
                _int64_value(usage.get("output")),
                _int64_value(usage.get("cacheRead")),
                _int64_value(usage.get("cacheWrite")),
                _int64_value(usage.get("reasoning")),
            )
            if _string_value(message.get("stopReason")) == "error":
                self.failure = _string_value(message.get("errorMessage"))
            out: list[str] = []
            for item in _slice_value(message.get("content")):
                part = _dict_value(item)
                part_type = _string_value(part.get("type"))
                if part_type == "text":
                    out.extend(s.text(_string_value(part.get("text"))))
                elif part_type == "thinking":
                    out.extend(s.thinking(_string_value(part.get("thinking"))))
                elif part_type == "toolCall":
                    out.extend(
                        s.tool_use(
                            _string_value(part.get("id")),
                            _string_value(part.get("name")),
                            part.get("arguments"),
                        )
                    )
            return out + s.close_block()
        if kind == "tool_execution_start":
            # Top-level calls are reported from the assistant message; nested
            # ones (MCP tools called from codemode) only appear here.
            if _string_value(raw.get("parentToolCallId")) == "":
                return []
            return s.tool_use(
                _string_value(raw.get("toolCallId")),
                _string_value(raw.get("toolName")),
                raw.get("args"),
            )
        if kind == "tool_execution_end":
            result = _dict_value(raw.get("result"))
            failed = raw.get("isError") is True
            return s.tool_result(_string_value(raw.get("toolCallId")), failed, content_text(result.get("content")))
        if kind == "agent_end":
            if self.failure != "" and s.last_text == "":
                return s.result(self.failure, True)
            return s.result("", False)
        return []


class DshStream:
    """`dsh --json` run events.

    dsh caps every event string at 8 KiB and flags the event `truncated`; only
    the terminal `final` carries the whole answer. A truncated text is held
    back so `final` can replace it instead of being appended to it.
    """

    def __init__(self) -> None:
        self.failure = ""
        self.truncated_text = ""
        self.subagent_calls: dict[str, bool] = {}
        self.children: dict[str, ClaudeStream] = {}
        self.pending: dict[str, list[dict[str, Any]]] = {}

    def translate(self, s: ClaudeStream, raw: dict[str, Any]) -> list[str]:
        kind = _string_value(raw.get("type"))
        if kind == "thinking_delta" and (
            s.finished()
            or s.session_id == ""
            or _string_value(raw.get("sessionId")) != s.session_id
            or _string_value(raw.get("block")) == ""
        ):
            return []
        out: list[str] = []
        if self.truncated_text != "" and kind in (
            "thinking_delta",
            "thinking",
            "text",
            "tool_call",
            "tool_result",
        ):
            out = s.text(self.truncated_text)
            self.truncated_text = ""
        if kind == "session":
            return out + s.init(_string_value(raw.get("sessionId")), "")
        if kind == "thinking_delta":
            return out + s.delta(_string_value(raw.get("block")), "thinking", _string_value(raw.get("text")))
        if kind == "thinking":
            return out + s.thinking(_string_value(raw.get("text")))
        if kind == "text":
            if raw.get("truncated") is True:
                self.truncated_text = _string_value(raw.get("text"))
                return out
            return out + s.text(_string_value(raw.get("text")))
        if kind == "tool_call":
            call_id = _string_value(raw.get("callId"))
            name = _string_value(raw.get("tool"))
            input_value = raw.get("input")
            if name == "subagent":
                self.subagent_calls[call_id] = True
                name = "Agent"
                if isinstance(input_value, dict):
                    input_value["subagent_type"] = input_value.get("agentPreset")
            return out + s.tool_use(call_id, name, input_value)
        if kind == "tool_result":
            call_id = _string_value(raw.get("callId"))
            failed = _string_value(raw.get("status")) != "completed"
            result = json_text(raw.get("result"))
            if self.subagent_calls.get(call_id):
                self.subagent_calls.pop(call_id, None)
                if result.startswith("started subagent ") and not failed:
                    task_id = _go_trim_space(result[len("started subagent ") :])
                    self.children[task_id] = ClaudeStream(parent=call_id)
                    out.extend(s.subagent_update(call_id, task_id, "running", ""))
                    for frame in self.pending.get(task_id, []):
                        out.extend(self.subagent_event(s, task_id, frame))
                    self.pending.pop(task_id, None)
                    return out
            return out + s.tool_result(call_id, failed, result)
        if kind in ("hhcortex_subagent_activity", "hhcortex_subagent_end"):
            task_id = _string_value(raw.get("taskId"))
            if task_id != "":
                if self.children.get(task_id) is not None:
                    return out + self.subagent_event(s, task_id, raw)
                self.pending.setdefault(task_id, []).append(raw)
            return out
        if kind == "status":
            if _string_value(raw.get("phase")) == "step_end":
                usage = _dict_value(raw.get("usage"))
                s.add_usage(
                    _int64_value(usage.get("inputTokens")),
                    _int64_value(usage.get("outputTokens")),
                    _int64_value(usage.get("cacheReadTokens")),
                    _int64_value(usage.get("cacheWriteTokens")),
                    _int64_value(usage.get("reasoningTokens")),
                )
            return out
        if kind == "error":
            self.failure = error_text(raw)
            return out
        if kind == "final":
            session = _string_value(raw.get("sessionId"))
            if session != "":
                s.session_id = session
            reason = _dict_value(raw.get("reason"))
            failed = _string_value(reason.get("kind")) != "completed"
            text = _string_value(raw.get("text"))
            held = self.truncated_text
            if held != "":
                self.truncated_text = ""
                if text.startswith(held):
                    held = text
                out = out + s.text(held)
            if failed and text == "":
                text = self.failure
                if text == "":
                    text = "DeepSeek Harness 运行结束：" + _string_value(reason.get("kind"))
            return out + s.result(text, failed)
        return out

    def subagent_event(self, main: ClaudeStream, task_id: str, frame: dict[str, Any]) -> list[str]:
        child = self.children.get(task_id)
        if child is None:
            return []
        if frame.get("type") == "hhcortex_subagent_end":
            self.children.pop(task_id, None)
            status = "failed"
            reason = frame.get("reason")
            if reason == "completed":
                status = "completed"
            elif reason == "aborted":
                status = "cancelled"
            return main.subagent_update(child.parent, task_id, status, _string_value(frame.get("summary")))
        event = _dict_value(frame.get("event"))
        text = _string_value(event.get("text"))
        block = _string_value(event.get("block"))
        event_type = event.get("type")
        if event_type == "text_delta":
            return child.delta(block, "text", text)
        if event_type == "thinking_delta":
            return child.delta(block, "thinking", text)
        if event_type == "text":
            return child.text(text)
        if event_type == "thinking":
            return child.thinking(text)
        if event_type == "tool_call":
            return child.tool_use(_string_value(event.get("callId")), _string_value(event.get("tool")), event.get("input"))
        if event_type == "tool_result":
            return child.tool_result(_string_value(event.get("callId")), event.get("failed") is True, "")
        return []