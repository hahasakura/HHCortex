"""User memory tool for the assistant session."""

from __future__ import annotations

import json
from typing import Any

from hhcortex import locale
from hhcortex.domain.constants import AssistantPreferencesMemoryMax
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi.agent_tool_language import ASSISTANT_MEMORY_TOOL
from hhcortex.httpapi.knowledge_proxy import mcp_tool_text_result

assistantMemoryTool = ASSISTANT_MEMORY_TOOL


def _go_map_marshal(value: Any) -> str:
    def sort_value(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: sort_value(item[key]) for key in sorted(item.keys())}
        if isinstance(item, list):
            return [sort_value(entry) for entry in item]
        return item

    return gh.go_json_marshal(sort_value(value))


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _session_language(session: Any) -> str:
    try:
        from hhcortex.httpapi.agent_tool_session import session_language

        return session_language(session)
    except Exception:
        lang = _get(session, "_language", "language", default="")
        return str(lang) if lang else locale.from_context()


def _lang_text(lang: str, zh: str, en: str) -> str:
    return locale.text(lang, zh, en)


def _gateway_repo(handler: Any) -> Any:
    repo = _get(handler, "repo", default=None)
    if repo is not None:
        return repo
    deps = _get(handler, "deps", default=None)
    if deps is None:
        return None
    if _get(deps, "repo", default=None) is not None:
        return _get(deps, "repo")
    store = _get(deps, "store", default=None)
    return store


async def _call_repo_user(handler: Any, *names: str, args: tuple[Any, ...] = ()) -> Any:
    repo = _gateway_repo(handler)
    if repo is None:
        return None
    for name in names:
        candidate = repo
        for part in name.split("."):
            candidate = getattr(candidate, part, None)
            if candidate is None:
                break
        if callable(candidate):
            return await gh.await_maybe(candidate(*args))
    deps = _get(handler, "deps", default=None)
    store = _get(deps, "store", default=None) if deps is not None else None
    if store is not None:
        users = getattr(store, "users", None)
        if users is not None:
            for name in names:
                method = users
                for part in name.split("."):
                    method = getattr(method, part, None)
                    if method is None:
                        break
                if callable(method):
                    return await gh.await_maybe(method(*args))
    return None


def _sop_designer(session: Any) -> bool:
    fn = _get(session, "sop_designer", "sopDesigner", default=None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    if fn is not None:
        return bool(fn)
    source = str(_get(session, "source", "Source", "chat_source", default="") or "")
    return source == "sop-designer"


async def memory_tool_offered(handler: Any, session: Any) -> bool:
    if session is None:
        return False
    if str(_get(session, "mode", "Mode", default="")) != "assistant":
        return False
    exec_mode = _get(session, "exec_mode", "ExecMode", default=None)
    if bool(_get(exec_mode, "read_only", "ReadOnly", default=False)):
        return False
    if _sop_designer(session):
        return False
    user_id = int(_get(session, "user_id", "UserID", default=0) or 0)
    if user_id <= 0:
        return False
    deps = _get(handler, "deps", default=None)
    repo = _get(handler, "repo", default=None)
    if deps is None or repo is None:
        return False
    prefs = await _call_repo_user(handler, "assistant_preferences", "AssistantPreferences", args=(user_id,))
    if prefs is None:
        return False
    return bool(_get(prefs, "memory_enabled", "MemoryEnabled", default=False))


def memory_tool_descriptor() -> Any:
    from hhcortex.httpapi.agent_tool_catalog import AgentToolDescriptor

    schema = _go_map_marshal(
        {
            "type": "object",
            "properties": {
                "memory": {"type": "string", "maxLength": AssistantPreferencesMemoryMax},
            },
            "required": ["memory"],
            "additionalProperties": False,
        }
    )
    description = (
        f"保存你跨会话记住的关于用户的内容。memory 传整理后的完整记忆（最多 {AssistantPreferencesMemoryMax} 字），"
        "整体替换原记忆，传空字符串清空。直接保存到用户的 AI 助手设置，不需要草稿或确认；不要写入密钥、令牌、密码。"
    )
    return AgentToolDescriptor(
        name=ASSISTANT_MEMORY_TOOL,
        description=description,
        input_schema=schema.encode("utf-8"),
        kind="workbench",
    )


def _parse_memory_input(raw: Any) -> tuple[dict[str, Any] | None, str]:
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    elif isinstance(raw, dict):
        return raw, ""
    else:
        text = "" if raw is None else str(raw)
    trimmed = text.strip()
    if not trimmed or trimmed == "null":
        return {}, ""
    try:
        value = json.loads(trimmed)
    except (TypeError, ValueError):
        return None, "json"
    if value is None:
        return {}, ""
    if not isinstance(value, dict):
        return None, "json"
    return value, ""


async def save_memory(handler: Any, session: Any, raw: Any) -> tuple[dict[str, Any], None]:
    lang = _session_language(session)
    if not await memory_tool_offered(handler, session):
        return (
            mcp_tool_text_result(
                _lang_text(lang, "用户没有打开记忆，不能保存。", "The user has not turned on memory."), True
            ),
            None,
        )
    input_map, err = _parse_memory_input(raw)
    if err or input_map is None:
        return (
            mcp_tool_text_result(
                _lang_text(
                    lang,
                    '参数需要是 JSON 对象，例如 {"memory":"整理后的完整记忆"}。',
                    'Arguments must be a JSON object, for example {"memory":"the complete memory"}.',
                ),
                True,
            ),
            None,
        )
    if "memory" not in input_map or input_map["memory"] is None:
        return (
            mcp_tool_text_result(
                _lang_text(
                    lang,
                    "缺少 memory 字段：传入整理后的完整记忆，传空字符串清空。",
                    "memory is missing. Pass the complete memory, or an empty string to clear it.",
                ),
                True,
            ),
            None,
        )
    value = input_map["memory"]
    if not isinstance(value, str):
        return (
            mcp_tool_text_result(_lang_text(lang, "memory 必须是字符串。", "memory must be a string."), True),
            None,
        )
    memory = value.strip()
    if len(memory) > AssistantPreferencesMemoryMax:
        return (
            mcp_tool_text_result(
                _lang_text(
                    lang,
                    f"记忆最多 {AssistantPreferencesMemoryMax} 字，请精简后重新保存。",
                    f"Memory cannot exceed {AssistantPreferencesMemoryMax} characters. Shorten it and save again.",
                ),
                True,
            ),
            None,
        )
    user_id = int(_get(session, "user_id", "UserID", default=0) or 0)
    try:
        await _call_repo_user(handler, "put_assistant_memory", "PutAssistantMemory", args=(user_id, memory))
    except Exception as exc:
        return (
            mcp_tool_text_result(
                _lang_text(lang, "保存记忆失败：", "Could not save memory: ") + str(exc),
                True,
            ),
            None,
        )
    try:
        from hhcortex.httpapi.agent_tool_session import log_agent_tool_event

        log_agent_tool_event(
            "call",
            "mode=" + str(_get(session, "mode", "Mode", default="")),
            "tool=" + ASSISTANT_MEMORY_TOOL,
            "ok=1",
        )
    except Exception:
        pass
    if memory == "":
        return mcp_tool_text_result(_lang_text(lang, "记忆已清空。", "Memory cleared."), False), None
    return mcp_tool_text_result(_lang_text(lang, "记忆已保存。", "Memory saved."), False), None


memoryToolOffered = memory_tool_offered
memoryToolDescriptor = memory_tool_descriptor
saveMemory = save_memory


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "assistantMemoryTool",
    "memoryToolDescriptor",
    "memoryToolOffered",
    "memory_tool_descriptor",
    "memory_tool_offered",
    "register_routes",
    "saveMemory",
    "save_memory",
]