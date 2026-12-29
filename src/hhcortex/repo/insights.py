"""Insight ingestion: completed external workflow executions.

Partner systems report executions with a
scoped token; the repository stores them as immutable rows that the read-only
analytics plane merges with native runs. Both the record id and the external
execution id are unique inside one source, so a retried delivery cannot be
counted twice, and a differing body under the same key is a conflict.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models

from ._db import as_datetime, json_text, payload_value, time_ptr, utc_now
from ._rows import row_int, row_str

ERR_INSIGHT_CONFLICT = "record ID or execution ID already exists with different content"

# Escaping these five characters inside strings keeps content hashes of
# re-delivered payloads stable.
_GO_JSON_ESCAPES = (
    ("<", "\\u003c"),
    (">", "\\u003e"),
    ("&", "\\u0026"),
    ("\u2028", "\\u2028"),
    ("\u2029", "\\u2029"),
)


class InsightConflictError(Exception):
    """Insight record or execution id already differs."""

    def __init__(self, message: str = ERR_INSIGHT_CONFLICT) -> None:
        super().__init__(message)


@dataclass
class InsightExecutionRow:
    """One stored execution: the analytics columns plus the decoded payload."""

    id: str
    execution_key: str
    source_id: str
    project_id: str
    user_id: int
    execution: models.InsightExecution
    content_hash: str
    finished_at: dt.datetime | None
    received_at: dt.datetime | None


def _go_payload(value: Any) -> str:
    """Marshal one insight payload as compact JSON."""
    raw = json_text(value)
    for char, escape in _GO_JSON_ESCAPES:
        raw = raw.replace(char, escape)
    return raw


def _decode_source(row) -> models.InsightSource:
    """Decode a source row, propagating payload errors."""
    raw = payload_value(row._mapping["payload"])
    if raw is None:
        raise ValueError("unexpected end of JSON input")
    source = models.InsightSource.from_wire(raw)
    # The revoked column is authoritative: it is the only mutable field.
    source.revoked_at = as_datetime(row._mapping["revoked_at"])
    return source


def _decode_execution(row) -> models.InsightExecution | None:
    try:
        raw = payload_value(row["payload"])
    except (TypeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return models.InsightExecution.from_wire(raw)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


class InsightsRepo:
    """InsightsRepo owns insight_sources and insight_executions."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        # The test database has one connection; SQLite ingests serialize in
        # process instead of relying on a row lock.
        self._ingest_lock = asyncio.Lock()

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    # --- sources ------------------------------------------------------------

    async def create_insight_source(
        self, source: models.InsightSource, token_hash: str
    ) -> None:
        """Store a new ingestion credential; a taken id raises."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO insight_sources "
                    "(id, project_id, token_hash, payload, expires_at, revoked_at) "
                    "VALUES (:id, :project, :hash, :payload, :expires, :revoked)"
                ),
                {
                    "id": source.id,
                    "project": source.project_id,
                    "hash": token_hash,
                    "payload": _go_payload(source),
                    "expires": time_ptr(source.expires_at),
                    "revoked": time_ptr(source.revoked_at),
                },
            )

    async def insight_source(self, source_id: str) -> models.InsightSource | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT payload, revoked_at FROM insight_sources WHERE id = :id"),
                    {"id": source_id},
                )
            ).first()
        if row is None:
            return None
        return _decode_source(row)

    async def insight_sources(self, project_id: str) -> list[models.InsightSource]:
        """Every credential of one project, ordered by id."""
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT payload, revoked_at FROM insight_sources "
                        "WHERE project_id = :project ORDER BY id"
                    ),
                    {"project": project_id},
                )
            ).fetchall()
        return [_decode_source(row) for row in rows]

    async def active_insight_source(
        self, token_hash: str, now: dt.datetime
    ) -> models.InsightSource | None:
        """The unrevoked, unexpired credential behind a presented token."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload, revoked_at FROM insight_sources "
                        "WHERE token_hash = :hash AND revoked_at IS NULL "
                        "AND expires_at > :now"
                    ),
                    {"hash": token_hash, "now": time_ptr(now)},
                )
            ).first()
        if row is None:
            return None
        return _decode_source(row)

    async def revoke_insight_source(self, source_id: str, now: dt.datetime) -> None:
        """Revoke once; a second call keeps the original revocation time."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE insight_sources SET revoked_at = :now "
                    "WHERE id = :id AND revoked_at IS NULL"
                ),
                {"now": time_ptr(now), "id": source_id},
            )

    # --- executions ---------------------------------------------------------

    async def ingest_insight_execution(
        self,
        source: models.InsightSource,
        execution: models.InsightExecution,
    ) -> bool:
        """Commit one immutable execution; returns whether it was a duplicate.

        The credential row is locked first so a concurrent revocation cannot
        race the insert on MySQL.
        """
        payload = _go_payload(execution)
        values = {
            "id": _hex_sha256(source.id + "\x00" + execution.id),
            "execution_key": _hex_sha256(
                source.id + "\x00" + execution.external_execution_id
            ),
            "source_id": source.id,
            "project_id": source.project_id,
            "user_id": int((source.user_mappings or {}).get(execution.external_user_id, 0)),
            "payload": payload,
            "content_hash": _hex_sha256(payload),
            "finished_at": time_ptr(execution.finished_at),
            "received_at": time_ptr(utc_now()),
        }
        if self._is_mysql():
            return await self._ingest_in_tx(values)
        async with self._ingest_lock:
            return await self._ingest_in_tx(values)

    async def _ingest_in_tx(self, values: dict[str, Any]) -> bool:
        lock = " FOR UPDATE" if self._is_mysql() else ""
        async with self.engine.begin() as conn:
            credential = (
                await conn.execute(
                    text(
                        "SELECT id FROM insight_sources WHERE id = :id "
                        "AND revoked_at IS NULL AND expires_at > :now" + lock
                    ),
                    {"id": values["source_id"], "now": time_ptr(utc_now())},
                )
            ).first()
            if credential is None:
                raise LookupError("insight source is revoked or expired")
            existing = (
                await conn.execute(
                    text(
                        "SELECT id, content_hash FROM insight_executions "
                        "WHERE id = :id OR execution_key = :key"
                    ),
                    {"id": values["id"], "key": values["execution_key"]},
                )
            ).first()
            if existing is not None:
                if (
                    row_str(existing._mapping, "id") == values["id"]
                    and row_str(existing._mapping, "content_hash")
                    == values["content_hash"]
                ):
                    return True
                raise InsightConflictError()
            await conn.execute(
                text(
                    "INSERT INTO insight_executions (id, execution_key, source_id, "
                    "project_id, user_id, payload, content_hash, finished_at, "
                    "received_at) VALUES (:id, :execution_key, :source_id, "
                    ":project_id, :user_id, :payload, :content_hash, :finished_at, "
                    ":received_at)"
                ),
                values,
            )
        return False

    async def insight_executions(
        self, filter: models.AnalyticsFilter
    ) -> list[InsightExecutionRow]:
        """Stored executions in completion order, narrowed by ``filter``."""
        where: list[str] = []
        params: dict[str, Any] = {}
        if filter.project_id:
            where.append("project_id = :project")
            params["project"] = filter.project_id
        if filter.project_ids is not None:
            if not filter.project_ids:
                return []
            where.append("project_id IN :projects")
            params["projects"] = list(filter.project_ids)
        if filter.user_id:
            where.append("user_id = :user")
            params["user"] = int(filter.user_id)
        if filter.from_ is not None and filter.from_.year > 1:
            where.append("finished_at >= :from")
            params["from"] = time_ptr(filter.from_)
        if filter.to is not None and filter.to.year > 1:
            where.append("finished_at <= :to")
            params["to"] = time_ptr(filter.to)
        sql = (
            "SELECT id, execution_key, source_id, project_id, user_id, payload, "
            "content_hash, finished_at, received_at FROM insight_executions"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY finished_at, id"
        query = text(sql)
        if "projects" in params:
            query = query.bindparams(bindparam("projects", expanding=True))
        async with self.engine.connect() as conn:
            rows = (await conn.execute(query, params)).mappings().all()
        out: list[InsightExecutionRow] = []
        for row in rows:
            execution = _decode_execution(row)
            if execution is None:
                continue
            out.append(
                InsightExecutionRow(
                    id=row_str(row, "id"),
                    execution_key=row_str(row, "execution_key"),
                    source_id=row_str(row, "source_id"),
                    project_id=row_str(row, "project_id"),
                    user_id=row_int(row, "user_id"),
                    execution=execution,
                    content_hash=row_str(row, "content_hash"),
                    finished_at=as_datetime(row["finished_at"]),
                    received_at=as_datetime(row["received_at"]),
                )
            )
        return out


def _hex_sha256(value: str) -> str:
    """Lowercase hex SHA-256 digest."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


__all__ = [
    "ERR_INSIGHT_CONFLICT",
    "InsightConflictError",
    "InsightExecutionRow",
    "InsightsRepo",
]