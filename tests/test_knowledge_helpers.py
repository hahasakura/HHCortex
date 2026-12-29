"""Shared fakes and helpers for knowledge tests (no test functions)."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
from typing import Any

import httpx

from hhcortex import apperr
from hhcortex.domain import models as dm


class MemoryConnectorStore:
    def __init__(self) -> None:
        self.items: dict[str, dm.KnowledgeConnector] = {}
        self.lock = asyncio.Lock()

    def list_knowledge_connectors(self, owner_user_id: int) -> list[dm.KnowledgeConnector]:
        return [c for c in self.items.values() if c.owner_user_id == owner_user_id]

    def get_knowledge_connector(
        self, owner_user_id: int, connector_id: str
    ) -> tuple[dm.KnowledgeConnector, bool]:
        c = self.items.get(connector_id)
        if c is None or c.owner_user_id != owner_user_id:
            return dm.KnowledgeConnector(), False
        return c, True

    def put_knowledge_connector(self, conn: dm.KnowledgeConnector) -> None:
        existing = self.items.get(conn.id)
        if existing is not None and existing.owner_user_id != conn.owner_user_id:
            raise ValueError("connector owned by another user")
        if conn.updated_at is None:
            conn.updated_at = dt.datetime.now(dt.UTC)
        self.items[conn.id] = conn

    def delete_knowledge_connector(self, owner_user_id: int, connector_id: str) -> bool:
        c = self.items.get(connector_id)
        if c is None or c.owner_user_id != owner_user_id:
            return False
        del self.items[connector_id]
        return True

    def update_knowledge_connector_secret(
        self, owner_user_id: int, connector_id: str, expected: str, sealed: str
    ) -> bool:
        latest, ok = self.get_knowledge_connector(owner_user_id, connector_id)
        if not ok or latest.secret_enc != expected:
            return False
        latest.secret_enc = sealed
        latest.secret_configured = sealed != ""
        self.put_knowledge_connector(latest)
        return True

    def update_knowledge_connector_config(
        self, owner_user_id: int, connector_id: str, expected: str, current: str
    ) -> bool:
        latest, ok = self.get_knowledge_connector(owner_user_id, connector_id)
        if not ok:
            return False
        from hhcortex.knowledge.connector_common import go_json_marshal

        if go_json_marshal(latest.config.to_wire(), sort_keys=False) != expected:
            return False
        latest.config = dm.KnowledgeConnectorConfig.from_wire(json.loads(current))
        self.put_knowledge_connector(latest)
        return True


class CasFailStore(MemoryConnectorStore):
    def __init__(self) -> None:
        super().__init__()
        self.fail_secret_cas = 0
        self.fail_config_cas = 0

    def update_knowledge_connector_secret(
        self, owner_user_id: int, connector_id: str, expected: str, sealed: str
    ) -> bool:
        if self.fail_secret_cas > 0:
            self.fail_secret_cas -= 1
            return False
        return super().update_knowledge_connector_secret(owner_user_id, connector_id, expected, sealed)

    def update_knowledge_connector_config(
        self, owner_user_id: int, connector_id: str, expected: str, current: str
    ) -> bool:
        if self.fail_config_cas > 0:
            self.fail_config_cas -= 1
            return False
        return super().update_knowledge_connector_config(owner_user_id, connector_id, expected, current)


class MemoryUsageStore:
    def __init__(self) -> None:
        self.deltas: list[tuple[int, dm.KnowledgeUsageDelta]] = []
        self.cited: list[tuple[int, dm.KnowledgeCitedDocMark]] = []

    def record_knowledge_usage(self, ctx: Any, owner_user_id: int, delta: dm.KnowledgeUsageDelta) -> None:
        self.deltas.append((owner_user_id, delta))

    def mark_knowledge_usage_cited(
        self, ctx: Any, owner_user_id: int, marks: list[dm.KnowledgeCitedDocMark]
    ) -> None:
        for mark in marks:
            self.cited.append((owner_user_id, mark))

    def list_knowledge_usage_events(
        self, owner_user_id: int, filter_: dm.KnowledgeUsageEventFilter
    ) -> dm.KnowledgeUsageEventPage:
        items: list[dm.KnowledgeUsageEvent] = []
        next_id = 1
        for owner, item in self.deltas:
            if owner != owner_user_id:
                continue
            if filter_.connector_id and item.connector_id != filter_.connector_id:
                continue
            for doc in item.documents:
                action = "read" if doc.read > 0 else "search_hit"
                items.append(
                    dm.KnowledgeUsageEvent(
                        id=next_id,
                        read_id=item.read_id,
                        connector_id=item.connector_id,
                        source_id=doc.source_id,
                        source_name=doc.source_name,
                        document_id=doc.document_id,
                        title=doc.title,
                        file_name=doc.file_name,
                        action=action,
                        tool=item.tool,
                        query=item.query,
                        called_at=item.called_at,
                        caller=item.caller,
                    )
                )
                next_id += 1
        return dm.KnowledgeUsageEventPage(items=items, total=len(items))

    def list_knowledge_connector_usage(
        self, owner_user_id: int, connector_id: str
    ) -> list[dm.KnowledgeConnectorUsage]:
        by_conn: dict[str, dm.KnowledgeConnectorUsage] = {}
        for owner, item in self.deltas:
            if owner != owner_user_id:
                continue
            if connector_id and item.connector_id != connector_id:
                continue
            u = by_conn.get(item.connector_id)
            if u is None:
                u = dm.KnowledgeConnectorUsage(connector_id=item.connector_id)
                by_conn[item.connector_id] = u
            u.call_count += 1
            u.search_count += item.search
            u.read_count += item.read
            u.document_hit_count += len(item.documents)
            u.error_count += item.error
            u.last_called_at = item.called_at
        return list(by_conn.values())

    def list_knowledge_document_usage(
        self, owner_user_id: int, connector_id: str, _limit: int
    ) -> list[dm.KnowledgeDocumentUsage]:
        by_doc: dict[str, dm.KnowledgeDocumentUsage] = {}
        for owner, item in self.deltas:
            if owner != owner_user_id:
                continue
            if connector_id and item.connector_id != connector_id:
                continue
            for doc in item.documents:
                key = item.connector_id + "|" + doc.source_id + "|" + doc.document_id
                u = by_doc.get(key)
                if u is None:
                    u = dm.KnowledgeDocumentUsage(
                        connector_id=item.connector_id,
                        source_id=doc.source_id,
                        source_name=doc.source_name,
                        document_id=doc.document_id,
                        title=doc.title,
                        file_name=doc.file_name,
                    )
                    by_doc[key] = u
                u.call_count += 1
                u.search_hit_count += doc.search_hit
                u.read_count += doc.read
        return list(by_doc.values())

    def reset_knowledge_usage(self, owner_user_id: int, connector_id: str) -> None:
        self.deltas = [
            (owner, item)
            for owner, item in self.deltas
            if not (owner == owner_user_id and (connector_id == "" or item.connector_id == connector_id))
        ]


def is_app_err_kind(err: BaseException | None, kind: apperr.Kind) -> bool:
    return isinstance(err, apperr.AppError) and err.kind == kind


def json_response(data: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data, headers={"Content-Type": "application/json"})


def reject_unexpected(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected HTTP request: {request.method} {request.url}")


def set_transport(handler: Any) -> None:
    """Install a MockTransport-backed factory on both knowledge HTTP clients."""
    from hhcortex import mcpclient
    from hhcortex.knowledge import connector_common

    transport = httpx.MockTransport(handler)
    connector_common.native_http_transport_factory = lambda: transport
    # mcpclient uses its own transport module; tests patching it pass explicitly.
    _ = mcpclient


def reset_transport() -> None:
    from hhcortex.knowledge import connector_common

    connector_common.native_http_transport_factory = None


def patch_mcp_transport(monkeypatch: Any, handler: Any) -> None:
    """Route mcpclient HTTP traffic through an httpx.MockTransport."""
    from hhcortex.knowledge import connector_mcp
    from hhcortex.mcpclient import client as mcp_client

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(mcp_client, "new_guarded_transport", lambda: transport)
    connector_mcp._mcp_clients.clear()
    connector_mcp._mcp_tools_cache.clear()
    connector_mcp._mcp_tools_inflight.clear()
    connector_mcp._mcp_semaphores.clear()


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value