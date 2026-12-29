"""Knowledge reference helpers shared with agent/prompt domains."""

from __future__ import annotations

import hashlib
from typing import Any


def knowledge_tool_namespace(connector_id: str) -> str:
    digest = hashlib.sha256((connector_id or "").strip().encode("utf-8")).digest()
    return "kb_" + digest[:6].hex()


def _service_of(server_or_handler: Any) -> Any:
    if server_or_handler is None:
        return None
    method = getattr(server_or_handler, "service", None)
    if callable(method):
        try:
            return method()
        except Exception:
            return None
    return None


async def knowledge_server_meta(server_or_handler: Any, owner_user_id: int, connector_id: str) -> tuple[str, str]:
    svc = _service_of(server_or_handler)
    if svc is not None:
        conn = await svc.get_connector(owner_user_id, connector_id)
        if conn is not None:
            name = conn.name.strip() if isinstance(conn.name, str) else conn.name
            return (name or conn.id), conn.type
    return connector_id, ""


_ALWAYS_SEARCH_OR_READ = {
    "kb_search",
    "kb_fetch",
    "kb_list_sources",
    "search_knowledge",
    "read_document",
    "list_documents",
    "list_knowledge_bases",
    "grep_chunks",
}


def is_knowledge_search_or_read_tool(upstream_name: str) -> bool:
    if upstream_name in _ALWAYS_SEARCH_OR_READ:
        return True
    return "search" in upstream_name or "read" in upstream_name or "fetch" in upstream_name


def knowledge_tool_description(
    conn_name: str, conn_type: str, connector_id: str, upstream_name: str, raw_desc: str
) -> str:
    label = (conn_name or "").strip() or connector_id
    header = "[个人知识库：" + label
    typ = (conn_type or "").strip()
    if typ:
        header += " (" + typ + ")"
    header += "]"
    desc = (raw_desc or "").strip()
    if desc:
        desc = header + " · " + desc
    else:
        desc = header + " · " + upstream_name
    if is_knowledge_search_or_read_tool(upstream_name):
        desc += "；涉及个人档案、团队规范、项目架构、排障或内部事实时优先调用；寒暄或纯通用知识无需调用。"
    return desc


def is_knowledge_search_or_read_tool_alias(upstream_name: str) -> bool:
    return is_knowledge_search_or_read_tool(upstream_name)


async def knowledge_reference_prompt_context(
    ctx: Any, server_or_handler: Any, uid: int, refs: list[Any]
) -> str:
    if not refs or server_or_handler is None:
        return ""
    try:
        from hhcortex.domain.constants import KnowledgeLookupInstruction
    except Exception:
        KnowledgeLookupInstruction = ""
    get_exec = getattr(server_or_handler, "executor", None)
    if not callable(get_exec):
        return KnowledgeLookupInstruction
    try:
        exec_ = get_exec()
    except Exception:
        exec_ = None
    if exec_ is None:
        return KnowledgeLookupInstruction
    catalog = await exec_.build_catalog_xml(
        ctx,
        uid,
        refs,
        "chat",
        lambda conn, tool_name: knowledge_tool_namespace(conn.id) + "__" + tool_name,
    )
    if not catalog:
        return KnowledgeLookupInstruction
    return KnowledgeLookupInstruction + "\n" + catalog


knowledgeToolNamespace = knowledge_tool_namespace
knowledgeToolDescription = knowledge_tool_description
isKnowledgeSearchOrReadTool = is_knowledge_search_or_read_tool
knowledgeReferencePromptContext = knowledge_reference_prompt_context

__all__ = [
    "isKnowledgeSearchOrReadTool",
    "is_knowledge_search_or_read_tool",
    "knowledgeReferencePromptContext",
    "knowledgeToolDescription",
    "knowledgeToolNamespace",
    "knowledge_reference_prompt_context",
    "knowledge_server_meta",
    "knowledge_tool_description",
    "knowledge_tool_namespace",
]