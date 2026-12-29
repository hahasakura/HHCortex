"""Assistant stream-json line parsing and display helpers."""

from __future__ import annotations

import json
import os
import re
from typing import Any

ASSISTANT_SESSION_TOOL_PREFIX = "mcp__agentflow_session__"
_MAIN_BOT_BROWSER_PREFIX = "workbench_browser_"
_CLI_NOTICE_RE = re.compile(r'^Tool "[^"]+" does not exist in the current tool set\.?$')
_AGENT_ID_RE = re.compile(r"Agent ID:\s*(agent-[A-Za-z0-9-]+)")
_AGENT_TRAILER_RE = re.compile(r"(?m)^\s*\[?\s*(Agent ID|agentId)\s*:.*$")


def _event(**fields: Any) -> Any:
    from hhcortex.domain.models import AssistantActivityEvent

    return AssistantActivityEvent(**fields)


def _get(obj: Any, name: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _set(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def _truncate_runes(text: str, maximum: int) -> str:
    value = (text or "").strip()
    if len(value) <= maximum:
        return value
    return value[:maximum] + "…"


def _limit_runes(text: str, maximum: int) -> str:
    if len(text) <= maximum:
        return text
    return text[:maximum] + "…"


class AssistantStreamFilter:
    def __init__(self) -> None:
        self.in_reply = False
        self.last_status = ""
        self.last_tool = ""
        self.last_detail = ""
        self.seen_tools: dict[str, str] = {}
        self.agent_models: dict[str, str] = {}
        self.answer = ""
        self.thinking = ""

    def accept(self, ev: Any) -> bool:
        kind = _get(ev, "kind", "")
        if kind == "draftStart":
            self.in_reply = True
            return True
        if kind == "draftDelta":
            return self.in_reply and _get(ev, "detail", "") != ""
        if kind == "status":
            text = _get(ev, "text", "")
            if text == "" or text == self.last_status:
                return False
            self.last_status = text
            return True
        if kind == "answer":
            self.answer, ok = append_stream_text_values(self.answer, ev)
            return ok
        if kind == "tool":
            self.in_reply = False
            return self.accept_tool(ev)
        if kind == "thinkingStart":
            self.in_reply = False
            return True
        if kind == "toolDone":
            return _get(ev, "id", "") != ""
        if kind == "thinking":
            self.thinking, ok = append_stream_text_values(self.thinking, ev)
            return ok
        if kind == "agentModel":
            parent = _get(ev, "parent", "")
            model = _get(ev, "model", "")
            if parent == "" or model == "" or self.agent_models.get(parent) == model:
                return False
            self.agent_models[parent] = model
            return True
        return _get(ev, "text", "") != "" or _get(ev, "tool", "") != ""

    def accept_tool(self, ev: Any) -> bool:
        if assistant_protocol_tool(_get(ev, "tool", "")):
            return False
        event_id = _get(ev, "id", "")
        if event_id != "":
            seen = "\x00".join(
                str(_get(ev, name, "") or "")
                for name in ("detail", "subagent", "input", "agent_id", "model")
            )
            if event_id in self.seen_tools:
                previous = self.seen_tools[event_id]
                if seen == previous or (
                    _get(ev, "detail", "") == ""
                    and _get(ev, "subagent", "") == ""
                    and _get(ev, "input", "") == ""
                    and _get(ev, "model", "") == ""
                ):
                    return False
            self.seen_tools[event_id] = seen
            self.last_tool = _get(ev, "tool", "")
            self.last_detail = _get(ev, "detail", "")
            return True
        tool = _get(ev, "tool", "")
        if tool == "":
            return False
        if tool == self.last_tool and _get(ev, "detail", "") == self.last_detail:
            return False
        self.last_tool = tool
        self.last_detail = _get(ev, "detail", "")
        return True


def append_stream_text(acc: str, ev: Any) -> tuple[str, bool]:
    return append_stream_text_values(acc, ev)


def append_stream_text_values(acc: str, ev: Any) -> tuple[str, bool]:
    text = _get(ev, "text", "")
    if text == "":
        return acc, False
    if _get(ev, "full", False) and acc != "" and text.strip() in acc:
        return acc, False
    return acc + text, True


def assistant_session_tool_name(name: str) -> str:
    value = (name or "").strip()
    if value.startswith(ASSISTANT_SESSION_TOOL_PREFIX):
        return value[len(ASSISTANT_SESSION_TOOL_PREFIX) :]
    return value


def assistant_protocol_tool(name: str) -> bool:
    return assistant_session_tool_name(name) in ("submit_assistant_reply", "submit_clarification")


def assistant_stream_events(line: str) -> list[Any]:
    return assistant_stream_events_with_tasks(line, None)


def assistant_stream_events_with_tasks(line: str, tasks: Any) -> list[Any]:
    events = assistant_line_events_with_tasks(line, tasks)
    if events:
        try:
            origin = json.loads((line or "").strip())
        except Exception:
            origin = None
        if isinstance(origin, dict):
            parent = str(origin.get("parent_tool_use_id") or "").strip()
            if parent:
                for event in events:
                    _set(event, "parent", parent)
    return events


def assistant_line_events(line: str) -> list[Any]:
    return assistant_line_events_with_tasks(line, None)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def assistant_line_events_with_tasks(line: str, tasks: Any) -> list[Any]:
    line = (line or "").strip()
    if line == "" or not line.startswith("{"):
        return []
    try:
        evt = json.loads(line)
    except Exception:
        return []
    if not isinstance(evt, dict):
        return []
    parent_tool_use_id = str(evt.get("parent_tool_use_id") or "")
    sub_agent = parent_tool_use_id.strip() != ""
    evt_type = str(evt.get("type") or "")
    message = _as_dict(evt.get("message"))
    event = _as_dict(evt.get("event"))
    if evt_type == "assistant":
        out: list[Any] = []
        model = str(message.get("model") or "").strip()
        if sub_agent and model != "" and not assistant_placeholder_model(model):
            out.append(_event(kind="agentModel", model=_truncate_runes(model, 128)))
        cli_error_text = not sub_agent and (
            assistant_placeholder_model(str(message.get("model") or "").strip())
            or assistant_json_error_set(evt.get("error"))
        )
        for block in message.get("content") or []:
            block = _as_dict(block)
            block_type = str(block.get("type") or "")
            if block_type == "thinking":
                text = str(block.get("thinking") or "").strip()
                if text != "":
                    out.append(_event(kind="thinking", text=text, full=True))
            elif block_type == "text":
                raw_text = str(block.get("text") or "")
                text = raw_text.strip()
                if (
                    text == ""
                    or cli_error_text
                    or (not sub_agent and text.startswith("{"))
                    or assistant_cli_notice_text(text)
                ):
                    continue
                if sub_agent:
                    out.append(_event(kind="agentText", text=text, full=True))
                else:
                    out.append(_event(kind="answer", text=raw_text, full=True))
            elif block_type == "tool_use":
                tool_event, ok = assistant_tool_stream_event(
                    str(block.get("id") or ""),
                    str(block.get("name") or ""),
                    block.get("input"),
                )
                if ok:
                    if tasks is not None:
                        try:
                            tasks.start(tool_event, parent_tool_use_id)
                        except Exception:
                            pass
                    out.append(tool_event)
        return out
    if evt_type == "stream_event":
        event_type = str(event.get("type") or "")
        content_block = _as_dict(event.get("content_block"))
        if event_type == "content_block_start":
            cb_type = str(content_block.get("type") or "")
            if cb_type == "tool_use":
                if assistant_session_tool_name(str(content_block.get("name") or "")) == "submit_assistant_reply":
                    if sub_agent:
                        return []
                    return [
                        _event(
                            kind="draftStart",
                            id=str(content_block.get("id") or "").strip(),
                        )
                    ]
                tool_event, ok = assistant_tool_stream_event(
                    str(content_block.get("id") or ""),
                    str(content_block.get("name") or ""),
                    content_block.get("input"),
                )
                if ok:
                    if tasks is not None:
                        try:
                            tasks.start(tool_event, parent_tool_use_id)
                        except Exception:
                            pass
                    return [tool_event]
            elif cb_type == "thinking":
                return [_event(kind="thinkingStart")]
        delta = _as_dict(event.get("delta"))
        delta_type = str(delta.get("type") or "")
        if delta_type == "thinking_delta":
            if str(delta.get("thinking") or "") != "":
                return [_event(kind="thinking", text=str(delta.get("thinking") or ""))]
        elif delta_type == "input_json_delta":
            if str(delta.get("partial_json") or "") != "" and not sub_agent:
                return [
                    _event(kind="draftDelta", detail=str(delta.get("partial_json") or ""))
                ]
        elif delta_type == "text_delta":
            text = str(delta.get("text") or "")
            if text != "":
                if sub_agent:
                    return [
                        _event(
                            kind="agentText",
                            id=str(event.get("block_id") or ""),
                            text=text,
                        )
                    ]
                return [_event(kind="answer", text=text)]
        return []
    if evt_type == "user":
        out = []
        content = message.get("content") or []
        metadata = evt.get("tool_use_result") if len(content) == 1 else None
        for block in content:
            block = _as_dict(block)
            if str(block.get("type") or "") == "tool_result":
                tool_use_id = str(block.get("tool_use_id") or "").strip()
                if tool_use_id != "":
                    done = _event(
                        kind="toolDone",
                        id=tool_use_id,
                        failed=bool(block.get("is_error", False)),
                    )
                    report = assistant_result_text(block.get("content"))
                    match = _AGENT_ID_RE.search(report or "")
                    if match:
                        done.agent_id = match.group(1)
                        done.output = assistant_agent_report(report)
                    if tasks is not None:
                        try:
                            done, ok = tasks.result(done, report, metadata)
                        except Exception:
                            ok = True
                    else:
                        ok = True
                    if ok:
                        out.append(done)
        return out
    if evt_type == "system":
        subtype = str(evt.get("subtype") or "")
        if subtype in ("task_started", "task_updated", "task_notification", "task_progress"):
            if tasks is not None:
                try:
                    event_obj, ok = tasks.notification(evt)
                except Exception:
                    return []
                if ok:
                    return [event_obj]
            return []
        return [_event(kind="status", text="已连接模型，开始思考…")]
    return []


def assistant_cli_notice_text(text: str) -> bool:
    return _CLI_NOTICE_RE.match((text or "").strip()) is not None


def assistant_dispatch_tool(name: str) -> bool:
    return (name or "").lower() in ("agent", "task")


def assistant_tool_stream_event(event_id: str, name: str, input_value: Any) -> tuple[Any, bool]:
    name = assistant_session_tool_name(name)
    if name == "" or assistant_protocol_tool(name):
        return _event(), False
    tool, detail = assistant_tool_display(name, input_value)
    if tool == "" or assistant_protocol_tool(tool):
        return _event(), False
    text = "正在调用 " + tool
    if detail != "":
        text += " · " + detail
    event = _event(
        kind="tool",
        tool=tool,
        detail=detail,
        text=text,
        id=(event_id or "").strip(),
    )
    if assistant_dispatch_tool(name):
        dispatch = _parse_input_obj(input_value)
        event.subagent = str(dispatch.get("subagent_type") or "").strip()
        event.input = str(dispatch.get("prompt") or "").strip()
        event.model = assistant_dispatch_model(str(dispatch.get("model") or ""))
        resume = str(dispatch.get("resume") or "").strip()
        match = _AGENT_ID_RE.search("Agent ID: " + resume)
        if match:
            event.agent_id = match.group(1)
    return event, True


def assistant_placeholder_model(model: str) -> bool:
    return (model or "").startswith("<") and (model or "").endswith(">")


def assistant_json_error_set(raw: Any) -> bool:
    if raw is None:
        return False
    if isinstance(raw, (dict, list)):
        return len(raw) > 0
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        value = raw.strip()
        return value not in ("", "null", '""', "false")
    return bool(raw)


def assistant_dispatch_model(model: str) -> str:
    model = (model or "").strip()
    if model.lower() in ("", "default", "inherit"):
        return ""
    if assistant_placeholder_model(model):
        return ""
    return _truncate_runes(model, 128)


def assistant_result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    if isinstance(content, str):
        try:
            parsed: Any = json.loads(content)
        except Exception:
            return content
        if isinstance(parsed, str):
            return parsed
        if isinstance(parsed, list):
            text = ""
            for block in parsed:
                if isinstance(block, dict):
                    text += str(block.get("text") or "") + "\n"
            return text
        return content
    if isinstance(content, list):
        text = ""
        for block in content:
            if isinstance(block, dict):
                text += str(block.get("text") or "") + "\n"
        return text
    return ""


def assistant_agent_report(text: str) -> str:
    return _AGENT_TRAILER_RE.sub("", text or "").strip()


def _parse_input_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str) and raw.strip() != "":
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def assistant_wrapped_tool_params(input_value: Any, m: dict[str, Any]) -> Any:
    if "params" not in m:
        return input_value
    nested = m["params"]
    if isinstance(nested, str):
        return nested
    try:
        return json.dumps(nested, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return input_value


def assistant_tool_search_names(m: dict[str, Any]) -> str:
    for key in ("tool_names", "queries"):
        values = m.get(key)
        if not isinstance(values, list):
            continue
        names: list[str] = []
        for value in values:
            if isinstance(value, str) and value.strip() != "":
                names.append(value.strip())
        if names:
            return ", ".join(names)
    return ""


def _clarify_tool_detail(name: str, input_value: Any) -> str:
    m = _parse_input_obj(input_value)
    if not m:
        return ""

    def string(key: str) -> str:
        value = m.get(key)
        return value.strip() if isinstance(value, str) else ""

    path = string("file_path")
    if path:
        return os.path.basename(path.replace("\\", "/").rstrip("/"))
    pattern = string("pattern")
    if pattern:
        search_path = string("path")
        if search_path:
            return pattern + " @ " + os.path.basename(search_path.replace("\\", "/").rstrip("/"))
        return pattern
    query = string("query")
    if query:
        return query
    if name.startswith(_MAIN_BOT_BROWSER_PREFIX):
        for key in ("url", "action", "key"):
            value = string(key)
            if value:
                return value
        ref = string("ref")
        if ref:
            text = string("text")
            if text:
                return ref + " ← " + _truncate_runes(text, 40)
            return ref
    return ""


def assistant_tool_display(name: str, input_value: Any) -> tuple[str, str]:
    name = assistant_session_tool_name(name)
    m = _parse_input_obj(input_value)

    def string(*keys: str) -> str:
        for key in keys:
            value = m.get(key)
            if isinstance(value, str) and value.strip() != "":
                return value.strip()
        return ""

    if name in ("Agent", "Task", "agent", "task"):
        return name, _truncate_runes(string("description"), 160)
    if name == "workbench_publish_artifact":
        title = string("title")
        if title:
            return "发布产物", title
        return "发布产物", ""
    if name in ("DeferExecuteTool", "MCP"):
        inner = assistant_session_tool_name(string("toolName", "tool", "tool_name", "name", "mcp_tool"))
        if inner == "" or inner == name:
            return "", ""
        return assistant_tool_display(inner, assistant_wrapped_tool_params(input_value, m))
    if name == "ToolSearch":
        detail = string("query", "q", "search", "pattern")
        if detail:
            return name, detail
        names = assistant_tool_search_names(m)
        if names:
            return name, _truncate_runes(names, 160)
    lowered = name.lower()
    if "command" in lowered or name.lower() in ("bash", "shell", "exec"):
        command = string("command", "cmd", "script")
        if command:
            return name, _truncate_runes(command, 4000)
        if "body" in m:
            try:
                body = json.dumps(m["body"], ensure_ascii=False, separators=(",", ":"))
            except Exception:
                body = ""
            if body:
                return assistant_tool_display(name, body)
    detail = _clarify_tool_detail(name, input_value)
    if detail:
        return name, detail
    path = m.get("path")
    if isinstance(path, dict):
        ident = path.get("id")
        if isinstance(ident, str):
            return name, _truncate_runes(ident, 300)
    return name, ""


class AssistantStreamMixin:
    """Stream parsing helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this module."""


__all__ = [
    "ASSISTANT_SESSION_TOOL_PREFIX",
    "AssistantStreamFilter",
    "AssistantStreamMixin",
    "append_stream_text",
    "append_stream_text_values",
    "assistant_agent_report",
    "assistant_cli_notice_text",
    "assistant_dispatch_model",
    "assistant_dispatch_tool",
    "assistant_json_error_set",
    "assistant_line_events",
    "assistant_line_events_with_tasks",
    "assistant_placeholder_model",
    "assistant_protocol_tool",
    "assistant_result_text",
    "assistant_session_tool_name",
    "assistant_stream_events",
    "assistant_stream_events_with_tasks",
    "assistant_tool_display",
    "assistant_tool_search_names",
    "assistant_tool_stream_event",
    "assistant_wrapped_tool_params",
    "register_routes",
]