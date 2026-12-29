"""Knowledge usage counting, citation write-back and summary helpers."""

from __future__ import annotations

import datetime as dt
import inspect
from typing import Any

from hhcortex.domain.constants import KnowledgeCallOriginCatalogProbe
from hhcortex.domain.models import (
    KnowledgeCitedDocMark,
    KnowledgeConnector,
    KnowledgeDocumentUsageDelta,
    KnowledgeRead,
    KnowledgeUsageCaller,
    KnowledgeUsageDelta,
    KnowledgeUsageEventFilter,
    KnowledgeUsageEventPage,
    KnowledgeUsageSummary,
)

_USAGE_CALLER_KEY = "hhcortex.knowledge.usage_caller"


def with_usage_caller(ctx: Any, caller: KnowledgeUsageCaller) -> Any:
    if ctx is None:
        return {_USAGE_CALLER_KEY: caller}
    if isinstance(ctx, dict):
        out = dict(ctx)
        out[_USAGE_CALLER_KEY] = caller
        return out
    try:
        out = dict(ctx)
    except (TypeError, ValueError):
        out = {}
    out[_USAGE_CALLER_KEY] = caller
    return out


def usage_caller_from_context(ctx: Any) -> KnowledgeUsageCaller:
    if ctx is None:
        return KnowledgeUsageCaller()
    if isinstance(ctx, dict):
        caller = ctx.get(_USAGE_CALLER_KEY)
        return caller if isinstance(caller, KnowledgeUsageCaller) else KnowledgeUsageCaller()
    try:
        caller = ctx.get(_USAGE_CALLER_KEY)
    except (AttributeError, TypeError):
        caller = getattr(ctx, _USAGE_CALLER_KEY, None)
    if isinstance(caller, KnowledgeUsageCaller):
        return caller
    return KnowledgeUsageCaller()


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class UsageCounter:
    def __init__(self, store: Any = None) -> None:
        self.store = store
        self.now = lambda: dt.datetime.now(dt.UTC)

    async def record_execution(
        self,
        ctx: Any,
        owner_user_id: int,
        read: KnowledgeRead,
        call_err: Exception | None = None,
    ) -> None:
        if self is None or self.store is None:
            return
        if read.origin == KnowledgeCallOriginCatalogProbe:
            return
        conn_id = (read.server_id or "").strip()
        if not conn_id:
            return
        now = dt.datetime.now(dt.UTC)
        if self.now is not None:
            now = self.now()
            if now.tzinfo is None:
                now = now.replace(tzinfo=dt.UTC)
            else:
                now = now.astimezone(dt.UTC)
        delta = KnowledgeUsageDelta(
            read_id=(read.id or "").strip(),
            connector_id=conn_id,
            tool=(read.tool or "").strip(),
            query=(read.query or "").strip(),
            caller=usage_caller_from_context(ctx),
            called_at=now,
        )
        if call_err is not None:
            delta.error = 1
        elif read.read_full:
            delta.read = 1
        else:
            delta.search = 1
        if call_err is None:
            delta.documents = collect_document_deltas(read)
        record_fn = getattr(self.store, "record_knowledge_usage", None)
        if record_fn is not None:
            await _maybe_await(record_fn(ctx, owner_user_id, delta))

    async def mark_cited(self, ctx: Any, owner_user_id: int, reads: list[KnowledgeRead]) -> None:
        if self is None or self.store is None or not reads:
            return
        marks = collect_cited_doc_marks(reads)
        if not marks:
            return
        mark_fn = getattr(self.store, "mark_knowledge_usage_cited", None)
        if mark_fn is not None:
            await _maybe_await(mark_fn(ctx, owner_user_id, marks))

    async def summary(
        self,
        connectors: list[KnowledgeConnector],
        owner_user_id: int,
        connector_id: str,
        doc_limit: int,
    ) -> KnowledgeUsageSummary:
        summary = KnowledgeUsageSummary(connectors=[], documents=[])
        if self is None or self.store is None:
            return summary
        conn_meta = {conn.id: conn for conn in connectors}
        list_conn = getattr(self.store, "list_knowledge_connector_usage", None)
        conn_usage = (
            await _maybe_await(list_conn(owner_user_id, connector_id)) if list_conn is not None else []
        )
        if conn_usage is None:
            conn_usage = []
        for item in conn_usage:
            meta = conn_meta.get(item.connector_id)
            if meta is not None:
                item.connector_name = meta.name
                item.connector_type = meta.type
            summary.total_calls += item.call_count
            summary.total_document_calls += item.document_hit_count
        summary.connectors = conn_usage
        list_docs = getattr(self.store, "list_knowledge_document_usage", None)
        doc_usage = (
            await _maybe_await(list_docs(owner_user_id, connector_id, doc_limit)) if list_docs is not None else []
        )
        if doc_usage is None:
            doc_usage = []
        for item in doc_usage:
            meta = conn_meta.get(item.connector_id)
            if meta is not None:
                item.connector_name = meta.name
            summary.total_cited_count += item.cited_count
        summary.documents = doc_usage
        return summary

    async def events(
        self,
        connectors: list[KnowledgeConnector],
        owner_user_id: int,
        filter_: KnowledgeUsageEventFilter,
    ) -> KnowledgeUsageEventPage:
        page = KnowledgeUsageEventPage(items=[])
        if self is None or self.store is None:
            return page
        conn_meta = {conn.id: conn for conn in connectors}
        list_events = getattr(self.store, "list_knowledge_usage_events", None)
        if list_events is not None:
            page = await _maybe_await(list_events(owner_user_id, filter_))
        else:
            page = KnowledgeUsageEventPage(items=[])
        if page is None:
            page = KnowledgeUsageEventPage(items=[])
        if page.items is None:
            page.items = []
        for item in page.items:
            meta = conn_meta.get(item.connector_id)
            if meta is not None:
                item.connector_name = meta.name
                item.connector_type = meta.type
        return page

    async def reset(self, owner_user_id: int, connector_id: str) -> None:
        if self is None or self.store is None:
            return
        reset_fn = getattr(self.store, "reset_knowledge_usage", None)
        if reset_fn is not None:
            await _maybe_await(reset_fn(owner_user_id, connector_id))


def collect_document_deltas(read: KnowledgeRead) -> list[KnowledgeDocumentUsageDelta]:
    seen: dict[str, int] = {}
    out: list[KnowledgeDocumentUsageDelta] = []

    def add_doc(source_id: str, source_name: str, doc_id: str, title: str, file_name: str) -> None:
        doc_id = (doc_id or "").strip()
        if not doc_id:
            return
        source_id = (source_id or "").strip()
        key = source_id + "\x00" + doc_id
        if key in seen:
            idx = seen[key]
            if not out[idx].source_name and (source_name or "").strip():
                out[idx].source_name = source_name.strip()
            if not out[idx].title and (title or "").strip():
                out[idx].title = title.strip()
            if not out[idx].file_name and (file_name or "").strip():
                out[idx].file_name = file_name.strip()
            return
        seen[key] = len(out)
        d = KnowledgeDocumentUsageDelta(
            source_id=source_id,
            source_name=(source_name or "").strip(),
            document_id=doc_id,
            title=(title or "").strip(),
            file_name=(file_name or "").strip(),
        )
        if read.read_full:
            d.read = 1
        else:
            d.search_hit = 1
        out.append(d)

    for ev in read.evidences:
        add_doc(ev.source_id, ev.source_name, ev.document_id, ev.title, ev.file_name)
    if not out and read.read_full:
        for target in read.targets:
            add_doc("", "", target, "", "")
    return out


def collect_cited_doc_marks(reads: list[KnowledgeRead]) -> list[KnowledgeCitedDocMark]:
    seen: set[str] = set()
    out: list[KnowledgeCitedDocMark] = []

    def add(read_id: str, conn_id: str, source_id: str, doc_id: str) -> None:
        read_id = (read_id or "").strip()
        conn_id = (conn_id or "").strip()
        doc_id = (doc_id or "").strip()
        if not read_id or not conn_id or not doc_id:
            return
        source_id = (source_id or "").strip()
        key = read_id + "\x00" + conn_id + "\x00" + source_id + "\x00" + doc_id
        if key in seen:
            return
        seen.add(key)
        out.append(
            KnowledgeCitedDocMark(
                read_id=read_id,
                connector_id=conn_id,
                source_id=source_id,
                document_id=doc_id,
            )
        )

    for read in reads:
        if read.origin == KnowledgeCallOriginCatalogProbe:
            continue
        conn_id = (read.server_id or "").strip()
        if not conn_id or not (read.id or "").strip():
            continue
        added_for_read = False
        for ev in read.evidences:
            if not ev.cited:
                continue
            add(read.id, conn_id, ev.source_id, ev.document_id)
            added_for_read = True
        if not added_for_read and read.cited:
            if read.evidences:
                for ev in read.evidences:
                    add(read.id, conn_id, ev.source_id, ev.document_id)
            elif read.read_full:
                for target in read.targets:
                    add(read.id, conn_id, "", target)
    return out


__all__ = [
    "UsageCounter",
    "collect_cited_doc_marks",
    "collect_document_deltas",
    "usage_caller_from_context",
    "with_usage_caller",
]