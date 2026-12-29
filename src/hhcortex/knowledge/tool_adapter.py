"""Knowledge tool role classification and read-evidence enrichment."""

from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from hhcortex.domain import knowledge_ref
from hhcortex.domain.constants import (
    KnowledgeStatusEmpty,
    KnowledgeStatusHit,
    KnowledgeStatusUnavailable,
    KnowledgeStatusUnstructured,
)
from hhcortex.domain.models import KnowledgeEvidence, KnowledgeRead

from .evidence import _first_non_empty as first_non_empty
from .evidence import arg_string, clip_catalog_text, trim_ordered_list_prefix

TOOL_ROLE_CATALOG = "catalog"
TOOL_ROLE_SEARCH = "search"
TOOL_ROLE_READ = "read"

DEFAULT_DOC_ID_ARG_KEYS = [
    "file_id",
    "doc_id",
    "document_id",
    "knowledge_id",
    "page_id",
    "path",
    "uri",
    "url",
    "id",
]

DEFAULT_TITLE_ARG_KEYS = [
    "title",
    "file_name",
    "filename",
    "doc_name",
    "document_name",
    "name",
]


@dataclass
class KnowledgeToolRule:
    tool: str = ""
    role: str = ""
    doc_id_args: list[str] = field(default_factory=list)
    title_args: list[str] = field(default_factory=list)
    list_keys: list[str] = field(default_factory=list)
    doc_id_keys: list[str] = field(default_factory=list)
    title_keys: list[str] = field(default_factory=list)
    file_name_keys: list[str] = field(default_factory=list)
    source_id_keys: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"tool": self.tool}
        if self.role:
            out["role"] = self.role
        if self.doc_id_args:
            out["docIdArgs"] = list(self.doc_id_args)
        if self.title_args:
            out["titleArgs"] = list(self.title_args)
        if self.list_keys:
            out["listKeys"] = list(self.list_keys)
        if self.doc_id_keys:
            out["docIdKeys"] = list(self.doc_id_keys)
        if self.title_keys:
            out["titleKeys"] = list(self.title_keys)
        if self.file_name_keys:
            out["fileNameKeys"] = list(self.file_name_keys)
        if self.source_id_keys:
            out["sourceIdKeys"] = list(self.source_id_keys)
        return out


BUILTIN_TOOL_RULES: list[KnowledgeToolRule] = [
    KnowledgeToolRule(
        tool="kb_fetch",
        role=TOOL_ROLE_READ,
        doc_id_args=["document_id", "doc_id", "knowledge_id", "path", "id"],
    ),
    KnowledgeToolRule(
        tool="read_document",
        role=TOOL_ROLE_READ,
        doc_id_args=["knowledge_id", "document_id", "doc_id", "path", "id"],
    ),
    KnowledgeToolRule(
        tool="get_content",
        role=TOOL_ROLE_READ,
        doc_id_args=["file_id", "doc_id", "document_id", "url", "path", "id"],
    ),
    KnowledgeToolRule(
        tool="smartcanvas.read",
        role=TOOL_ROLE_READ,
        doc_id_args=["file_id", "doc_id", "document_id", "url", "id"],
    ),
    KnowledgeToolRule(
        tool="sheet.get_cell_data",
        role=TOOL_ROLE_READ,
        doc_id_args=["file_id", "doc_id", "document_id", "url", "id"],
    ),
    KnowledgeToolRule(
        tool="manage.search_file",
        role=TOOL_ROLE_SEARCH,
        list_keys=["file_list", "files", "docs", "list"],
        doc_id_keys=["file_id", "doc_id", "url", "id"],
        title_keys=["file_name", "title", "name"],
        file_name_keys=["file_name", "name"],
    ),
    KnowledgeToolRule(
        tool="fetch-doc",
        role=TOOL_ROLE_READ,
        doc_id_args=["doc_id", "document_id", "file_id", "url", "id"],
    ),
    KnowledgeToolRule(
        tool="fetch_doc",
        role=TOOL_ROLE_READ,
        doc_id_args=["doc_id", "document_id", "file_id", "url", "id"],
    ),
    KnowledgeToolRule(
        tool="get_document",
        role=TOOL_ROLE_READ,
        doc_id_args=["document_id", "doc_id", "file_id", "url", "id"],
    ),
    KnowledgeToolRule(
        tool="read_page",
        role=TOOL_ROLE_READ,
        doc_id_args=["page_id", "doc_id", "document_id", "url", "id"],
    ),
    KnowledgeToolRule(
        tool="search-doc",
        role=TOOL_ROLE_SEARCH,
        list_keys=["docs", "files", "pages", "list"],
    ),
    KnowledgeToolRule(
        tool="search_doc",
        role=TOOL_ROLE_SEARCH,
        list_keys=["docs", "files", "pages", "list"],
    ),
]


def _decode_rule(raw: Any) -> KnowledgeToolRule | None:
    if not isinstance(raw, dict):
        return None

    def str_field(name: str) -> str:
        v = raw.get(name)
        if v is None:
            return ""
        if not isinstance(v, str):
            raise ValueError("bad string")
        return v

    def list_field(name: str) -> list[str]:
        v = raw.get(name)
        if v is None:
            return []
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ValueError("bad list")
        return list(v)

    try:
        return KnowledgeToolRule(
            tool=str_field("tool"),
            role=str_field("role"),
            doc_id_args=list_field("docIdArgs"),
            title_args=list_field("titleArgs"),
            list_keys=list_field("listKeys"),
            doc_id_keys=list_field("docIdKeys"),
            title_keys=list_field("titleKeys"),
            file_name_keys=list_field("fileNameKeys"),
            source_id_keys=list_field("sourceIdKeys"),
        )
    except ValueError:
        return None


def decode_tool_rules(raw: str) -> list[KnowledgeToolRule] | None:
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if parsed is None:
        return None
    if not isinstance(parsed, list):
        return None
    out: list[KnowledgeToolRule] = []
    for item in parsed:
        rule = _decode_rule(item)
        if rule is None:
            return None
        out.append(rule)
    return out


def resolve_knowledge_tool_rule(extra: dict[str, str] | None, tool_name: str) -> KnowledgeToolRule:
    tool_name = (tool_name or "").strip()
    out = KnowledgeToolRule()
    for r in BUILTIN_TOOL_RULES:
        if match_tool_rule_name(r.tool, tool_name):
            out = KnowledgeToolRule(
                tool=r.tool,
                role=r.role,
                doc_id_args=list(r.doc_id_args),
                title_args=list(r.title_args),
                list_keys=list(r.list_keys),
                doc_id_keys=list(r.doc_id_keys),
                title_keys=list(r.title_keys),
                file_name_keys=list(r.file_name_keys),
                source_id_keys=list(r.source_id_keys),
            )
            break
    raw = ((extra or {}).get("tool_rules") or "").strip()
    if raw:
        custom = decode_tool_rules(raw)
        if custom is not None:
            for r in custom:
                if match_tool_rule_name(r.tool, tool_name):
                    out = merge_tool_rules(out, r)
                    break
    if not out.role:
        if knowledge_ref.is_knowledge_catalog_tool(tool_name):
            out.role = TOOL_ROLE_CATALOG
        elif knowledge_ref.is_knowledge_read_tool(tool_name):
            out.role = TOOL_ROLE_READ
    if not out.tool:
        out.tool = tool_name
    return out


def match_tool_rule_name(pattern: str, tool_name: str) -> bool:
    pattern = (pattern or "").strip()
    if not pattern or not tool_name:
        return False
    if pattern == "*" or pattern.lower() == tool_name.lower():
        return True
    if pattern.endswith("*"):
        prefix = pattern[:-1].lower()
        return tool_name.lower().startswith(prefix)
    return False


def merge_tool_rules(base: KnowledgeToolRule, override: KnowledgeToolRule) -> KnowledgeToolRule:
    if override.tool:
        base.tool = override.tool
    if override.role:
        base.role = override.role
    if override.doc_id_args:
        base.doc_id_args = list(override.doc_id_args)
    if override.title_args:
        base.title_args = list(override.title_args)
    if override.list_keys:
        base.list_keys = append_unique_strings(base.list_keys, *override.list_keys)
    if override.doc_id_keys:
        base.doc_id_keys = append_unique_strings(base.doc_id_keys, *override.doc_id_keys)
    if override.title_keys:
        base.title_keys = append_unique_strings(base.title_keys, *override.title_keys)
    if override.file_name_keys:
        base.file_name_keys = append_unique_strings(base.file_name_keys, *override.file_name_keys)
    if override.source_id_keys:
        base.source_id_keys = append_unique_strings(base.source_id_keys, *override.source_id_keys)
    return base


def append_unique_strings(dst: list[str], *items: str) -> list[str]:
    seen: set[str] = set()
    for s in dst:
        s = (s or "").strip()
        if s:
            seen.add(s)
    for s in items:
        s = (s or "").strip()
        if s and s not in seen:
            seen.add(s)
            dst.append(s)
    return dst


def enrich_read_evidences(
    read: KnowledgeRead | None,
    text: str,
    args: dict[str, Any],
    rule: KnowledgeToolRule,
    prior_reads: list[KnowledgeRead],
    default_conn_id: str,
) -> None:
    if read is None or rule.role == TOOL_ROLE_CATALOG or knowledge_ref.is_knowledge_catalog_tool(read.tool):
        return
    if read.status in (KnowledgeStatusUnavailable, KnowledgeStatusEmpty):
        return
    if read.evidences:
        for ev in read.evidences:
            if not ev.title and not ev.file_name and ev.document_id:
                matched, ok = find_prior_evidence_by_doc_id(prior_reads, read.server_id, ev.document_id)
                if ok:
                    merge_evidence_meta(ev, matched)
        return
    keys = append_unique_strings(list(rule.doc_id_args), *DEFAULT_DOC_ID_ARG_KEYS)
    doc_id = first_arg_string(args, *keys)
    keys = append_unique_strings(list(rule.title_args), *DEFAULT_TITLE_ARG_KEYS)
    arg_title = first_arg_string(args, *keys)
    if rule.role != TOOL_ROLE_READ and not doc_id and not arg_title:
        return
    ev = KnowledgeEvidence(
        connection_id=first_non_empty(read.server_id, default_conn_id),
        document_id=doc_id,
        title=clip_catalog_text(arg_title, 120),
    )
    if doc_id:
        matched, ok = find_prior_evidence_by_doc_id(prior_reads, read.server_id, doc_id)
        if ok:
            merge_evidence_meta(ev, matched)
    if not ev.title and not ev.file_name:
        if read.targets:
            ev.title = clip_catalog_text(read.targets[0], 120)
        else:
            heading = extract_first_markdown_heading(text)
            if heading:
                ev.title = clip_catalog_text(heading, 120)
    if not ev.title and not ev.file_name and doc_id:
        ev.title = clip_catalog_text(readable_doc_label_from_id(doc_id), 120)
    if not ev.title and not ev.file_name and not ev.document_id:
        return
    read.evidences = [ev]
    if read.status == KnowledgeStatusUnstructured:
        read.status = KnowledgeStatusHit


def first_arg_string(args: dict[str, Any], *keys: str) -> str:
    for k in keys:
        if k in args:
            s = (arg_string(args.get(k)) or "").strip()
            if s:
                return s
    return ""


def find_prior_evidence_by_doc_id(
    prior_reads: list[KnowledgeRead], server_id: str, doc_id: str
) -> tuple[KnowledgeEvidence, bool]:
    target = normalize_doc_id_for_match(doc_id)
    if not target:
        return KnowledgeEvidence(), False
    for r in reversed(prior_reads or []):
        if server_id and r.server_id and r.server_id != server_id:
            continue
        for ev in r.evidences:
            if normalize_doc_id_for_match(ev.document_id) == target:
                return ev, True
            if (
                ev.document_id
                and (target in ev.document_id or normalize_doc_id_for_match(ev.document_id) in target)
                and len(target) >= 6
                and len(normalize_doc_id_for_match(ev.document_id)) >= 6
            ):
                return ev, True
    return KnowledgeEvidence(), False


def normalize_doc_id_for_match(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        try:
            u = urlsplit(raw)
        except ValueError:
            u = None
        if u is not None:
            p = (u.path or "").strip("/")
            if p:
                return posixpath.basename(p).lower()
    return raw.lower()


def merge_evidence_meta(dst: KnowledgeEvidence, src: KnowledgeEvidence) -> None:
    if not dst.source_id:
        dst.source_id = src.source_id
    if not dst.source_name:
        dst.source_name = src.source_name
    if not dst.document_id:
        dst.document_id = src.document_id
    if not dst.title:
        dst.title = src.title
    if not dst.file_name:
        dst.file_name = src.file_name


def extract_first_markdown_heading(raw: str) -> str:
    for line in (raw or "").split("\n"):
        line = line.strip()
        if line.startswith("#"):
            h = trim_ordered_list_prefix(line.lstrip("#").strip())
            if h:
                return h
    return ""


def readable_doc_label_from_id(doc_id: str) -> str:
    doc_id = (doc_id or "").strip()
    if doc_id.startswith(("http://", "https://")):
        try:
            u = urlsplit(doc_id)
        except ValueError:
            u = None
        if u is not None:
            p = (u.path or "").rstrip("/")
            base = posixpath.basename(p) if p else "."
            base = base.strip("/")
            if base and base != ".":
                return base
    return doc_id


__all__ = [
    "BUILTIN_TOOL_RULES",
    "DEFAULT_DOC_ID_ARG_KEYS",
    "DEFAULT_TITLE_ARG_KEYS",
    "TOOL_ROLE_CATALOG",
    "TOOL_ROLE_READ",
    "TOOL_ROLE_SEARCH",
    "KnowledgeToolRule",
    "append_unique_strings",
    "decode_tool_rules",
    "enrich_read_evidences",
    "extract_first_markdown_heading",
    "find_prior_evidence_by_doc_id",
    "first_arg_string",
    "match_tool_rule_name",
    "merge_evidence_meta",
    "merge_tool_rules",
    "normalize_doc_id_for_match",
    "readable_doc_label_from_id",
    "resolve_knowledge_tool_rule",
]