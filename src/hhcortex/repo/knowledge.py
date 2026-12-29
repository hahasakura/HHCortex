"""Knowledge connectors and per-owner usage counters."""

from __future__ import annotations

import datetime as dt
import json
import threading
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import constants, models
from hhcortex.domain.knowledge_usage import (
    CHAT_CALLER_KINDS,
    KNOWLEDGE_TOP_CALLERS_PER_DOC,
    KNOWLEDGE_USAGE_EVENT_MAX_PER_USER,
    KNOWLEDGE_USAGE_EVENT_RETENTION_DAYS,
    KNOWLEDGE_USAGE_PRUNE_MIN_INTERVAL,
    build_knowledge_document_key,
    caller_summary_identity,
    clip_usage_field,
    escape_sql_like,
    normalize_usage_caller,
)

from ._db import time_ptr, utc_now
from ._rows import row_bool, row_get, row_int, row_str, row_time
from .knowledge_legacy import KnowledgeLegacyMixin

CONNECTOR_COLUMNS = (
    "id, owner_user_id, name, type, endpoint, config_json, secret_enc, enabled, "
    "created_at, updated_at"
)

EVENT_COLUMNS = (
    "id, owner_user_id, read_id, connector_id, document_key, source_id, "
    "source_name, document_id, title, file_name, action, tool, query, cited, "
    "caller_kind, workflow_id, workflow_name, run_id, node_id, node_name, "
    "agent_id, agent_name, session_id, session_title, space_id, space_title, "
    "issue_id, issue_title, project_id, called_at, created_at"
)

EVENT_INSERT_COLUMNS = (
    "owner_user_id, read_id, connector_id, document_key, source_id, source_name, "
    "document_id, title, file_name, action, tool, query, cited, caller_kind, "
    "workflow_id, workflow_name, run_id, node_id, node_name, agent_id, agent_name, "
    "session_id, session_title, space_id, space_title, issue_id, issue_title, "
    "project_id, called_at, created_at"
)

_CONNECTOR_USAGE_INSERT = (
    "owner_user_id, connector_id, call_count, search_count, read_count, "
    "document_hit_count, error_count, last_called_at, created_at, updated_at"
)
_CONNECTOR_USAGE_UPDATE = (
    "call_count = call_count + 1",
    "search_count = search_count + :search_count",
    "read_count = read_count + :read_count",
    "document_hit_count = document_hit_count + :document_hit_count",
    "error_count = error_count + :error_count",
    "last_called_at = :last_called_at",
    "updated_at = :updated_at",
)
_DOCUMENT_USAGE_INSERT = (
    "owner_user_id, connector_id, document_key, source_id, source_name, "
    "document_id, title, file_name, call_count, search_hit_count, read_count, "
    "cited_count, last_called_at, created_at, updated_at"
)


# A package-level map of the last prune per owner ensures a burst of
# recordings prunes at most once every five minutes.
_prune_at: dict[int, dt.datetime] = {}
_prune_lock = threading.Lock()


def should_prune_knowledge_usage_events(
    owner_user_id: int, now: dt.datetime
) -> bool:
    with _prune_lock:
        last = _prune_at.get(owner_user_id)
        if last is not None and now - last < KNOWLEDGE_USAGE_PRUNE_MIN_INTERVAL:
            return False
        _prune_at[owner_user_id] = now
        return True


def reset_prune_clock() -> None:
    """Test hook: forget the per-owner prune timestamps."""
    with _prune_lock:
        _prune_at.clear()


class _PreparedDoc:
    __slots__ = (
        "call_count",
        "doc_id",
        "doc_key",
        "file_name",
        "read_count",
        "search_hit",
        "source_id",
        "source_name",
        "title",
    )

    def __init__(
        self,
        *,
        doc_key: str,
        source_id: str,
        source_name: str,
        doc_id: str,
        title: str,
        file_name: str,
        call_count: int,
        search_hit: int,
        read_count: int,
    ) -> None:
        self.doc_key = doc_key
        self.source_id = source_id
        self.source_name = source_name
        self.doc_id = doc_id
        self.title = title
        self.file_name = file_name
        self.call_count = call_count
        self.search_hit = search_hit
        self.read_count = read_count


def connector_config_equal(stored: Any, expected_json: str) -> bool:
    """Structural config comparison, so JSON normalization is not a mismatch."""
    stored_text = _decode_text(stored)
    try:
        stored_cfg = (
            models.KnowledgeConnectorConfig.from_wire(json.loads(stored_text))
            if stored_text and stored_text != "null"
            else models.KnowledgeConnectorConfig()
        )
    except (ValueError, TypeError):
        return False
    if not (expected_json or "").strip():
        expected_json = "{}"
    try:
        expected_cfg = models.KnowledgeConnectorConfig.from_wire(
            json.loads(expected_json)
        )
    except (ValueError, TypeError):
        return False
    normalize_connector_config(stored_cfg)
    normalize_connector_config(expected_cfg)
    return stored_cfg == expected_cfg


def normalize_connector_config(cfg: models.KnowledgeConnectorConfig) -> None:
    """Nil and empty collections are the same configuration semantically."""
    if not cfg.headers:
        cfg.headers = {}
    if not cfg.default_sources:
        cfg.default_sources = []
    if not cfg.allowed_tools:
        cfg.allowed_tools = []
    if not cfg.extra:
        cfg.extra = {}


def _decode_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", "replace")
    return str(raw)


def _connector_config_json(cfg: models.KnowledgeConnectorConfig) -> str:
    return json.dumps(
        cfg.to_wire(), ensure_ascii=False, separators=(",", ":"), sort_keys=False
    )


def _secret_ptr(value: str) -> str | None:
    secret = (value or "").strip()
    return secret or None


def knowledge_connector_from_row(row: Any) -> models.KnowledgeConnector:
    raw_config = row_get(row, "config_json")
    config = models.KnowledgeConnectorConfig()
    text_config = _decode_text(raw_config)
    if text_config and text_config != "null":
        try:
            config = models.KnowledgeConnectorConfig.from_wire(json.loads(text_config))
        except (ValueError, TypeError):
            config = models.KnowledgeConnectorConfig()
    secret_enc = (row_str(row, "secret_enc") or "").strip()
    return models.KnowledgeConnector(
        id=row_str(row, "id"),
        owner_user_id=row_int(row, "owner_user_id"),
        name=row_str(row, "name"),
        type=row_str(row, "type"),
        endpoint=row_str(row, "endpoint"),
        config=config,
        secret_enc=secret_enc,
        secret_configured=secret_enc != "",
        enabled=row_bool(row, "enabled"),
        created_at=row_time(row, "created_at"),
        updated_at=row_time(row, "updated_at"),
    )


def usage_caller_from_row(row: Any) -> models.KnowledgeUsageCaller:
    return models.KnowledgeUsageCaller(
        kind=row_str(row, "caller_kind"),
        workflow_id=row_str(row, "workflow_id"),
        workflow_name=row_str(row, "workflow_name"),
        run_id=row_str(row, "run_id"),
        node_id=row_str(row, "node_id"),
        node_name=row_str(row, "node_name"),
        agent_id=row_str(row, "agent_id"),
        agent_name=row_str(row, "agent_name"),
        session_id=row_str(row, "session_id"),
        session_title=row_str(row, "session_title"),
        space_id=row_str(row, "space_id"),
        space_title=row_str(row, "space_title"),
        issue_id=row_str(row, "issue_id"),
        issue_title=row_str(row, "issue_title"),
        project_id=row_str(row, "project_id"),
    )


def _usage_caller_values(caller: models.KnowledgeUsageCaller) -> dict[str, Any]:
    return {
        "caller_kind": caller.kind,
        "workflow_id": caller.workflow_id,
        "workflow_name": caller.workflow_name,
        "run_id": caller.run_id,
        "node_id": caller.node_id,
        "node_name": caller.node_name,
        "agent_id": caller.agent_id,
        "agent_name": caller.agent_name,
        "session_id": caller.session_id,
        "session_title": caller.session_title,
        "space_id": caller.space_id,
        "space_title": caller.space_title,
        "issue_id": caller.issue_id,
        "issue_title": caller.issue_title,
        "project_id": caller.project_id,
    }


class KnowledgeRepo(KnowledgeLegacyMixin):
    """User-isolated knowledge connectors plus their usage counters."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    def _conflict_update(
        self,
        table: str,
        columns: str,
        key_columns: tuple[str, ...],
        updates: tuple[str, ...],
    ) -> str:
        placeholders = ", ".join(f":{name}" for name in columns.split(", "))
        if self._is_mysql():
            return (
                f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
                f"ON DUPLICATE KEY UPDATE {', '.join(updates)}"
            )
        target = "(" + ", ".join(key_columns) + ")"
        return (
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
            f"ON CONFLICT{target} DO UPDATE SET {', '.join(updates)}"
        )

    # ------------------------------------------------------------------
    # Connectors
    # ------------------------------------------------------------------
    async def list_knowledge_connectors(
        self, owner_user_id: int
    ) -> list[models.KnowledgeConnector] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {CONNECTOR_COLUMNS} FROM knowledge_connectors "
                            "WHERE owner_user_id = :owner ORDER BY created_at ASC, id ASC"
                        ),
                        {"owner": owner_user_id},
                    )
                ).mappings()
                return [knowledge_connector_from_row(row) for row in rows]
        except Exception:
            return None

    async def get_knowledge_connector(
        self, owner_user_id: int, connector_id: str
    ) -> models.KnowledgeConnector | None:
        connector_id = (connector_id or "").strip()
        if connector_id == "":
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {CONNECTOR_COLUMNS} FROM knowledge_connectors "
                        "WHERE id = :id AND owner_user_id = :owner"
                    ),
                    {"id": connector_id, "owner": owner_user_id},
                )
            ).mappings().first()
        return None if row is None else knowledge_connector_from_row(row)

    async def put_knowledge_connector(self, connector: models.KnowledgeConnector) -> None:
        connector_id = (connector.id or "").strip()
        if connector_id == "":
            raise ValueError("knowledge connector id is required")
        async with self.engine.begin() as conn:
            extra = "" if self._is_mysql() else self._lock()
            existing = (
                await conn.execute(
                    text(
                        "SELECT id, owner_user_id, created_at FROM knowledge_connectors "
                        "WHERE id = :id" + extra
                    ),
                    {"id": connector_id},
                )
            ).mappings().first()
            config_json = _connector_config_json(connector.config)
            secret = _secret_ptr(connector.secret_enc)
            if existing is not None:
                if row_int(existing, "owner_user_id") != connector.owner_user_id:
                    raise ValueError("knowledge connector id belongs to another user")
                now = utc_now()
                created_at = row_time(existing, "created_at") or now
                await conn.execute(
                    text(
                        "UPDATE knowledge_connectors SET name = :name, type = :type, "
                        "endpoint = :endpoint, config_json = :config_json, "
                        "secret_enc = :secret_enc, enabled = :enabled, "
                        "updated_at = :updated_at, created_at = :created_at "
                        "WHERE id = :id AND owner_user_id = :owner"
                    ),
                    {
                        "name": (connector.name or "").strip(),
                        "type": (connector.type or "").strip(),
                        "endpoint": (connector.endpoint or "").strip(),
                        "config_json": config_json,
                        "secret_enc": secret,
                        "enabled": connector.enabled,
                        "updated_at": time_ptr(now),
                        "created_at": time_ptr(created_at),
                        "id": connector_id,
                        "owner": connector.owner_user_id,
                    },
                )
                return
            now = utc_now()
            created_at = connector.created_at or now
            await conn.execute(
                text(
                    "INSERT INTO knowledge_connectors "
                    "(id, owner_user_id, name, type, endpoint, config_json, "
                    "secret_enc, enabled, created_at, updated_at) VALUES "
                    "(:id, :owner, :name, :type, :endpoint, :config_json, "
                    ":secret_enc, :enabled, :created_at, :updated_at)"
                ),
                {
                    "id": connector_id,
                    "owner": connector.owner_user_id,
                    "name": (connector.name or "").strip(),
                    "type": (connector.type or "").strip(),
                    "endpoint": (connector.endpoint or "").strip(),
                    "config_json": config_json,
                    "secret_enc": secret,
                    "enabled": connector.enabled,
                    "created_at": time_ptr(created_at),
                    "updated_at": time_ptr(now),
                },
            )

    async def update_knowledge_connector_secret(
        self,
        owner_user_id: int,
        connector_id: str,
        expected_secret_enc: str,
        secret_enc: str,
    ) -> bool:
        """Compare-and-swap the sealed credential; nothing else is touched."""
        connector_id = (connector_id or "").strip()
        if connector_id == "":
            raise ValueError("knowledge connector id is required")
        now = utc_now()
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE knowledge_connectors SET secret_enc = :secret_enc, "
                    "updated_at = :now WHERE id = :id AND owner_user_id = :owner "
                    "AND COALESCE(secret_enc, '') = :expected"
                ),
                {
                    "secret_enc": _secret_ptr(secret_enc),
                    "now": time_ptr(now),
                    "id": connector_id,
                    "owner": owner_user_id,
                    "expected": (expected_secret_enc or "").strip(),
                },
            )
            return (result.rowcount or 0) == 1

    async def update_knowledge_connector_config(
        self,
        owner_user_id: int,
        connector_id: str,
        expected_config_json: str,
        config_json: str,
    ) -> bool:
        """Compare-and-swap only config_json, compared structurally."""
        connector_id = (connector_id or "").strip()
        if connector_id == "":
            raise ValueError("knowledge connector id is required")
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT config_json FROM knowledge_connectors "
                        "WHERE id = :id AND owner_user_id = :owner" + self._lock()
                    ),
                    {"id": connector_id, "owner": owner_user_id},
                )
            ).mappings().first()
            if row is None:
                return False
            if not connector_config_equal(
                row_get(row, "config_json"), expected_config_json
            ):
                return False
            if not (config_json or "").strip():
                config_json = "{}"
            await conn.execute(
                text(
                    "UPDATE knowledge_connectors SET config_json = :config_json, "
                    "updated_at = :now WHERE id = :id AND owner_user_id = :owner"
                ),
                {
                    "config_json": config_json,
                    "now": time_ptr(utc_now()),
                    "id": connector_id,
                    "owner": owner_user_id,
                },
            )
            return True

    async def delete_knowledge_connector(
        self, owner_user_id: int, connector_id: str
    ) -> bool:
        connector_id = (connector_id or "").strip()
        if connector_id == "":
            return False
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "DELETE FROM knowledge_connectors "
                    "WHERE id = :id AND owner_user_id = :owner"
                ),
                {"id": connector_id, "owner": owner_user_id},
            )
            return (result.rowcount or 0) > 0

    # ------------------------------------------------------------------
    # Usage counters
    # ------------------------------------------------------------------
    async def record_knowledge_usage(
        self, owner_user_id: int, delta: models.KnowledgeUsageDelta
    ) -> None:
        """Atomically increment connector/document counters and add events."""
        connector_id = (delta.connector_id or "").strip()
        if connector_id == "":
            raise ValueError("knowledge connector id is required")
        now = delta.called_at or utc_now()
        now = (
            now.astimezone(dt.UTC).replace(tzinfo=None)
            if now.tzinfo is not None
            else now
        )
        if now.year <= 1:
            now = utc_now()

        prepared: dict[str, _PreparedDoc] = {}
        doc_hits = 0
        for doc in delta.documents or []:
            document_id = (doc.document_id or "").strip()
            if document_id == "":
                continue
            doc_hits += 1
            source_id = clip_usage_field(doc.source_id, 191)
            source_name = clip_usage_field(doc.source_name, 255)
            title = clip_usage_field(doc.title, 255)
            file_name = clip_usage_field(doc.file_name, 255)
            clipped_doc_id = clip_usage_field(document_id, 512)
            doc_key = build_knowledge_document_key(source_id, document_id)
            existing = prepared.get(doc_key)
            if existing is not None:
                existing.call_count += 1
                existing.search_hit += doc.search_hit
                existing.read_count += doc.read
                if existing.source_name == "" and source_name != "":
                    existing.source_name = source_name
                if existing.title == "" and title != "":
                    existing.title = title
                if existing.file_name == "" and file_name != "":
                    existing.file_name = file_name
                continue
            prepared[doc_key] = _PreparedDoc(
                doc_key=doc_key,
                source_id=source_id,
                source_name=source_name,
                doc_id=clipped_doc_id,
                title=title,
                file_name=file_name,
                call_count=1,
                search_hit=doc.search_hit,
                read_count=doc.read,
            )

        docs = [prepared[key] for key in sorted(prepared)]
        read_id = clip_usage_field(delta.read_id, 64)
        tool = clip_usage_field(delta.tool, 128)
        query = clip_usage_field(delta.query, 255)
        caller = normalize_usage_caller(delta.caller)

        connector_sql = self._conflict_update(
            "knowledge_connector_usage_counts",
            _CONNECTOR_USAGE_INSERT,
            ("owner_user_id", "connector_id"),
            _CONNECTOR_USAGE_UPDATE,
        )
        document_sql = self._conflict_update(
            "knowledge_document_usage_counts",
            _DOCUMENT_USAGE_INSERT,
            ("owner_user_id", "connector_id", "document_key"),
            (
                "call_count = call_count + :call_count",
                "search_hit_count = search_hit_count + :search_hit_count",
                "read_count = read_count + :read_count",
                "last_called_at = :last_called_at",
                (
                    "source_name = CASE WHEN :source_name <> '' "
                    "THEN :source_name ELSE source_name END"
                ),
                "title = CASE WHEN :title <> '' THEN :title ELSE title END",
                (
                    "file_name = CASE WHEN :file_name <> '' "
                    "THEN :file_name ELSE file_name END"
                ),
                "updated_at = :updated_at",
            ),
        )
        event_sql = (
            f"INSERT INTO knowledge_usage_events ({EVENT_INSERT_COLUMNS}) VALUES ("
            + ", ".join(
                f":{name}" for name in EVENT_INSERT_COLUMNS.split(", ")
            )
            + ")"
        )

        async with self.engine.begin() as conn:
            await conn.execute(
                text(connector_sql),
                {
                    "owner_user_id": owner_user_id,
                    "connector_id": connector_id,
                    "call_count": 1,
                    "search_count": delta.search,
                    "read_count": delta.read,
                    "document_hit_count": doc_hits,
                    "error_count": delta.error,
                    "last_called_at": time_ptr(now),
                    "created_at": time_ptr(now),
                    "updated_at": time_ptr(now),
                },
            )
            events: list[dict[str, Any]] = []
            for doc in docs:
                await conn.execute(
                    text(document_sql),
                    {
                        "owner_user_id": owner_user_id,
                        "connector_id": connector_id,
                        "document_key": doc.doc_key,
                        "source_id": doc.source_id,
                        "source_name": doc.source_name,
                        "document_id": doc.doc_id,
                        "title": doc.title,
                        "file_name": doc.file_name,
                        "call_count": doc.call_count,
                        "search_hit_count": doc.search_hit,
                        "read_count": doc.read_count,
                        "cited_count": 0,
                        "last_called_at": time_ptr(now),
                        "created_at": time_ptr(now),
                        "updated_at": time_ptr(now),
                    },
                )
                action = constants.KnowledgeUsageActionSearchHit
                if doc.read_count > 0:
                    action = constants.KnowledgeUsageActionRead
                events.append(
                    {
                        "owner_user_id": owner_user_id,
                        "read_id": read_id,
                        "connector_id": connector_id,
                        "document_key": doc.doc_key,
                        "source_id": doc.source_id,
                        "source_name": doc.source_name,
                        "document_id": doc.doc_id,
                        "title": doc.title,
                        "file_name": doc.file_name,
                        "action": action,
                        "tool": tool,
                        "query": query,
                        "cited": False,
                        **_usage_caller_values(caller),
                        "called_at": time_ptr(now),
                        "created_at": time_ptr(now),
                    }
                )
            if events:
                await conn.execute(text(event_sql), events)

        if docs and should_prune_knowledge_usage_events(owner_user_id, now):
            await self.prune_knowledge_usage_events(
                owner_user_id,
                now,
                KNOWLEDGE_USAGE_EVENT_RETENTION_DAYS,
                KNOWLEDGE_USAGE_EVENT_MAX_PER_USER,
            )

    async def prune_knowledge_usage_events(
        self,
        owner_user_id: int,
        now: dt.datetime,
        retention_days: int,
        max_rows: int,
    ) -> None:
        """Drop events older than the retention window or past max_rows."""
        async with self.engine.begin() as conn:
            if retention_days > 0:
                cutoff = now - dt.timedelta(days=retention_days)
                await conn.execute(
                    text(
                        "DELETE FROM knowledge_usage_events WHERE owner_user_id = :owner "
                        "AND called_at < :cutoff"
                    ),
                    {"owner": owner_user_id, "cutoff": time_ptr(cutoff)},
                )
            if max_rows > 0:
                boundary = (
                    await conn.execute(
                        text(
                            "SELECT id, called_at FROM knowledge_usage_events "
                            "WHERE owner_user_id = :owner "
                            "ORDER BY called_at DESC, id DESC "
                            "LIMIT 1 OFFSET :skip"
                        ),
                        {"owner": owner_user_id, "skip": max_rows},
                    )
                ).mappings().first()
                if boundary is not None and row_int(boundary, "id") > 0:
                    await conn.execute(
                        text(
                            "DELETE FROM knowledge_usage_events "
                            "WHERE owner_user_id = :owner AND (called_at < :called "
                            "OR (called_at = :called AND id <= :id))"
                        ),
                        {
                            "owner": owner_user_id,
                            "called": row_get(boundary, "called_at"),
                            "id": row_int(boundary, "id"),
                        },
                    )

    async def mark_knowledge_usage_cited(
        self, owner_user_id: int, marks: list[models.KnowledgeCitedDocMark]
    ) -> None:
        """Idempotently cite matching events and bump cited_count."""
        if not marks:
            return
        now = utc_now()
        async with self.engine.begin() as conn:
            for mark in marks:
                read_id = clip_usage_field(mark.read_id, 64)
                connector_id = (mark.connector_id or "").strip()
                document_id = (mark.document_id or "").strip()
                if read_id == "" or connector_id == "" or document_id == "":
                    continue
                source_id = clip_usage_field(mark.source_id, 191)
                doc_key = build_knowledge_document_key(source_id, document_id)

                result = await conn.execute(
                    text(
                        "UPDATE knowledge_usage_events SET cited = :cited_true "
                        "WHERE owner_user_id = :owner AND read_id = :read "
                        "AND connector_id = :connector AND document_key = :key "
                        "AND cited = :cited_false"
                    ),
                    {
                        "cited_true": True,
                        "cited_false": False,
                        "owner": owner_user_id,
                        "read": read_id,
                        "connector": connector_id,
                        "key": doc_key,
                    },
                )
                matched_key = doc_key
                affected = result.rowcount or 0
                if affected == 0 and source_id != "":
                    fallback_key = build_knowledge_document_key("", document_id)
                    result = await conn.execute(
                        text(
                            "UPDATE knowledge_usage_events SET cited = :cited_true "
                            "WHERE owner_user_id = :owner AND read_id = :read "
                            "AND connector_id = :connector AND document_key = :key "
                            "AND cited = :cited_false"
                        ),
                        {
                            "cited_true": True,
                            "cited_false": False,
                            "owner": owner_user_id,
                            "read": read_id,
                            "connector": connector_id,
                            "key": fallback_key,
                        },
                    )
                    matched_key = fallback_key
                    affected = result.rowcount or 0
                if affected > 0:
                    await conn.execute(
                        text(
                            "UPDATE knowledge_document_usage_counts "
                            "SET cited_count = cited_count + :n, updated_at = :now "
                            "WHERE owner_user_id = :owner AND connector_id = :connector "
                            "AND document_key = :key"
                        ),
                        {
                            "n": affected,
                            "now": time_ptr(now),
                            "owner": owner_user_id,
                            "connector": connector_id,
                            "key": matched_key,
                        },
                    )

    async def list_knowledge_connector_usage(
        self, owner_user_id: int, connector_id: str
    ) -> list[models.KnowledgeConnectorUsage] | None:
        sql = (
            "SELECT connector_id, call_count, search_count, read_count, "
            "document_hit_count, error_count, last_called_at "
            "FROM knowledge_connector_usage_counts WHERE owner_user_id = :owner"
        )
        params: dict[str, Any] = {"owner": owner_user_id}
        trimmed = (connector_id or "").strip()
        if trimmed:
            sql += " AND connector_id = :connector"
            params["connector"] = trimmed
        sql += " ORDER BY call_count DESC, updated_at DESC, connector_id ASC"
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text(sql), params)).mappings()
                return [
                    models.KnowledgeConnectorUsage(
                        connector_id=row_str(row, "connector_id"),
                        call_count=row_int(row, "call_count"),
                        search_count=row_int(row, "search_count"),
                        read_count=row_int(row, "read_count"),
                        document_hit_count=row_int(row, "document_hit_count"),
                        error_count=row_int(row, "error_count"),
                        last_called_at=row_time(row, "last_called_at"),
                    )
                    for row in rows
                ]
        except Exception:
            return None

    async def list_knowledge_document_usage(
        self, owner_user_id: int, connector_id: str, limit: int
    ) -> list[models.KnowledgeDocumentUsage] | None:
        if limit <= 0:
            limit = 50
        limit = min(limit, 200)
        sql = (
            "SELECT connector_id, source_id, source_name, document_id, title, "
            "file_name, document_key, call_count, search_hit_count, read_count, "
            "cited_count, last_called_at FROM knowledge_document_usage_counts "
            "WHERE owner_user_id = :owner"
        )
        params: dict[str, Any] = {"owner": owner_user_id, "limit": limit}
        trimmed = (connector_id or "").strip()
        if trimmed:
            sql += " AND connector_id = :connector"
            params["connector"] = trimmed
        sql += " ORDER BY call_count DESC, last_called_at DESC, document_key ASC LIMIT :limit"
        try:
            async with self.engine.connect() as conn:
                rows = list((await conn.execute(text(sql), params)).mappings())
        except Exception:
            return None

        out: list[models.KnowledgeDocumentUsage] = []
        doc_keys: list[str] = []
        seen: set[str] = set()
        for row in rows:
            out.append(
                models.KnowledgeDocumentUsage(
                    connector_id=row_str(row, "connector_id"),
                    source_id=row_str(row, "source_id"),
                    source_name=row_str(row, "source_name"),
                    document_id=row_str(row, "document_id"),
                    title=row_str(row, "title"),
                    file_name=row_str(row, "file_name"),
                    call_count=row_int(row, "call_count"),
                    search_hit_count=row_int(row, "search_hit_count"),
                    read_count=row_int(row, "read_count"),
                    cited_count=row_int(row, "cited_count"),
                    last_called_at=row_time(row, "last_called_at"),
                )
            )
            doc_key = row_str(row, "document_key")
            if doc_key not in seen:
                seen.add(doc_key)
                doc_keys.append(doc_key)

        if doc_keys:
            top = await self._load_top_callers_by_doc(
                owner_user_id, connector_id, doc_keys, KNOWLEDGE_TOP_CALLERS_PER_DOC
            )
            for index, row in enumerate(rows):
                callers = top.get(
                    row_str(row, "connector_id") + "\x00" + row_str(row, "document_key")
                )
                if callers:
                    out[index].top_callers = callers
        return out

    async def _load_top_callers_by_doc(
        self,
        owner_user_id: int,
        connector_id: str,
        doc_keys: list[str],
        max_per_doc: int,
    ) -> dict[str, list[models.KnowledgeUsageCallerSummary]]:
        sql = (
            f"SELECT {EVENT_COLUMNS} FROM knowledge_usage_events "
            "WHERE owner_user_id = :owner AND document_key IN :keys"
        )
        params: dict[str, Any] = {"owner": owner_user_id}
        trimmed = (connector_id or "").strip()
        if trimmed:
            sql += " AND connector_id = :connector"
            params["connector"] = trimmed
        sql += " ORDER BY called_at DESC, id DESC"
        statement = text(sql).bindparams(bindparam("keys", expanding=True))
        try:
            async with self.engine.connect() as conn:
                rows = list(
                    (await conn.execute(statement, {**params, "keys": doc_keys})).mappings()
                )
        except Exception:
            return {}
        if not rows:
            return {}

        groups: dict[str, dict[str, models.KnowledgeUsageCallerSummary]] = {}
        for row in rows:
            composite = row_str(row, "connector_id") + "\x00" + row_str(row, "document_key")
            group = groups.setdefault(composite, {})
            caller = usage_caller_from_row(row)
            key, label, sub_label = caller_summary_identity(caller)
            summary = group.get(key)
            if summary is None:
                summary = models.KnowledgeUsageCallerSummary(
                    kind=caller.kind,
                    label=label,
                    sub_label=sub_label,
                    workflow_id=caller.workflow_id,
                    run_id=caller.run_id,
                    node_id=caller.node_id,
                    agent_id=caller.agent_id,
                    session_id=caller.session_id,
                    space_id=caller.space_id,
                    issue_id=caller.issue_id,
                    project_id=caller.project_id,
                    last_called_at=row_time(row, "called_at"),
                )
                group[key] = summary
            summary.call_count += 1
            if row_bool(row, "cited"):
                summary.cited_count += 1

        result: dict[str, list[models.KnowledgeUsageCallerSummary]] = {}
        for composite, group in groups.items():
            entries = list(group.values())
            entries.sort(
                key=lambda item: (
                    -item.call_count,
                    -_time_key(item.last_called_at),
                    item.label,
                )
            )
            if max_per_doc > 0 and len(entries) > max_per_doc:
                entries = entries[:max_per_doc]
            result[composite] = entries
        return result

    async def list_knowledge_usage_events(
        self, owner_user_id: int, filter_: models.KnowledgeUsageEventFilter
    ) -> models.KnowledgeUsageEventPage:
        page = models.KnowledgeUsageEventPage(items=[])
        limit = filter_.limit
        if limit <= 0:
            limit = 50
        limit = min(limit, 200)
        offset = max(filter_.offset, 0)

        where = ["owner_user_id = :owner"]
        params: dict[str, Any] = {"owner": owner_user_id}
        connector_id = (filter_.connector_id or "").strip()
        if connector_id:
            where.append("connector_id = :connector")
            params["connector"] = connector_id
        document_id = (filter_.document_id or "").strip()
        if document_id:
            where.append("document_id = :document")
            params["document"] = document_id
        caller_kind = (filter_.caller_kind or "").strip().lower()
        if caller_kind == "":
            pass
        elif caller_kind == "sop":
            where.append("caller_kind = :sop")
            params["sop"] = constants.KnowledgeCallerSOP
        elif caller_kind in ("role", "agent"):
            where.append("(agent_id <> '' OR agent_name <> '')")
        elif caller_kind == "chat":
            where.append("caller_kind IN :chat_kinds")
            params["chat_kinds"] = list(CHAT_CALLER_KINDS)
        else:
            where.append("caller_kind = :caller_kind")
            params["caller_kind"] = caller_kind
        keyword = (filter_.query or "").strip()
        if keyword:
            like = "%" + escape_sql_like(keyword) + "%"
            columns = (
                "title",
                "file_name",
                "document_id",
                "source_name",
                "query",
                "workflow_name",
                "agent_name",
                "node_name",
                "session_title",
                "space_title",
                "issue_title",
            )
            clauses = []
            for index, column in enumerate(columns):
                name = f"kw{index}"
                clauses.append(f"{column} LIKE :{name} ESCAPE '!'")
                params[name] = like
            where.append("(" + " OR ".join(clauses) + ")")

        where_sql = " AND ".join(where)
        statement = text(
            f"SELECT COUNT(*) FROM knowledge_usage_events WHERE {where_sql}"
        )
        if "chat_kinds" in params:
            statement = statement.bindparams(bindparam("chat_kinds", expanding=True))
        try:
            async with self.engine.connect() as conn:
                total = (await conn.execute(statement, params)).scalar() or 0
                page.total = int(total)
                if page.total == 0:
                    return page
                rows_sql = text(
                    f"SELECT {EVENT_COLUMNS} FROM knowledge_usage_events "
                    f"WHERE {where_sql} ORDER BY called_at DESC, id DESC "
                    "LIMIT :limit OFFSET :offset"
                )
                if "chat_kinds" in params:
                    rows_sql = rows_sql.bindparams(bindparam("chat_kinds", expanding=True))
                rows = list(
                    (
                        await conn.execute(
                            rows_sql, {**params, "limit": limit, "offset": offset}
                        )
                    ).mappings()
                )
        except Exception:
            return models.KnowledgeUsageEventPage(items=[])

        items = [
            models.KnowledgeUsageEvent(
                id=row_int(row, "id"),
                read_id=row_str(row, "read_id"),
                connector_id=row_str(row, "connector_id"),
                source_id=row_str(row, "source_id"),
                source_name=row_str(row, "source_name"),
                document_id=row_str(row, "document_id"),
                title=row_str(row, "title"),
                file_name=row_str(row, "file_name"),
                action=row_str(row, "action"),
                tool=row_str(row, "tool"),
                query=row_str(row, "query"),
                cited=row_bool(row, "cited"),
                called_at=row_time(row, "called_at"),
                caller=usage_caller_from_row(row),
            )
            for row in rows
        ]
        page.items = items
        page.has_more = offset + len(items) < page.total
        return page

    async def reset_knowledge_usage(
        self, owner_user_id: int, connector_id: str
    ) -> None:
        """Clear counters and caller events, scoped to one connector if given."""
        connector_id = (connector_id or "").strip()
        suffix = " AND connector_id = :connector" if connector_id else ""
        params: dict[str, Any] = {"owner": owner_user_id}
        if connector_id:
            params["connector"] = connector_id
        async with self.engine.begin() as conn:
            for table in (
                "knowledge_connector_usage_counts",
                "knowledge_document_usage_counts",
                "knowledge_usage_events",
            ):
                await conn.execute(
                    text(
                        f"DELETE FROM {table} WHERE owner_user_id = :owner{suffix}"
                    ),
                    params,
                )


def _time_key(value: dt.datetime | None) -> float:
    """Sort zero times last."""
    if value is None:
        return float("-inf")
    return value.replace(tzinfo=None).timestamp()


__all__ = [
    "CONNECTOR_COLUMNS",
    "EVENT_COLUMNS",
    "KnowledgeRepo",
    "connector_config_equal",
    "knowledge_connector_from_row",
    "normalize_connector_config",
    "reset_prune_clock",
    "should_prune_knowledge_usage_events",
    "usage_caller_from_row",
]