"""Knowledge evidence extraction from JSON and Markdown tool results."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.models import KnowledgeEvidence

MAX_KNOWLEDGE_READ_TARGETS = 5


@dataclass
class KnowledgeParentMeta:
    conn_id: str = ""
    source_id: str = ""
    source_name: str = ""
    doc_id: str = ""
    title: str = ""
    file_name: str = ""


def _append_unique_strings(dst: list[str], items: list[str]) -> list[str]:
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


def _rule_attr(rule: Any, name: str) -> list[str]:
    if rule is None:
        return []
    value = getattr(rule, name, None)
    if not value:
        return []
    return list(value)


def extract_evidences(
    raw: str, default_conn_id: str
) -> tuple[list[str], list[KnowledgeEvidence], bool, int]:
    return extract_evidences_with_rule(raw, default_conn_id, None)


def extract_evidences_with_rule(
    raw: str,
    default_conn_id: str,
    rule: Any,
) -> tuple[list[str], list[KnowledgeEvidence], bool, int]:
    raw = (raw or "").strip()
    if not raw:
        return [], [], False, -1
    targets: list[str] = []
    seen_targets: set[str] = set()

    def add_target(s: str) -> None:
        s = clip_catalog_text(s, 120)
        if not s or s in seen_targets:
            return
        seen_targets.add(s)
        if len(targets) < MAX_KNOWLEDGE_READ_TARGETS:
            targets.append(s)

    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        parsed = None
        is_json = False
    else:
        is_json = True
    if is_json:
        evidences: list[KnowledgeEvidence] = []
        list_count = collect_knowledge_evidences_from_json(
            parsed, add_target, evidences, default_conn_id, KnowledgeParentMeta(conn_id=default_conn_id), rule
        )
        return targets, evidences, True, list_count
    for line in raw.split("\n"):
        line = line.strip()
        if not line or "[[knowledge:" in line:
            continue
        title = extract_markdown_knowledge_target(line)
        if title:
            add_target(title)
    return targets, [], False, -1


def extract_knowledge_meta_from_map(m: dict[str, Any], rule: Any) -> KnowledgeParentMeta:
    def str_val(*keys: str) -> str:
        for k in keys:
            v = m.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    source_keys = ["source", "source_id", "knowledge_base_id", "kb_id", "dataset_id", "space_id"]
    doc_id_keys = ["document_id", "doc_id", "file_id", "knowledge_id", "page_id", "path", "uri", "url", "id"]
    title_keys = ["title", "knowledge_title", "document_title", "doc_title", "document_keyword", "name"]
    file_name_keys = ["file_name", "filename", "doc_name", "document_name", "document_keyword"]
    if rule is not None:
        if _rule_attr(rule, "source_id_keys"):
            source_keys = _append_unique_strings(list(_rule_attr(rule, "source_id_keys")), source_keys)
        if _rule_attr(rule, "doc_id_keys"):
            doc_id_keys = _append_unique_strings(list(_rule_attr(rule, "doc_id_keys")), doc_id_keys)
        if _rule_attr(rule, "title_keys"):
            title_keys = _append_unique_strings(list(_rule_attr(rule, "title_keys")), title_keys)
        if _rule_attr(rule, "file_name_keys"):
            file_name_keys = _append_unique_strings(list(_rule_attr(rule, "file_name_keys")), file_name_keys)
    source_id = str_val(*source_keys)
    doc_id = str_val(*doc_id_keys)
    conn_id = str_val("connection_id", "connectionId", "connector_id", "connectorId")
    if not conn_id and "::" in source_id:
        conn_id = source_id.split("::", 1)[0]
    if not conn_id and "::" in doc_id:
        conn_id = doc_id.split("::", 1)[0]
    return KnowledgeParentMeta(
        conn_id=conn_id,
        source_id=source_id,
        source_name=str_val("source_name", "knowledge_base_name", "kb_name", "dataset_name", "space_name"),
        doc_id=doc_id,
        title=str_val(*title_keys),
        file_name=str_val(*file_name_keys),
    )


def merge_knowledge_meta(parent: KnowledgeParentMeta, self_meta: KnowledgeParentMeta) -> KnowledgeParentMeta:
    def first(*vals: str) -> str:
        for v in vals:
            if (v or "").strip():
                return v.strip()
        return ""

    return KnowledgeParentMeta(
        conn_id=first(self_meta.conn_id, parent.conn_id),
        source_id=first(self_meta.source_id, parent.source_id),
        source_name=first(self_meta.source_name, parent.source_name),
        doc_id=first(self_meta.doc_id, parent.doc_id),
        title=first(self_meta.title, parent.title),
        file_name=first(self_meta.file_name, parent.file_name),
    )


def json_int_val(v: Any) -> tuple[int, bool]:
    if isinstance(v, bool):
        return 0, False
    if isinstance(v, int):
        return int(v), True
    if isinstance(v, float):
        return int(v), True
    return 0, False


def summarize_chunks_locator(chunks: list[Any]) -> str:
    min_idx = 0
    max_idx = 0
    has_idx = False
    for item in chunks:
        if not isinstance(item, dict):
            continue
        idx, ok = json_int_val(item.get("chunk_index"))
        if not ok:
            continue
        if not has_idx:
            min_idx = max_idx = idx
            has_idx = True
            continue
        min_idx = min(min_idx, idx)
        max_idx = max(max_idx, idx)
    if not has_idx:
        return ""
    if min_idx == max_idx:
        return f"#chunk-{min_idx}"
    return f"#chunk-{min_idx}..#chunk-{max_idx}"


def has_explicit_doc_parent_meta(m: dict[str, Any]) -> bool:
    for k in (
        "document_id",
        "doc_id",
        "file_id",
        "knowledge_id",
        "path",
        "uri",
        "title",
        "knowledge_title",
        "document_title",
        "doc_title",
        "file_name",
        "filename",
        "doc_name",
        "document_name",
        "document_keyword",
    ):
        v = m.get(k)
        if isinstance(v, str) and v.strip():
            return True
    return False


def chunks_carry_doc_identity(chunks: list[Any]) -> bool:
    for item in chunks:
        if isinstance(item, dict) and has_explicit_doc_parent_meta(item):
            return True
    return False


def collect_knowledge_evidences_from_json(
    v: Any,
    add_target: Callable[[str], None],
    evidences: list[KnowledgeEvidence],
    default_conn_id: str,
    parent: KnowledgeParentMeta,
    rule: Any,
) -> int:
    if isinstance(v, list):
        for item in v:
            collect_knowledge_evidences_from_json(
                item, add_target, evidences, default_conn_id, parent, rule
            )
        return len(v)
    if isinstance(v, dict):
        self_meta = extract_knowledge_meta_from_map(v, rule)
        merged_meta = merge_knowledge_meta(parent, self_meta)
        if "chunks" in v and has_explicit_doc_parent_meta(v):
            chunks_raw = v.get("chunks")
            if isinstance(chunks_raw, list):
                if not chunks_raw:
                    return 0
                if not chunks_carry_doc_identity(chunks_raw):
                    ev = KnowledgeEvidence(
                        connection_id=merged_meta.conn_id or default_conn_id,
                        source_id=merged_meta.source_id,
                        source_name=clip_catalog_text(merged_meta.source_name, 120),
                        document_id=merged_meta.doc_id,
                        title=clip_catalog_text(merged_meta.title, 120),
                        file_name=clip_catalog_text(merged_meta.file_name, 120),
                        locator=summarize_chunks_locator(chunks_raw),
                    )
                    evidences.append(ev)
                    label = _first_non_empty(ev.file_name, ev.title, ev.document_id, ev.source_id)
                    if label:
                        add_target(label)
                    return len(chunks_raw)
        child_parent = KnowledgeParentMeta(
            conn_id=merged_meta.conn_id or default_conn_id,
            source_id=merged_meta.source_id,
            source_name=merged_meta.source_name,
        )
        container_keys = [
            "results",
            "documents",
            "chunks",
            "items",
            "knowledge_bases",
            "sources",
            "pages",
            "hits",
            "file_list",
            "files",
            "docs",
            "list",
            "records",
        ]
        if rule is not None and _rule_attr(rule, "list_keys"):
            container_keys = _append_unique_strings(list(_rule_attr(rule, "list_keys")), container_keys)
        list_count = -1
        for key in container_keys:
            if key in v:
                sub = v.get(key)
                if isinstance(sub, list):
                    if list_count < 0 or len(sub) > list_count:
                        list_count = len(sub)
                    for item in sub:
                        collect_knowledge_evidences_from_json(
                            item, add_target, evidences, default_conn_id, child_parent, rule
                        )
        if "data" in v:
            sub = v.get("data")
            if isinstance(sub, list):
                if list_count < 0 or len(sub) > list_count:
                    list_count = len(sub)
                for item in sub:
                    collect_knowledge_evidences_from_json(
                        item, add_target, evidences, default_conn_id, child_parent, rule
                    )
            elif isinstance(sub, dict):
                sub_count = collect_knowledge_evidences_from_json(
                    sub, add_target, evidences, default_conn_id, merged_meta, rule
                )
                if list_count < 0 and sub_count >= 0:
                    list_count = sub_count
        if list_count >= 0:
            return list_count
        ev, ok = build_knowledge_evidence_from_map(v, default_conn_id, parent, rule)
        if ok:
            evidences.append(ev)
            label = _first_non_empty(ev.file_name, ev.title, ev.document_id, ev.source_id)
            if label:
                add_target(label)
            return 1
    return -1


def build_knowledge_evidence_from_map(
    m: dict[str, Any], default_conn_id: str, parent: KnowledgeParentMeta, rule: Any
) -> tuple[KnowledgeEvidence, bool]:
    meta = merge_knowledge_meta(parent, extract_knowledge_meta_from_map(m, rule))
    if not meta.title and not meta.file_name and not meta.doc_id and not meta.source_id:
        return KnowledgeEvidence(), False
    locator = ""
    raw_locator = m.get("locator")
    if isinstance(raw_locator, str) and raw_locator.strip():
        locator = raw_locator.strip()
    if not locator:
        chunk_idx, ok_c = json_int_val(m.get("chunk_index"))
        if ok_c:
            locator = f"#chunk-{chunk_idx}"
        else:
            start, ok_s = json_int_val(m.get("start_line"))
            if ok_s:
                end, ok_e = json_int_val(m.get("end_line"))
                if ok_e and (start > 0 or end > 0):
                    locator = f"L{start}-L{end}"
    return (
        KnowledgeEvidence(
            connection_id=meta.conn_id or default_conn_id,
            source_id=meta.source_id,
            source_name=clip_catalog_text(meta.source_name, 120),
            document_id=meta.doc_id,
            title=clip_catalog_text(meta.title, 120),
            file_name=clip_catalog_text(meta.file_name, 120),
            locator=locator,
        ),
        True,
    )


def extract_markdown_knowledge_target(line: str) -> str:
    if line.startswith("#"):
        heading = line.lstrip("#").strip()
        heading = trim_ordered_list_prefix(heading)
        if heading:
            return heading
    cleaned = line.lstrip("-*• ").strip()
    cleaned = cleaned.replace("**", "")
    lower = cleaned.lower()
    for prefix in (
        "title:",
        "title：",
        "标题:",
        "标题：",
        "knowledge_title:",
        "knowledge_title：",
        "document_title:",
        "document_title：",
        "document:",
        "document：",
        "文档:",
        "文档：",
        "file:",
        "file：",
        "文件:",
        "文件：",
        "path:",
        "path：",
        "路径:",
        "路径：",
        "knowledge_id:",
        "knowledge_id：",
        "document_id:",
        "document_id：",
    ):
        if lower.startswith(prefix):
            val = cleaned[len(prefix) :].strip()
            if val:
                return val
    return ""


def trim_ordered_list_prefix(s: str) -> str:
    s = (s or "").strip()
    i = 0
    while i < len(s) and "0" <= s[i] <= "9":
        i += 1
    if i > 0 and i < len(s):
        rest = s[i:]
        for sep in (".", ")", "、"):
            if rest.startswith(sep):
                return rest[len(sep) :].strip()
    return s


def extract_catalog_titles(raw: str, limit: int) -> list[str]:
    raw = (raw or "").strip()
    if not raw or limit <= 0:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def add(s: str) -> None:
        s = s.strip()
        if not s or s in seen or len(out) >= limit:
            return
        seen.add(s)
        out.append(clip_catalog_text(s, 80))

    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        parsed = None
        parsed_ok = False
    else:
        parsed_ok = True
    if parsed_ok:
        collect_catalog_titles_from_json(parsed, add)
        if out:
            return out
    for line in raw.split("\n"):
        line = line.strip().lstrip("-*•0123456789. ")
        if line and not line.startswith("{") and not line.startswith("["):
            add(line)
        if len(out) >= limit:
            break
    return out


def collect_catalog_titles_from_json(v: Any, add: Callable[[str], None]) -> None:
    if isinstance(v, list):
        for item in v:
            collect_catalog_titles_from_json(item, add)
    elif isinstance(v, dict):
        for key in ("file_name", "filename", "doc_name", "title", "name", "id"):
            s = v.get(key)
            if isinstance(s, str) and s.strip():
                desc = v.get("description")
                if isinstance(desc, str) and desc.strip() and key != "description":
                    add(s + " (" + clip_catalog_text(desc.strip(), 40) + ")")
                else:
                    add(s)
                break
        for key in ("documents", "items", "knowledge_bases", "sources", "data", "results"):
            if key in v:
                collect_catalog_titles_from_json(v.get(key), add)


def extract_catalog_base_ids(raw: str, limit: int) -> list[str]:
    try:
        parsed = json.loads((raw or "").strip())
    except (ValueError, TypeError):
        return []
    if limit <= 0:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def walk(v: Any) -> None:
        if len(out) >= limit:
            return
        if isinstance(v, list):
            for item in v:
                walk(item)
        elif isinstance(v, dict):
            id_val = v.get("id")
            if isinstance(id_val, str):
                id_val = id_val.strip()
                if id_val and id_val not in seen:
                    seen.add(id_val)
                    out.append(id_val)
            for key in ("knowledge_bases", "items", "data", "results"):
                if key in v:
                    walk(v.get(key))

    walk(parsed)
    return out


def clip_catalog_text(s: str, max_runes: int) -> str:
    s = " ".join((" ".join((s or "").split())).split())
    runes = list(s)
    if len(runes) <= max_runes:
        return s
    return "".join(runes[:max_runes]) + "…"


def escape_xml_text(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def append_unique_catalog_items(dst: list[str], src: list[str], limit: int) -> list[str]:
    seen = set(dst)
    for s in src:
        if len(dst) >= limit:
            break
        if not s or s in seen:
            continue
        seen.add(s)
        dst.append(s)
    return dst


def _first_non_empty(*values: str) -> str:
    for value in values:
        if (value or "").strip():
            return value.strip()
    return ""


def _go_float_str(v: float) -> str:
    if math.isnan(v):
        return "NaN"
    if v == float("inf"):
        return "+Inf"
    if v == float("-inf"):
        return "-Inf"
    if v == int(v) and abs(v) < 1e21:
        return str(int(v))
    return repr(v)


def arg_string(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return _go_float_str(v)
    if isinstance(v, list):
        return "[" + " ".join(arg_string(item) for item in v) + "]"
    if isinstance(v, dict):
        return "map[" + " ".join(f"{k}:{arg_string(val)}" for k, val in sorted(v.items())) + "]"
    return str(v)


def arg_string_list(v: Any) -> list[str]:
    if isinstance(v, list | tuple):
        return [item for item in v if isinstance(item, str)]
    if isinstance(v, str):
        if not v.strip():
            return []
        return v.split(",")
    return []


def arg_int(v: Any, fallback: int) -> int:
    if isinstance(v, bool):
        return fallback
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    return fallback


__all__ = [
    "MAX_KNOWLEDGE_READ_TARGETS",
    "KnowledgeParentMeta",
    "append_unique_catalog_items",
    "arg_int",
    "arg_string",
    "arg_string_list",
    "build_knowledge_evidence_from_map",
    "chunks_carry_doc_identity",
    "clip_catalog_text",
    "collect_catalog_titles_from_json",
    "collect_knowledge_evidences_from_json",
    "escape_xml_text",
    "extract_catalog_base_ids",
    "extract_catalog_titles",
    "extract_evidences",
    "extract_evidences_with_rule",
    "extract_knowledge_meta_from_map",
    "extract_markdown_knowledge_target",
    "has_explicit_doc_parent_meta",
    "json_int_val",
    "merge_knowledge_meta",
    "summarize_chunks_locator",
    "trim_ordered_list_prefix",
]