"""Knowledge references, citation markers and read attribution."""

from __future__ import annotations

import re

from .constants import (
    KnowledgeStatusHit,
    KnowledgeStatusPartial,
    KnowledgeStatusUnstructured,
)
from .models import (
    KnowledgeCitationSource,
    KnowledgeRead,
    KnowledgeRef,
    WorkflowDefinition,
)
from .user import DomainError

_knowledge_citation_marker_re = re.compile(r"[ \t]*\[\[knowledge:[A-Za-z0-9_.-]+\]\]")

_CATALOG_TOOLS = {
    "list_knowledge_bases",
    "kb_list_sources",
    "list_documents",
    "kb_get_source",
}
_READ_TOOLS = {
    "read_document",
    "kb_fetch",
    "get_content",
    "fetch-doc",
    "fetch_doc",
    "get_document",
    "read_page",
}
_CITABLE_STATUSES = {
    KnowledgeStatusHit,
    KnowledgeStatusPartial,
    KnowledgeStatusUnstructured,
    "已返回",
}


def validate_knowledge_refs(refs: list[KnowledgeRef] | None) -> None:
    seen: set[str] = set()
    for ref in refs or []:
        if (
            (ref.connector_id or "").strip() == ""
            or (ref.connector_id or "").strip() != ref.connector_id
            or ref.connector_id in seen
        ):
            raise DomainError("知识连接器标识为空或重复")
        seen.add(ref.connector_id)
        if ref.mode == "all":
            if len(ref.sources) > 0:
                raise DomainError("全部范围不能同时指定来源")
        elif ref.mode == "allowlist":
            if len(ref.sources) == 0:
                raise DomainError("指定范围至少需要一个来源")
        else:
            raise DomainError("无效的知识库范围模式")
        for source in ref.sources:
            if (source or "").strip() == "":
                raise DomainError("知识库标识不能为空")


def validate_workflow_knowledge(workflow: WorkflowDefinition) -> None:
    for node in workflow.nodes:
        if len(node.knowledge_refs) > 0 and node.type != "agent":
            raise DomainError("仅 Agent 节点可关联知识库")
        validate_knowledge_refs(node.knowledge_refs)


def is_knowledge_catalog_tool(tool: str) -> bool:
    """Whether tool only lists knowledge bases or catalogues, not contents."""
    return (tool or "").strip() in _CATALOG_TOOLS


def is_knowledge_read_tool(tool: str) -> bool:
    """Whether tool reads document contents directly."""
    return (tool or "").strip() in _READ_TOOLS


def is_knowledge_citable_status(status: str) -> bool:
    """Whether a read status represents citable content."""
    return status in _CITABLE_STATUSES


def _append_unique_citation_label(dst: list[str], label: str) -> None:
    label = (label or "").strip()
    if label == "":
        return
    if label not in dst:
        dst.append(label)


def _fence_opening(trimmed: str) -> tuple[str, int] | None:
    """Return (fence char, run length) when trimmed starts a fenced code block."""
    if len(trimmed) < 3 or trimmed[0] not in ("`", "~"):
        return None
    ch = trimmed[0]
    cnt = 0
    while cnt < len(trimmed) and trimmed[cnt] == ch:
        cnt += 1
    if cnt >= 3 and (ch == "~" or "`" not in trimmed[cnt:]):
        return ch, cnt
    return None


def _fence_close(trimmed: str, fence_char: str, fence_len: int) -> tuple[str, int] | None:
    """Return cleared (fence char, run length) when trimmed closes the fence."""
    if not trimmed or trimmed[0] != fence_char:
        return None
    cnt = 0
    while cnt < len(trimmed) and trimmed[cnt] == fence_char:
        cnt += 1
    if cnt >= fence_len and trimmed[cnt:].strip() == "":
        return "", 0
    return None


def strip_inline_code_spans(line: str) -> str:
    if "`" not in line:
        return line
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] != "`":
            out.append(line[i])
            i += 1
            continue
        tick_len = 0
        while i + tick_len < n and line[i + tick_len] == "`":
            tick_len += 1
        close_idx = -1
        j = i + tick_len
        while j < n:
            if line[j] != "`":
                j += 1
                continue
            close_len = 0
            while j + close_len < n and line[j + close_len] == "`":
                close_len += 1
            if close_len == tick_len:
                close_idx = j + close_len
                break
            j += close_len
        if close_idx >= 0:
            out.append(" ")
            i = close_idx
        else:
            out.append(line[i : i + tick_len])
            i += tick_len
    return "".join(out)


def strip_markdown_code(text: str) -> str:
    """Blank out fenced code blocks and inline code spans so example markers
    inside code snippets are never counted as real citations."""
    if "`" not in text and "~" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for i, line in enumerate(lines):
        trimmed = line.lstrip(" ")
        leading_spaces = len(line) - len(trimmed)
        if fence_char == "":
            if leading_spaces <= 3:
                opening = _fence_opening(trimmed)
                if opening is not None:
                    fence_char, fence_len = opening
                    continue
            if i > 0:
                out.append("\n")
            out.append(strip_inline_code_spans(line))
        elif leading_spaces <= 3:
            closing = _fence_close(trimmed, fence_char, fence_len)
            if closing is not None:
                fence_char, fence_len = closing
    return "".join(out)


def mark_knowledge_read_cited(read: KnowledgeRead | None, *contents: str) -> bool:
    sources = [KnowledgeCitationSource(label="", content=content) for content in contents]
    return mark_knowledge_read_cited_sources(read, sources)


def mark_knowledge_read_cited_sources(
    read: KnowledgeRead | None, sources: list[KnowledgeCitationSource]
) -> bool:
    """Mark evidence and call citation flags for markers found outside code."""
    if read is None or not is_knowledge_citable_status(read.status):
        return False
    cleaned = [
        KnowledgeCitationSource(label=source.label, content=strip_markdown_code(source.content or ""))
        for source in sources
    ]
    any_evidence_cited = False
    for evidence in read.evidences:
        ev_id = (evidence.id or "").strip()
        if ev_id == "":
            continue
        marker = "[[knowledge:" + ev_id + "]]"
        for src in cleaned:
            if marker in src.content:
                evidence.cited = True
                any_evidence_cited = True
                _append_unique_citation_label(evidence.cited_in, src.label)
                _append_unique_citation_label(read.cited_in, src.label)
    call_cited = False
    read_id = (read.id or "").strip()
    if read_id != "":
        marker = "[[knowledge:" + read_id + "]]"
        for src in cleaned:
            if marker in src.content:
                call_cited = True
                _append_unique_citation_label(read.cited_in, src.label)
    if any_evidence_cited or call_cited:
        read.cited = True
    return read.cited


def has_knowledge_citation_markers(text: str) -> bool:
    """Whether text has any [[knowledge:<id>]] marker outside code."""
    return "[[knowledge:" in text and strip_knowledge_citation_markers(text) != text


def _strip_inline_knowledge_citations(line: str) -> str:
    if "[[knowledge:" not in line:
        return line
    if "`" not in line:
        return _knowledge_citation_marker_re.sub("", line)
    out: list[str] = []
    plain_start = 0
    i = 0
    n = len(line)
    while i < n:
        if line[i] != "`":
            i += 1
            continue
        tick_len = 0
        while i + tick_len < n and line[i + tick_len] == "`":
            tick_len += 1
        close_idx = -1
        j = i + tick_len
        while j < n:
            if line[j] != "`":
                j += 1
                continue
            close_len = 0
            while j + close_len < n and line[j + close_len] == "`":
                close_len += 1
            if close_len == tick_len:
                close_idx = j + close_len
                break
            j += close_len
        if close_idx >= 0:
            out.append(_knowledge_citation_marker_re.sub("", line[plain_start:i]))
            out.append(line[i:close_idx])
            i = close_idx
            plain_start = i
        else:
            i += tick_len
    out.append(_knowledge_citation_marker_re.sub("", line[plain_start:]))
    return "".join(out)


def strip_knowledge_citation_markers(text: str) -> str:
    """Remove [[knowledge:<id>]] markers outside code while keeping code intact."""
    if "[[knowledge:" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for i, line in enumerate(lines):
        if i > 0:
            out.append("\n")
        trimmed = line.lstrip(" ")
        leading_spaces = len(line) - len(trimmed)
        if fence_char == "":
            if leading_spaces <= 3:
                opening = _fence_opening(trimmed)
                if opening is not None:
                    fence_char, fence_len = opening
                    out.append(line)
                    continue
            out.append(_strip_inline_knowledge_citations(line))
        else:
            out.append(line)
            if leading_spaces <= 3:
                closing = _fence_close(trimmed, fence_char, fence_len)
                if closing is not None:
                    fence_char, fence_len = closing
    return "".join(out)


__all__ = [
    "has_knowledge_citation_markers",
    "is_knowledge_catalog_tool",
    "is_knowledge_citable_status",
    "is_knowledge_read_tool",
    "mark_knowledge_read_cited",
    "mark_knowledge_read_cited_sources",
    "strip_inline_code_spans",
    "strip_knowledge_citation_markers",
    "strip_markdown_code",
    "validate_knowledge_refs",
    "validate_workflow_knowledge",
]