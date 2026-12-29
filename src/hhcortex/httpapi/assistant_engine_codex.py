"""Codex app-server conversation engine."""

from __future__ import annotations

import json
import math
import os
import threading
from dataclasses import dataclass, field
from typing import Any

from . import gin_helpers as gh
from .assistant_codex_subagents import AssistantCodexSubagentsMixin, codexSubagent
from .assistant_codex_usage import collect_usage
from .assistant_engine_cli import (
    CODEX_ASSISTANT_DISABLED_FEATURES,
    CODEX_CONFIG_KEY_RE,
    AssistantCLIInvocation,
    codex_assistant_guard_args,
    codex_assistant_mcp_args,
    read_assistant_mcp_servers,
    read_codex_thread,
    write_codex_thread,
)

# A second boundary for Codex tools, independent of model instructions and
# feature flags. A built-in tool can never bypass the platform gateway.
ASSISTANT_CODEX_GUARD = """import json,re,sys
event=json.load(sys.stdin)
name=event.get("tool_name", "")
# Hooks can concatenate the versioned namespace and tool, e.g. multi_agent_v1wait_agent.
collab_name=re.sub(r"^multi_agent_v[0-9]+[._]?", "multi_agent.", name)
namespace, _, tool=collab_name.rpartition(".")
collab_tools={"spawn_agent","wait_agent","send_input","resume_agent","close_agent","send_message","followup_task","interrupt_agent","list_agents"}
allow_subagents="allow-subagents" in sys.argv[1:]
subagents=allow_subagents and namespace in {"","multi_agent","collaboration"} and tool in collab_tools
def deny(reason):
    print(json.dumps({"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":reason}}))
    print(reason,file=sys.stderr)
    sys.exit(2)
session_tool=name.startswith("mcp__agentflow_session__")
if session_tool and name in sys.argv[1:] and (event.get("agent_id") or event.get("agent_type")):
    deny("Only Main Bot can use this tool. Report the requested action to Main Bot.")
if not (subagents or session_tool):
    deny("Use the tools available through the HHCortex session." if allow_subagents else "Use the HHCortex session MCP tools; native tools are disabled in Main Bot.")
"""

assistantCodexGuard = ASSISTANT_CODEX_GUARD


class _RawJSON:
    """Marks an already-encoded JSON token."""

    def __init__(self, raw: str) -> None:
        self.raw = raw


def _go_string(value: str) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _go_json_value(value: Any) -> str:
    if isinstance(value, _RawJSON):
        return value.raw
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return "null"
        return json.dumps(value, allow_nan=False)
    if isinstance(value, str):
        return _go_string(value)
    if isinstance(value, dict):
        items = sorted(((str(key), val) for key, val in value.items()), key=lambda pair: pair[0])
        return "{" + ",".join(_go_string(key) + ":" + _go_json_value(val) for key, val in items) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_go_json_value(entry) for entry in value) + "]"
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return _go_json_value(to_wire())
    return _go_string(str(value))


def codex_line(value: Any) -> str:
    """Encode a value as compact JSON with sorted keys and escaped HTML characters."""
    try:
        return _go_json_value(value)
    except Exception:
        return "null"


codexLine = codex_line


def codex_message_block(kind: str, parent: str, block: dict[str, Any]) -> str:
    return codex_line(
        {
            "type": kind,
            "parent_tool_use_id": parent,
            "message": {"content": [block]},
        }
    )


codexMessageBlock = codex_message_block


def _opt(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        for key in (name, camel, camel[:1].upper() + camel[1:] if camel else None):
            if key and key in obj:
                return obj[key]
        return default
    if hasattr(obj, name):
        return getattr(obj, name)
    if camel:
        for key in (camel, camel[:1].upper() + camel[1:]):
            if hasattr(obj, key):
                return getattr(obj, key)
    return default


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _first_non_empty(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value)
        if text.strip() != "":
            return text
    return ""


def _decode_rpc_message(line: str) -> tuple[dict[str, Any], dict[str, str]] | None:
    """Decode a JSON object while preserving raw JSON tokens."""
    decoder = json.JSONDecoder()
    length = len(line)
    index = 0
    while index < length and line[index] in " \t\r\n":
        index += 1
    if index >= length or line[index] != "{":
        return None
    index += 1
    parsed: dict[str, Any] = {}
    raw: dict[str, str] = {}
    while True:
        while index < length and line[index] in " \t\r\n":
            index += 1
        if index < length and line[index] == "}":
            break
        if index >= length or line[index] != '"':
            return None
        try:
            key, index = decoder.raw_decode(line, index)
        except Exception:
            return None
        if not isinstance(key, str):
            return None
        while index < length and line[index] in " \t\r\n":
            index += 1
        if index >= length or line[index] != ":":
            return None
        index += 1
        while index < length and line[index] in " \t\r\n":
            index += 1
        start = index
        try:
            value, index = decoder.raw_decode(line, index)
        except Exception:
            return None
        raw[key] = line[start:index]
        parsed[key] = value
        while index < length and line[index] in " \t\r\n":
            index += 1
        if index < length and line[index] == ",":
            index += 1
            continue
        if index < length and line[index] == "}":
            break
        return None
    return parsed, raw


def _as_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    return None


def _parse_raw_object(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    if raw.strip() == "":
        return None
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass
class codexAppItem:
    """Raw Codex app-server item."""

    id: str = ""
    type: str = ""
    text: str = ""
    summary: list[str] = field(default_factory=list)
    content: list[str] = field(default_factory=list)
    server: str = ""
    tool: str = ""
    arguments: Any = None
    status: str = ""
    error: Any = None
    command: str = ""
    query: str = ""
    changes: Any = None
    exit_code: int | None = None
    kind: str = ""
    agent_thread_id: str = ""
    agent_path: str = ""
    agent_type: str = ""
    prompt: str = ""
    model: str = ""
    receiver_thread_ids: list[str] = field(default_factory=list)
    agents_states: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, raw: Any) -> codexAppItem:
        item = _as_dict(raw) or {}
        summary = [str(entry) for entry in (item.get("summary") or []) if isinstance(item.get("summary"), list)]
        content = [str(entry) for entry in (item.get("content") or []) if isinstance(item.get("content"), list)]
        receiver_ids = item.get("receiverThreadIds")
        states = item.get("agentsStates")
        exit_code = item.get("exitCode")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            exit_code = None
        return cls(
            id=str(item.get("id") or ""),
            type=str(item.get("type") or ""),
            text=str(item.get("text") or ""),
            summary=summary,
            content=content,
            server=str(item.get("server") or ""),
            tool=str(item.get("tool") or ""),
            arguments=item.get("arguments"),
            status=str(item.get("status") or ""),
            error=item.get("error"),
            command=str(item.get("command") or ""),
            query=str(item.get("query") or ""),
            changes=item.get("changes"),
            exit_code=exit_code,
            kind=str(item.get("kind") or ""),
            agent_thread_id=str(item.get("agentThreadId") or ""),
            agent_path=str(item.get("agentPath") or ""),
            agent_type=str(item.get("agentType") or ""),
            prompt=str(item.get("prompt") or ""),
            model=str(item.get("model") or ""),
            receiver_thread_ids=[str(entry) for entry in receiver_ids] if isinstance(receiver_ids, list) else [],
            agents_states=dict(states) if isinstance(states, dict) else {},
        )


class codexAppServer(AssistantCodexSubagentsMixin):
    """Drives one Codex app-server conversation turn over stdio JSON-RPC."""

    def __init__(
        self,
        input: Any,
        opts: Any,
        resume: str = "",
        pending: dict[str, str] | None = None,
        started: dict[str, bool] | None = None,
    ) -> None:
        self.input = input
        self._input_once = threading.Lock()
        self._input_closed = False
        self.opts = opts
        self.resume = resume
        self.next_id = 0
        self.pending: dict[str, str] = pending if pending is not None else {}
        self.thread_id = ""
        self.turn_id = ""
        self.turn_pending = False
        self.turn_accepted = False
        self.last_message = ""
        self.turn_error = ""
        self.usage: dict[str, Any] | None = None
        self.usage_sum = None
        self.usage_total = None
        self.started: dict[str, bool] = started if started is not None else {}
        self.subagents: dict[str, codexSubagent] | None = None
        self.role_lookups: dict[str, str] | None = None
        self.block = ""

    @property
    def threadID(self) -> str:
        return self.thread_id

    @threadID.setter
    def threadID(self, value: str) -> None:
        self.thread_id = value

    @property
    def turnID(self) -> str:
        return self.turn_id

    @property
    def roleLookups(self) -> dict[str, str] | None:
        return self.role_lookups

    @roleLookups.setter
    def roleLookups(self, value: dict[str, str] | None) -> None:
        self.role_lookups = value

    def _opts_value(self, name: str, camel: str, default: Any = None) -> Any:
        return _opt(self.opts, name, camel, default)

    def write(self, message: dict[str, Any]) -> None:
        try:
            data = codex_line(message).encode("utf-8")
        except Exception:
            return
        try:
            self.input.write(data + b"\n")
            flush = getattr(self.input, "flush", None)
            if callable(flush):
                flush()
        except Exception:
            pass

    def request(self, method: str, params: Any) -> str:
        self.next_id += 1
        ident = str(self.next_id)
        self.pending[ident] = method
        self.write({"id": self.next_id, "method": method, "params": params})
        return ident

    Request = request

    def close_input(self) -> None:
        with self._input_once:
            if self._input_closed:
                return
            self._input_closed = True
        try:
            self.input.close()
        except Exception:
            pass

    closeInput = close_input

    def fail(self, message: str) -> list[str]:
        self.close_input()
        return [*self.close_block(), codex_line({"type": "error", "error": message, "usage": self.usage})]

    Fail = fail

    def translate(self, line: str) -> list[str]:
        line = _trim(line)
        if line == "" or line[0] != "{":
            return []
        decoded = _decode_rpc_message(line)
        if decoded is None:
            return []
        message, raw = decoded
        method = message.get("method") if isinstance(message.get("method"), str) else ""
        if "method" in message and not isinstance(message.get("method"), str):
            return []
        has_id = "id" in message and "id" in raw
        error = message.get("error")
        if "error" in message and error is not None and not isinstance(error, dict):
            return []
        raw_params = raw.get("params")
        if method != "" and has_id:
            # Approvals and elicitations cannot be answered in a chat turn; the
            # platform gateway applies the user's approval mode itself.
            self.write(
                {
                    "id": _RawJSON(raw["id"]),
                    "error": {"code": -32601, "message": "AgentFlow 对话不支持该请求"},
                }
            )
            return []
        if method == "":
            return self._response(message, raw)
        return self._notification(method, raw_params)

    Translate = translate

    def _response(self, message: dict[str, Any], raw: dict[str, str]) -> list[str]:
        ident = raw.get("id", "")
        method = self.pending.pop(ident, "")
        failure = ""
        error = message.get("error")
        if isinstance(error, dict):
            raw_message = error.get("message")
            failure = raw_message.strip() if isinstance(raw_message, str) else ""
            if failure == "":
                failure = method + " failed"
        if method == "thread/read":
            return self.subagent_role(ident, raw.get("result"))
        if method == "initialize":
            if failure != "":
                return self.fail("Codex app-server 初始化失败：" + failure)
            self.write({"method": "initialized", "params": {}})
            # App-server builds each thread's hook trust from its own config.
            # Both the platform guard and workspace approval hook are generated
            # and reviewed by the platform.
            root = str(_opt(self.opts, "root", "Root", "") or "")
            params: dict[str, Any] = {
                "developerInstructions": str(_opt(self.opts, "system_prompt", "SystemPrompt", "") or ""),
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "cwd": os.path.join(root, "ws"),
                "config": {"bypass_hook_trust": True},
            }
            model = str(_opt(self.opts, "model", "Model", "") or "")
            if model != "":
                params["model"] = model
            if bool(_opt(self.opts, "workspace", "Workspace", False)):
                params["sandbox"] = "danger-full-access"
            if self.resume != "":
                params["threadId"] = self.resume
                self.request("thread/resume", params)
            else:
                self.request("thread/start", params)
            return []
        if method in ("thread/start", "thread/resume"):
            if failure != "":
                if method == "thread/resume":
                    # runAssistantCLI recognises this text as a missing session.
                    return self.fail("No conversation found with session ID: " + self.resume)
                return self.fail(failure)
            result = _parse_raw_object(raw.get("result")) or {}
            thread = result.get("thread")
            thread_id = ""
            if isinstance(thread, dict) and isinstance(thread.get("id"), str):
                thread_id = thread["id"].strip()
            self.thread_id = thread_id
            review_only = bool(_opt(self.opts, "review_only", "ReviewOnly", False))
            if not review_only and CODEX_CONFIG_KEY_RE.fullmatch(self.thread_id):
                try:
                    write_codex_thread(
                        str(_opt(self.opts, "root", "Root", "") or ""),
                        str(_opt(self.opts, "session_id", "SessionID", "") or ""),
                        self.thread_id,
                    )
                except Exception:
                    return self.fail("无法保存 Codex 原生会话引用")
            self.turn_pending = True
            prompt = str(_opt(self.opts, "prompt", "Prompt", "") or "")
            input_items: list[dict[str, Any]] = [
                {"type": "text", "text": prompt, "text_elements": []}
            ]
            image_paths = _opt(self.opts, "image_paths", "ImagePaths", None) or []
            for path in image_paths:
                input_items.append({"type": "localImage", "path": str(path)})
            self.request(
                "turn/start",
                {"threadId": self.thread_id, "input": input_items},
            )
            return [
                codex_line(
                    {
                        "type": "system",
                        "subtype": "init",
                        "session_id": self.thread_id,
                    }
                )
            ]
        if method == "turn/start":
            if failure != "":
                return self.fail(failure)
            self.turn_accepted = True
            result = _parse_raw_object(raw.get("result")) or {}
            turn = result.get("turn")
            if isinstance(turn, dict) and isinstance(turn.get("id"), str) and turn["id"] != "":
                self.turn_id = turn["id"]
        return []

    def _notification(self, method: str, raw_params: Any) -> list[str]:
        params = _parse_raw_object(raw_params)
        if params is None:
            if raw_params is not None and raw_params.strip() == "null":
                params = {}
            else:
                return []
        thread_id = str(params.get("threadId") or "")
        turn_raw = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        turn_id_field = str(params.get("turnId") or "")
        turn_dot_id = str(turn_raw.get("id") or "") if isinstance(turn_raw, dict) else ""
        item_id = str(params.get("itemId") or "")
        delta = str(params.get("delta") or "")
        item = codexAppItem.from_mapping(params.get("item"))
        turn_status = str(turn_raw.get("status") or "") if isinstance(turn_raw, dict) else ""
        if thread_id != "" and thread_id != self.thread_id:
            return self.subagent_notification(
                thread_id, method, item_id, delta, item, turn_status
            )
        turn_id = _first_non_empty(turn_id_field, turn_dot_id)
        if method == "turn/started":
            if self.turn_pending and self.turn_id == "":
                self.turn_id = turn_id
            return []
        if method == "turn/completed" and self.turn_accepted and self.turn_id == "":
            self.turn_id = turn_id
        if turn_id != "" and turn_id != self.turn_id:
            return []
        if method == "item/agentMessage/delta":
            return self.delta(item_id, "text", delta)
        if method == "item/reasoning/summaryTextDelta":
            summary_index = params.get("summaryIndex", 0)
            return self.delta(f"{item_id}#{summary_index}", "thinking", delta)
        if method == "item/reasoning/textDelta":
            content_index = params.get("contentIndex", 0)
            return self.delta(f"{item_id}#raw{content_index}", "thinking", delta)
        if method == "item/started":
            return self._item(item, False, None)
        if method == "item/completed":
            return self._item(item, True, None)
        if method == "thread/tokenUsage/updated":
            if self.turn_pending:
                token_usage = params.get("tokenUsage")
                if not isinstance(token_usage, dict):
                    token_usage = {}
                return collect_usage(
                    self,
                    token_usage.get("last"),
                    token_usage.get("total"),
                )
            return []
        if method == "error":
            if not bool(params.get("willRetry", False)):
                error_obj = params.get("error")
                message = ""
                if isinstance(error_obj, dict) and isinstance(error_obj.get("message"), str):
                    message = error_obj["message"]
                self.turn_error = message.strip()
            return []
        if method == "turn/completed":
            out = list(self.flush_subagent_results())
            if turn_status == "completed":
                self.close_input()
                out.extend(self.close_block())
                out.append(
                    codex_line(
                        {
                            "type": "result",
                            "result": self.last_message,
                            "is_error": False,
                            "usage": self.usage,
                            "session_id": self.thread_id,
                        }
                    )
                )
                return out
            message = self.turn_error
            turn_error = turn_raw.get("error") if isinstance(turn_raw, dict) else None
            if isinstance(turn_error, dict) and isinstance(turn_error.get("message"), str):
                trimmed = turn_error["message"].strip()
                if trimmed != "":
                    message = trimmed
            if message == "":
                message = "Codex turn " + turn_status
            return out + self.fail(message)
        return []

    def collect_usage(self, last: Any, total: Any) -> list[str]:
        return collect_usage(self, last, total)

    collectUsage = collect_usage

    def delta(self, key: str, kind: str, text: str) -> list[str]:
        if text == "":
            return []
        out: list[str] = []
        if self.block != key:
            out.extend(self.close_block())
            out.append(
                codex_line(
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
        out.append(
            codex_line(
                {
                    "type": "stream_event",
                    "event": {"type": "content_block_delta", "delta": delta},
                }
            )
        )
        return out

    Delta = delta

    def close_block(self) -> list[str]:
        if self.block == "":
            return []
        self.block = ""
        return [codex_line({"type": "stream_event", "event": {"type": "content_block_stop"}})]

    closeBlock = close_block

    def _item(self, item: Any, completed: bool, subagent: codexSubagent | None) -> list[str]:
        if not isinstance(item, codexAppItem):
            item = codexAppItem.from_mapping(item)
        ident = item.id.strip()
        parent = ""
        close_block = self.close_block
        if subagent is not None:
            parent = str(getattr(subagent, "call_id", "") or getattr(subagent, "callID", "") or "")
            close_block = list
            if ident != "":
                ident = parent + "/" + ident
        elif item.type in ("subAgentActivity", "collabAgentToolCall"):
            return self.collaboration_item(item, completed)
        name = ""
        input_value: Any = None
        if item.type == "agentMessage":
            if not completed or item.text.strip() == "":
                return []
            if subagent is None:
                self.last_message = item.text
            else:
                subagent.report = item.text
            return [
                *close_block(),
                codex_message_block("assistant", parent, {"type": "text", "text": item.text}),
            ]
        if item.type == "reasoning":
            # Models without reasoning summaries (e.g. DeepSeek) return raw reasoning text instead.
            text = "\n\n".join(item.summary)
            if text.strip() == "":
                text = "\n\n".join(item.content)
            if not completed or text.strip() == "":
                return []
            return [
                *close_block(),
                codex_message_block("assistant", parent, {"type": "thinking", "thinking": text}),
            ]
        if item.type == "mcpToolCall":
            name = "mcp__" + item.server + "__" + item.tool
            input_value = item.arguments if item.arguments is not None else {}
        elif item.type == "commandExecution":
            name = "Bash"
            input_value = {"command": item.command}
        elif item.type == "fileChange":
            name = "apply_patch"
            input_value = {"changes": item.changes}
        elif item.type == "webSearch":
            name = "WebSearch"
            input_value = {"query": item.query}
        else:
            return []
        if ident == "":
            return []
        out = list(close_block())
        if not self.started.get(ident):
            self.started[ident] = True
            out.append(
                codex_message_block(
                    "assistant",
                    parent,
                    {"type": "tool_use", "id": ident, "name": name, "input": input_value},
                )
            )
        if completed:
            failed = (
                item.status in ("failed", "declined")
                or item.error is not None
                or (item.exit_code is not None and item.exit_code != 0)
            )
            out.append(
                codex_message_block(
                    "user",
                    parent,
                    {
                        "type": "tool_result",
                        "tool_use_id": ident,
                        "is_error": failed,
                        "content": "",
                    },
                )
            )
        return out

    def item(self, item: Any, completed: bool, subagent: Any = None) -> list[str]:
        return self._item(item, completed, subagent)

    Item = item


codexRPCMessage = dict


def prepare_assistant_codex_invocation(o: Any) -> AssistantCLIInvocation:
    root = str(_opt(o, "root", "Root", "") or "")
    config = str(_opt(o, "config", "Config", "") or "")
    bin_path = str(_opt(o, "bin", "Bin", "") or "")
    model = str(_opt(o, "model", "Model", "") or "")
    effort = str(_opt(o, "effort", "Effort", "") or "")
    session_id = str(_opt(o, "session_id", "SessionID", "") or "")
    resume_flag = bool(_opt(o, "resume", "Resume", False))
    workspace = bool(_opt(o, "workspace", "Workspace", False))
    review_only = bool(_opt(o, "review_only", "ReviewOnly", False))
    report_only = bool(_opt(o, "report_only", "ReportOnly", False))
    user = _opt(o, "user", "User", None)

    servers = read_assistant_mcp_servers(config)
    thread = ""
    if resume_flag:
        thread = read_codex_thread(root, session_id)
        if thread == "" or not CODEX_CONFIG_KEY_RE.fullmatch(thread):
            return AssistantCLIInvocation(resume_missing=True)
    guard = os.path.join(root, "codex-native-guard.py")
    with open(guard, "wb") as handle:
        handle.write(ASSISTANT_CODEX_GUARD.encode("utf-8"))
    try:
        os.chmod(guard, 0o600)
    except OSError:
        pass
    argv: list[str] = [bin_path, "app-server", "-c", 'web_search="disabled"']
    subagents = not review_only and not report_only
    for feature in CODEX_ASSISTANT_DISABLED_FEATURES:
        if workspace and feature in ("shell_tool", "unified_exec", "apply_patch_freeform", "view_image"):
            continue
        if subagents and feature in ("multi_agent", "collab"):
            continue
        argv.extend(["-c", "features." + feature + "=false"])
    if subagents:
        argv.extend(["-c", "features.multi_agent=true"])
    if not workspace:
        argv.extend(codex_assistant_guard_args(guard, subagents))
    argv.extend(codex_assistant_mcp_args(servers))
    trimmed_effort = effort.strip()
    if trimmed_effort != "":
        argv.extend(["-c", "model_reasoning_effort=" + gh.go_quote(trimmed_effort)])
    try:
        from hhcortex.runtime.provider_codex import (
            codex_model_context_window,
            with_codex_context_window,
        )

        tokens = codex_model_context_window(getattr(user, "models", None), model)
        argv = with_codex_context_window(argv, tokens)
    except Exception:
        pass
    # BindCodex inserts its provider overrides before the last argument.
    argv.append("--stdio")
    read_fd, write_fd = os.pipe()
    stdin = os.fdopen(read_fd, "rb", buffering=0)
    input_file = os.fdopen(write_fd, "wb", buffering=0)
    server = codexAppServer(input=input_file, opts=o, resume=thread, pending={}, started={})
    server.request(
        "initialize",
        {"clientInfo": {"name": "agentflow", "title": "AgentFlow", "version": "1"}},
    )
    try:
        from hhcortex.runtime.core import BIND_CODEX, CommandSpec, RunCredentials

        command = CommandSpec(
            argv=argv,
            provider="codex",
            credential_bindings=[BIND_CODEX],
            stdin=stdin,
        )
        credentials = RunCredentials(codex=user)
    except Exception:
        from types import SimpleNamespace

        command = SimpleNamespace(
            argv=argv,
            provider="codex",
            credential_bindings=["codex"],
            stdin=stdin,
            environment={},
        )
        credentials = SimpleNamespace(codex=user)

    def finish(ok: bool) -> None:
        server.close_input()
        try:
            stdin.close()
        except Exception:
            pass
        if not review_only and server.thread_id != "" and CODEX_CONFIG_KEY_RE.fullmatch(server.thread_id):
            try:
                write_codex_thread(root, session_id, server.thread_id)
            except Exception:
                pass

    return AssistantCLIInvocation(
        command=command,
        credentials=credentials,
        session_ref=thread,
        translate=server.translate,
        finish=finish,
    )


prepareAssistantCodexInvocation = prepare_assistant_codex_invocation


class AssistantEngineCodexMixin:
    """Codex conversation engine helper mixin attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


__all__ = [
    "ASSISTANT_CODEX_GUARD",
    "AssistantEngineCodexMixin",
    "codexAppItem",
    "codexAppServer",
    "codexLine",
    "codexMessageBlock",
    "codexRPCMessage",
    "codex_line",
    "codex_message_block",
    "prepareAssistantCodexInvocation",
    "prepare_assistant_codex_invocation",
    "register_routes",
]