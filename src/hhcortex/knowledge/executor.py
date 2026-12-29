"""Runtime read-only knowledge execution, citations and catalog XML."""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from hhcortex.domain import knowledge as domain_knowledge
from hhcortex.domain import knowledge_ref
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    KnowledgeCallOriginCatalogProbe,
    KnowledgeCallOriginModelTool,
    KnowledgeStatusHit,
    KnowledgeStatusUnavailable,
)
from hhcortex.mcpclient import Tool

from .connector import (
    ERR_CONNECTOR_NOT_FOUND,
    ConnectorError,
    SourceScope,
    first_non_empty,
    truncate_runes,
)
from .evidence import (
    append_unique_catalog_items,
    arg_string,
    clip_catalog_text,
    escape_xml_text,
    extract_catalog_base_ids,
    extract_catalog_titles,
)
from .tool_adapter import (
    TOOL_ROLE_CATALOG,
    TOOL_ROLE_READ,
    enrich_read_evidences,
    resolve_knowledge_tool_rule,
)

CATALOG_CACHE_TTL = 60.0
CATALOG_PROBE_WAIT = 2.0
CATALOG_MAX_RUNES = 1600
CATALOG_MAX_DOCS = 20
CATALOG_CACHE_MAX = 256

WEKNORA_TOOL_LIST_KNOWLEDGE_BASES = "list_knowledge_bases"
WEKNORA_TOOL_SEARCH_KNOWLEDGE = "search_knowledge"
WEKNORA_TOOL_LIST_DOCUMENTS = "list_documents"
WEKNORA_TOOL_READ_DOCUMENT = "read_document"
TOOL_LIST_SOURCES = "kb_list_sources"


@dataclass
class _CatalogEntry:
    xml: str
    expires_at: float


class Executor:
    def __init__(self, svc: Any) -> None:
        self.svc = svc
        self.catalog: dict[str, _CatalogEntry] = {}
        self.inflight: dict[str, asyncio.Future[str]] = {}

    def service(self) -> Any:
        return self.svc if self is not None else None

    def reset_catalog_cache_for_test(self) -> None:
        self.catalog = {}
        self.inflight = {}

    async def reference_tools(
        self, ctx: Any, owner_user_id: int, ref: domain_models.KnowledgeRef
    ) -> tuple[domain_models.KnowledgeConnector, list[Tool]]:
        knowledge_ref.validate_knowledge_refs([ref])
        if self.svc is None:
            raise ConnectorError(ERR_CONNECTOR_NOT_FOUND)
        meta, conn = await self.svc.resolve_enabled_connector(owner_user_id, ref.connector_id)
        tools = await conn.tools(ctx)
        return meta, list(tools or [])

    async def tool_may_write(
        self, ctx: Any, owner_user_id: int, ref: domain_models.KnowledgeRef, tool_name: str
    ) -> bool:
        from .connector_mcp import is_knowledge_tool_may_write

        tool_name = (tool_name or "").strip()
        if not tool_name:
            return False
        try:
            _meta, tools = await self.reference_tools(ctx, owner_user_id, ref)
            for t in tools:
                if getattr(t, "name", "") == tool_name:
                    return is_knowledge_tool_may_write(t)
        except Exception:
            pass
        return is_knowledge_tool_may_write(Tool(name=tool_name))

    async def execute_reference_tool(
        self,
        ctx: Any,
        owner_user_id: int,
        ref: domain_models.KnowledgeRef,
        tool: str,
        args: dict[str, Any] | None,
        origin: str,
    ) -> tuple[domain_models.KnowledgeRead, str]:
        return await self.execute_reference_tool_with_history(
            ctx, owner_user_id, ref, tool, args, origin, None
        )

    async def execute_reference_tool_with_history(
        self,
        ctx: Any,
        owner_user_id: int,
        ref: domain_models.KnowledgeRef,
        tool: str,
        args: dict[str, Any] | None,
        origin: str,
        prior_reads: list[domain_models.KnowledgeRead] | None,
    ) -> tuple[domain_models.KnowledgeRead, str]:
        if not origin:
            origin = KnowledgeCallOriginModelTool
        args = args or {}
        read = domain_models.KnowledgeRead(
            id=secrets_text(),
            origin=origin,
            server_id=ref.connector_id,
            tool=(tool or "").strip(),
            query=knowledge_call_query_summary(args),
            status=KnowledgeStatusUnavailable,
        )
        try:
            knowledge_ref.validate_knowledge_refs([ref])
        except Exception as exc:
            read.warning = clip_catalog_text(str(exc), 200)
            raise
        if self.svc is None:
            read.warning = ERR_CONNECTOR_NOT_FOUND
            raise ConnectorError(ERR_CONNECTOR_NOT_FOUND)
        try:
            meta, conn = await self.svc.resolve_enabled_connector(owner_user_id, ref.connector_id)
        except Exception as exc:
            read.warning = clip_catalog_text(str(exc), 200)
            raise
        read.server_id = meta.id
        rule = resolve_knowledge_tool_rule(meta.config.extra, read.tool)
        read.read_full = rule.role == TOOL_ROLE_READ or knowledge_ref.is_knowledge_read_tool(read.tool)
        scope = SourceScope(mode=ref.mode, sources=list(ref.sources or []))
        res = None
        call_err: Exception | None = None
        try:
            res = await conn.call_tool(ctx, read.tool, args, scope)
        except Exception as exc:
            call_err = exc
            res = getattr(exc, "result", None)
        if call_err is not None:
            read.status = KnowledgeStatusUnavailable
            warning = getattr(res, "warning", "") if res is not None else ""
            read.warning = clip_catalog_text(first_non_empty(warning, str(call_err)), 200)
            usage = self.svc.usage_counter() if self.svc is not None else None
            if usage is not None:
                await usage.record_execution(ctx, owner_user_id, read, call_err)
            raise call_err
        assert res is not None
        read.warning = clip_catalog_text(res.warning, 200)
        read.targets = list(res.targets or [])
        read.status = res.status or KnowledgeStatusHit
        text = (res.text or "").strip()
        if origin == KnowledgeCallOriginCatalogProbe or not domain_knowledge.is_native_rest_connector_type(meta.type):
            text = truncate_runes(text, 32000)
        if (
            rule.role == TOOL_ROLE_CATALOG
            or knowledge_ref.is_knowledge_catalog_tool(read.tool)
            or not res.citeable
        ):
            read.evidences = []
            usage = self.svc.usage_counter() if self.svc is not None else None
            if usage is not None:
                await usage.record_execution(ctx, owner_user_id, read, None)
            return read, text
        if res.evidences:
            read.evidences = [
                domain_models.KnowledgeEvidence.from_wire(ev.to_wire()) if hasattr(ev, "to_wire") else ev
                for ev in res.evidences
            ]
        enrich_read_evidences(read, text, args, rule, list(prior_reads or []), meta.id)
        if read.evidences:
            prefix = knowledge_evidence_id_prefix(read.id)
            evidences: list[domain_models.KnowledgeEvidence] = []
            for i, ev in enumerate(read.evidences):
                if not (ev.id or "").strip():
                    ev.id = f"{prefix}_{i + 1}"
                if not (ev.connection_id or "").strip():
                    ev.connection_id = meta.id
                evidences.append(ev)
            read.evidences = evidences
        if knowledge_ref.is_knowledge_citable_status(read.status):
            text = append_citation_suffix(text, read, meta.name)
        usage = self.svc.usage_counter() if self.svc is not None else None
        if usage is not None:
            await usage.record_execution(ctx, owner_user_id, read, None)
        return read, text

    async def build_catalog_xml(
        self,
        ctx: Any,
        owner_user_id: int,
        refs: list[domain_models.KnowledgeRef],
        mode: str,
        format_tool: Callable[[domain_models.KnowledgeConnector, str], str] | None,
    ) -> str:
        if self.svc is None or not refs:
            return ""
        key = await self._catalog_cache_key(owner_user_id, mode, refs)
        now = time.monotonic()
        entry = self.catalog.get(key)
        if entry is not None and now < entry.expires_at:
            return entry.xml
        existing = self.inflight.get(key)
        if existing is not None:
            try:
                return await existing
            except Exception:
                return ""
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.inflight[key] = fut
        try:
            out = await self._build_catalog_xml_inner(ctx, owner_user_id, refs, format_tool)
        except Exception:
            out = "<bound_knowledge_bases>\n</bound_knowledge_bases>"
        out = clip_catalog_text_keeping_newlines(
            out, CATALOG_MAX_RUNES + len("</bound_knowledge_bases>") + 32
        )
        if not out.endswith("</bound_knowledge_bases>"):
            out += "\n</bound_knowledge_bases>"
        write_now = time.monotonic()
        self._evict_catalog_locked(write_now)
        self.catalog[key] = _CatalogEntry(xml=out, expires_at=write_now + CATALOG_CACHE_TTL)
        self.inflight.pop(key, None)
        if not fut.done():
            fut.set_result(out)
        return out

    async def _build_catalog_xml_inner(
        self,
        ctx: Any,
        owner_user_id: int,
        refs: list[domain_models.KnowledgeRef],
        format_tool: Callable[[domain_models.KnowledgeConnector, str], str] | None,
    ) -> str:
        parts: list[str] = ["<bound_knowledge_bases>\n"]
        length = len(parts[0])
        deadline = time.monotonic() + CATALOG_PROBE_WAIT
        for ref in refs:
            if length >= CATALOG_MAX_RUNES:
                break
            part = await self._describe_bound_ref(
                ctx, owner_user_id, ref, format_tool, deadline
            )
            parts.append(part)
            length += len(part)
        parts.append("</bound_knowledge_bases>")
        return "".join(parts)

    async def _catalog_cache_key(
        self,
        owner_user_id: int,
        mode: str,
        refs: list[domain_models.KnowledgeRef],
    ) -> str:
        out = [f"{mode}|{owner_user_id}"]
        for ref in refs:
            sources = sorted(ref.sources or [])
            out.append(f"|{ref.connector_id}:{ref.mode}:{','.join(sources)}")
            meta = await self.svc.get_connector(owner_user_id, ref.connector_id)
            if meta is not None:
                ts = 0
                if meta.updated_at is not None:
                    u = meta.updated_at
                    if u.tzinfo is None:
                        u = u.replace(tzinfo=dt.UTC)
                    ts = int(u.timestamp() * 1_000_000_000)
                out.append(f"@{'true' if meta.enabled else 'false'}#{meta.endpoint}#{ts}")
        return "".join(out)

    def _evict_catalog_locked(self, now: float) -> None:
        for k in list(self.catalog.keys()):
            if now >= self.catalog[k].expires_at:
                del self.catalog[k]
        while len(self.catalog) >= CATALOG_CACHE_MAX:
            oldest_key = ""
            oldest_time = 0.0
            for k, entry in self.catalog.items():
                if not oldest_key or entry.expires_at < oldest_time:
                    oldest_key, oldest_time = k, entry.expires_at
            if not oldest_key:
                break
            del self.catalog[oldest_key]

    async def _call_until(
        self, deadline: float, coro_factory: Callable[[], Awaitable[Any]]
    ) -> Any:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        return await asyncio.wait_for(coro_factory(), timeout=remaining)

    async def _describe_bound_ref(
        self,
        ctx: Any,
        owner_user_id: int,
        ref: domain_models.KnowledgeRef,
        format_tool: Callable[[domain_models.KnowledgeConnector, str], str] | None,
        deadline: float,
    ) -> str:
        from .connector import go_quote

        try:
            meta, tools = await self._call_until(
                deadline, lambda: self.reference_tools(ctx, owner_user_id, ref)
            )
        except Exception as exc:
            msg = str(exc)
            return f"  <kb id={go_quote(ref.connector_id)} unavailable={go_quote(msg)} />\n"
        tool_names: list[str] = []
        has_list_bases = has_list_docs = has_list_sources = False
        for t in tools:
            name = getattr(t, "name", "")
            tool_names.append(format_tool(meta, name) if format_tool else name)
            if name == WEKNORA_TOOL_LIST_KNOWLEDGE_BASES:
                has_list_bases = True
            elif name == WEKNORA_TOOL_LIST_DOCUMENTS:
                has_list_docs = True
            elif name == TOOL_LIST_SOURCES:
                has_list_sources = True
        out: list[str] = []
        line = f"  <kb id={go_quote(meta.id)} name={go_quote(meta.name)} type={go_quote(meta.type)}"
        if tool_names:
            line += f" tools={go_quote(', '.join(tool_names))}"
        out.append(line + ">\n")
        if ref.sources:
            out.append(
                f"    <scoped_sources>{escape_xml_text(', '.join(ref.sources))}</scoped_sources>\n"
            )
        base_ids: list[str] = []
        samples: list[str] = []
        if time.monotonic() < deadline:
            if has_list_bases:
                try:
                    _read, text = await self._call_until(
                        deadline,
                        lambda: self.execute_reference_tool(
                            ctx,
                            owner_user_id,
                            ref,
                            WEKNORA_TOOL_LIST_KNOWLEDGE_BASES,
                            {},
                            KnowledgeCallOriginCatalogProbe,
                        ),
                    )
                    base_ids = extract_catalog_base_ids(text, 5)
                    if has_list_docs and base_ids:
                        for base_id in base_ids:
                            if time.monotonic() >= deadline or len(samples) >= CATALOG_MAX_DOCS:
                                break
                            try:
                                _r, doc_text = await self._call_until(
                                    deadline,
                                    lambda b=base_id: self.execute_reference_tool(
                                        ctx,
                                        owner_user_id,
                                        ref,
                                        WEKNORA_TOOL_LIST_DOCUMENTS,
                                        {"knowledge_base_id": b, "page_size": 10},
                                        KnowledgeCallOriginCatalogProbe,
                                    ),
                                )
                                samples = append_unique_catalog_items(
                                    samples,
                                    extract_catalog_titles(doc_text, CATALOG_MAX_DOCS - len(samples)),
                                    CATALOG_MAX_DOCS,
                                )
                            except Exception:
                                pass
                    if not samples:
                        samples = extract_catalog_titles(text, CATALOG_MAX_DOCS)
                except Exception:
                    pass
            elif has_list_docs:
                try:
                    _r, doc_text = await self._call_until(
                        deadline,
                        lambda: self.execute_reference_tool(
                            ctx,
                            owner_user_id,
                            ref,
                            WEKNORA_TOOL_LIST_DOCUMENTS,
                            {"page_size": CATALOG_MAX_DOCS},
                            KnowledgeCallOriginCatalogProbe,
                        ),
                    )
                    samples = extract_catalog_titles(doc_text, CATALOG_MAX_DOCS)
                except Exception:
                    pass
            elif has_list_sources:
                try:
                    _r, src_text = await self._call_until(
                        deadline,
                        lambda: self.execute_reference_tool(
                            ctx,
                            owner_user_id,
                            ref,
                            TOOL_LIST_SOURCES,
                            {},
                            KnowledgeCallOriginCatalogProbe,
                        ),
                    )
                    samples = extract_catalog_titles(src_text, CATALOG_MAX_DOCS)
                except Exception:
                    pass
            else:
                try:
                    sources = await self._call_until(
                        deadline, lambda: self.svc.list_connector_sources(ctx, owner_user_id, ref.connector_id)
                    )
                    scope = SourceScope(mode=ref.mode, sources=list(ref.sources or []))
                    for src in sources:
                        if not scope.allows(src.id):
                            continue
                        if len(base_ids) < 5 and (src.id or "").strip():
                            base_ids.append(src.id.strip())
                        if len(samples) < CATALOG_MAX_DOCS:
                            label = clip_catalog_text(first_non_empty(src.name, src.id), 80)
                            if label:
                                samples = append_unique_catalog_items(
                                    samples, [label], CATALOG_MAX_DOCS
                                )
                except Exception:
                    pass
        if base_ids:
            out.append(
                f"    <knowledge_base_ids>{escape_xml_text(', '.join(base_ids))}</knowledge_base_ids>\n"
            )
        if samples:
            out.append("    <sample_documents>\n")
            for item in samples:
                out.append(f"      - {escape_xml_text(item)}\n")
            out.append("    </sample_documents>\n")
        out.append("  </kb>\n")
        return "".join(out)


def append_citation_suffix(
    text: str, read: domain_models.KnowledgeRead, connector_name: str
) -> str:
    if not read.evidences:
        return text + "\n若输出引用本次结果，请紧跟附上 [[knowledge:" + read.id + "]] 标记（勿放入反引号）。"
    out = [
        text,
        (
            "\n证据引用编号（仅在直接采用对应条目事实时，于该句末尾紧跟输出对应的 "
            "[[knowledge:<id>]]，勿放入反引号；每句只标直接支撑本句的 ID，不多标、不漏标）："
        ),
    ]
    for ev in read.evidences:
        label = first_non_empty(ev.file_name, ev.title, ev.document_id, ev.source_id)
        if ev.title and ev.file_name and ev.title.lower() != ev.file_name.lower():
            base = _trim_ext(ev.file_name)
            if ev.title.lower() != base.lower():
                label = ev.title + " (" + ev.file_name + ")"
        kb_label = first_non_empty(ev.source_name, ev.source_id, connector_name)
        if kb_label and kb_label != label:
            label = "知识库「" + kb_label + "」 / " + label
        if ev.locator:
            out.append(f"\n- [[knowledge:{ev.id}]] {label} ({ev.locator})")
        else:
            out.append(f"\n- [[knowledge:{ev.id}]] {label}")
    return "".join(out)


def _trim_ext(name: str) -> str:
    # Extension of the final path element.
    base = name.rsplit("/", 1)[-1]
    idx = base.rfind(".")
    if idx < 0:
        return name
    return name[: len(name) - (len(base) - idx)]


def knowledge_evidence_id_prefix(read_id: str) -> str:
    read_id = (read_id or "").strip().lower()
    if not read_id:
        return "ev"
    if len(read_id) > 6:
        read_id = read_id[:6]
    return "ev_" + read_id


def knowledge_call_query_summary(args: dict[str, Any] | None) -> str:
    if not args:
        return ""
    keys = [
        "query",
        "keyword",
        "knowledge_id",
        "document_id",
        "doc_id",
        "file_id",
        "page_id",
        "path",
        "url",
        "id",
    ]
    for key in keys:
        if key not in args or args[key] is None:
            continue
        s = " ".join(arg_string(args[key]).strip().split())
        if s and s != "<nil>":
            return truncate_runes(s, 120).replace("…", "…") if len(s) > 120 else s
    return ""


def clip_catalog_text_keeping_newlines(s: str, max_runes: int) -> str:
    r = list(s or "")
    if len(r) <= max_runes:
        return s
    return "".join(r[:max_runes])


def secrets_text() -> str:
    import secrets

    return secrets.token_hex(16)


__all__ = [
    "CATALOG_CACHE_MAX",
    "CATALOG_CACHE_TTL",
    "CATALOG_MAX_DOCS",
    "CATALOG_MAX_RUNES",
    "CATALOG_PROBE_WAIT",
    "TOOL_LIST_SOURCES",
    "WEKNORA_TOOL_LIST_DOCUMENTS",
    "WEKNORA_TOOL_LIST_KNOWLEDGE_BASES",
    "WEKNORA_TOOL_READ_DOCUMENT",
    "WEKNORA_TOOL_SEARCH_KNOWLEDGE",
    "Executor",
    "append_citation_suffix",
    "clip_catalog_text_keeping_newlines",
    "knowledge_call_query_summary",
    "knowledge_evidence_id_prefix",
]