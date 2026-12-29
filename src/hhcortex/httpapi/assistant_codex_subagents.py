"""Codex app-server subagent tracking."""

from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass
from typing import Any


@dataclass
class codexAgentState:
    status: str = ""
    message: str = ""


@dataclass
class codexSubagent:
    call_id: str = ""
    thread_id: str = ""
    role: str = ""
    description: str = ""
    prompt: str = ""
    model: str = ""
    report: str = ""
    lookup: str = ""
    status: str = ""
    emitted: bool = False

    @property
    def callID(self) -> str:
        return self.call_id

    @property
    def threadID(self) -> str:
        return self.thread_id


def _go_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except Exception:
        return "{}"


def _go_json_line(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def first_non_empty(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value)
        if text.strip() != "":
            return text
    return ""


firstNonEmpty = first_non_empty


def codex_line(value: Any) -> str:
    try:
        from .assistant_engine_codex import codex_line as engine_codex_line

        return engine_codex_line(value)
    except Exception:
        return _go_json_line(value)


def codex_message_block(kind: str, parent: str, block: dict[str, Any]) -> str:
    try:
        from .assistant_engine_codex import codex_message_block as engine_codex_message_block

        return engine_codex_message_block(kind, parent, block)
    except Exception:
        return codex_line(
            {
                "type": kind,
                "parent_tool_use_id": parent,
                "message": {"content": [block]},
            }
        )


codexLine = codex_line
codexMessageBlock = codex_message_block


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    if hasattr(obj, name):
        return getattr(obj, name)
    if camel and hasattr(obj, camel):
        return getattr(obj, camel)
    return default


def _server_attr(server: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    return _get(server, name, camel, default)


def codex_subagent_start(agent: codexSubagent | Any) -> str:
    return codex_message_block(
        "assistant",
        "",
        {
            "type": "tool_use",
            "id": _get(agent, "call_id", "callID", ""),
            "name": "Agent",
            "input": {
                "subagent_type": first_non_empty(_get(agent, "role", None, ""), "default"),
                "description": _get(agent, "description", None, ""),
                "prompt": _get(agent, "prompt", None, ""),
                "model": _get(agent, "model", None, ""),
            },
        },
    )


def codex_subagent_done(agent: codexSubagent | Any) -> str:
    raw_status = str(_get(agent, "status", None, "") or "")
    status = "failed"
    if raw_status in ("completed", "interrupted"):
        status = raw_status
    elif raw_status == "shutdown":
        status = "stopped"
    return codex_line(
        {
            "type": "system",
            "subtype": "task_notification",
            "tool_use_id": _get(agent, "call_id", "callID", ""),
            "task_id": _get(agent, "thread_id", "threadID", ""),
            "status": status,
            "summary": _get(agent, "report", None, ""),
        }
    )


codexSubagentStart = codex_subagent_start
codexSubagentDone = codex_subagent_done


def collaboration_item(server: Any, item: Any, completed: bool) -> list[str]:
    item_type = _get(item, "type", "Type", "")
    if item_type == "subAgentActivity":
        kind = _get(item, "kind", "Kind", "")
        if kind in ("started", "interacted"):
            thread_id = _get(item, "agent_thread_id", "agentThreadId", "")
            return start_subagent(server, thread_id, item)
        if kind in ("completed", "interrupted") and completed:
            thread_id = _get(item, "agent_thread_id", "agentThreadId", "")
            return finish_subagent(server, thread_id, kind, "")
        return []
    if item_type == "collabAgentToolCall":
        tool = _get(item, "tool", "Tool", "")
        item_id = _get(item, "id", "ID", "")
        if not completed:
            if tool == "spawnAgent" and item_id != "":
                return [
                    codex_subagent_start(
                        codexSubagent(
                            call_id=item_id,
                            role=_get(item, "agent_type", "agentType", ""),
                            prompt=_get(item, "prompt", "Prompt", ""),
                            model=_get(item, "model", "Model", ""),
                        )
                    )
                ]
            return []
        out: list[str] = []
        receiver_ids = list(_get(item, "receiver_thread_ids", "receiverThreadIds", None) or [])
        if tool in ("spawnAgent", "sendInput", "followupTask"):
            for thread_id in receiver_ids:
                out.extend(start_subagent(server, thread_id, item))
            if (
                tool == "spawnAgent"
                and len(receiver_ids) == 0
                and _get(item, "status", "Status", "") != "completed"
                and item_id != ""
            ):
                out.append(
                    codex_message_block(
                        "user",
                        "",
                        {"type": "tool_result", "tool_use_id": item_id, "is_error": True},
                    )
                )
        states = _get(item, "agents_states", "agentsStates", None) or {}
        if isinstance(states, dict):
            for thread_id in sorted(states.keys()):
                state = states[thread_id]
                state_status = _get(state, "status", None, "")
                if state_status in ("completed", "errored", "interrupted", "shutdown", "notFound"):
                    message = _get(state, "message", None, "")
                    out.extend(finish_subagent(server, thread_id, str(state_status), str(message or "")))
        return out
    return []


def start_subagent(server: Any, thread_id: str, item: Any) -> list[str]:
    item_id = str(_get(item, "id", "ID", "") or "")
    if thread_id == "" or thread_id == _server_attr(server, "thread_id", "threadID", "") or item_id == "":
        return []
    subagents = _server_attr(server, "subagents", None, None)
    prior = subagents.get(thread_id) if isinstance(subagents, dict) else None
    if prior is not None and (
        _get(prior, "call_id", "callID", "") == item_id or not bool(_get(prior, "emitted", None, False))
    ):
        return []
    if not isinstance(subagents, dict):
        subagents = {}
        try:
            server.subagents = subagents
        except Exception:
            pass
    role_lookups = _server_attr(server, "role_lookups", "roleLookups", None)
    if not isinstance(role_lookups, dict):
        role_lookups = {}
        try:
            server.role_lookups = role_lookups
        except Exception:
            pass
    agent = codexSubagent(
        call_id=item_id,
        thread_id=thread_id,
        role=str(_get(item, "agent_type", "agentType", "") or ""),
        prompt=str(_get(item, "prompt", "Prompt", "") or ""),
        model=str(_get(item, "model", "Model", "") or ""),
    )
    agent_path = str(_get(item, "agent_path", "agentPath", "") or "")
    if agent_path != "":
        agent.description = posixpath.basename(agent_path)
    subagents[thread_id] = agent
    close_block = getattr(server, "close_block", None) or getattr(server, "closeBlock", None)
    out: list[str] = []
    if callable(close_block):
        out.extend(close_block() or [])
    out.append(codex_subagent_start(agent))
    if agent.role == "":
        request = getattr(server, "request", None)
        if callable(request):
            agent.lookup = str(request("thread/read", {"threadId": thread_id, "includeTurns": False}) or "")
            role_lookups[agent.lookup] = thread_id
    return out


def subagent_role(server: Any, request_id: str, raw: Any) -> list[str]:
    role_lookups = _server_attr(server, "role_lookups", "roleLookups", None)
    subagents = _server_attr(server, "subagents", None, None)
    thread_id = ""
    if isinstance(role_lookups, dict):
        thread_id = str(role_lookups.pop(request_id, "") or "")
    agent = subagents.get(thread_id) if isinstance(subagents, dict) else None
    if agent is None or _get(agent, "lookup", None, "") != request_id:
        return []
    agent.lookup = ""
    try:
        parsed = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    except Exception:
        parsed = None
    out: list[str] = []
    if isinstance(parsed, dict):
        thread = parsed.get("thread") or {}
        if (
            isinstance(thread, dict)
            and str(thread.get("id") or "") == thread_id
            and str(thread.get("agentRole") or "") != ""
        ):
            agent.role = str(thread.get("agentRole") or "")
            out.append(codex_subagent_start(agent))
    out.extend(emit_subagent_result(agent))
    return out


def subagent_notification(
    server: Any,
    thread_id: str,
    method: str,
    item_id: str,
    delta: str,
    item: Any,
    status: str,
) -> list[str]:
    subagents = _server_attr(server, "subagents", None, None)
    agent = subagents.get(thread_id) if isinstance(subagents, dict) else None
    if agent is None or bool(_get(agent, "emitted", None, False)):
        return []
    if method == "item/agentMessage/delta":
        if item_id != "" and delta != "":
            return [
                codex_line(
                    {
                        "type": "stream_event",
                        "parent_tool_use_id": _get(agent, "call_id", "callID", ""),
                        "event": {
                            "type": "content_block_delta",
                            "block_id": item_id,
                            "delta": {"type": "text_delta", "text": delta},
                        },
                    }
                )
            ]
        return []
    if method in ("item/started", "item/completed"):
        handler = getattr(server, "item", None)
        if callable(handler):
            return list(handler(item, method == "item/completed", agent) or [])
        return []
    if method == "turn/completed":
        return finish_subagent(server, thread_id, status, "")
    return []


def finish_subagent(server: Any, thread_id: str, status: str, report: str) -> list[str]:
    subagents = _server_attr(server, "subagents", None, None)
    agent = subagents.get(thread_id) if isinstance(subagents, dict) else None
    if agent is None or _get(agent, "status", None, "") != "" or status == "":
        return []
    agent.status = status
    agent.report = first_non_empty(report, _get(agent, "report", None, ""))
    if _get(agent, "lookup", None, "") != "":
        return []
    return emit_subagent_result(agent)


def emit_subagent_result(agent: codexSubagent | Any) -> list[str]:
    if _get(agent, "status", None, "") == "" or bool(_get(agent, "emitted", None, False)):
        return []
    agent.emitted = True
    return [codex_subagent_done(agent)]


def flush_subagent_results(server: Any) -> list[str]:
    subagents = _server_attr(server, "subagents", None, None)
    if not isinstance(subagents, dict):
        return []
    out: list[str] = []
    for thread_id in sorted(subagents.keys()):
        out.extend(emit_subagent_result(subagents[thread_id]))
    return out


class AssistantCodexSubagentsMixin:
    """Codex app-server subagent helpers attached to AssistantHandlers and CodexAppServer."""

    def collaboration_item(self, item: Any, completed: bool) -> list[str]:
        return collaboration_item(self, item, completed)

    def start_subagent(self, thread_id: str, item: Any) -> list[str]:
        return start_subagent(self, thread_id, item)

    def subagent_role(self, request_id: str, raw: Any) -> list[str]:
        return subagent_role(self, request_id, raw)

    def subagent_notification(
        self,
        thread_id: str,
        method: str,
        item_id: str,
        delta: str,
        item: Any,
        status: str,
    ) -> list[str]:
        return subagent_notification(self, thread_id, method, item_id, delta, item, status)

    def finish_subagent(self, thread_id: str, status: str, report: str) -> list[str]:
        return finish_subagent(self, thread_id, status, report)

    def emit_subagent_result(self, agent: Any) -> list[str]:
        return emit_subagent_result(agent)

    def flush_subagent_results(self) -> list[str]:
        return flush_subagent_results(self)

    collaborationItem = collaboration_item
    startSubagent = start_subagent
    subagentRole = subagent_role
    subagentNotification = subagent_notification
    finishSubagent = finish_subagent
    emitSubagentResult = emit_subagent_result
    flushSubagentResults = flush_subagent_results


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "AssistantCodexSubagentsMixin",
    "codexAgentState",
    "codexLine",
    "codexMessageBlock",
    "codexSubagent",
    "codexSubagentDone",
    "codexSubagentStart",
    "codex_line",
    "codex_message_block",
    "codex_subagent_done",
    "codex_subagent_start",
    "collaboration_item",
    "emit_subagent_result",
    "finish_subagent",
    "firstNonEmpty",
    "first_non_empty",
    "flush_subagent_results",
    "register_routes",
    "start_subagent",
    "subagent_notification",
    "subagent_role",
]