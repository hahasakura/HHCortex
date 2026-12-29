"""Batch MCP server catalog writes."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from hhcortex.domain import assets, models
from hhcortex.domain.mcp_masking import restore_masked_mcp_secrets

from ._db import json_text, payload_value, time_ptr, utc_now
from ._rows import row_get

ERR_MCP_SERVER_CHANGED = "MCP 已被创建或更改，请刷新后重试"
ERR_MCP_IMPORT_DUPLICATE_ID = "导入批次中存在重复的 MCP id，请检查 id 大小写后重试"


class MCPServerChangedError(Exception):
    """MCP server changed error."""

    def __init__(self) -> None:
        super().__init__(ERR_MCP_SERVER_CHANGED)


class MCPImportDuplicateIDError(Exception):
    """MCP import duplicate id error."""

    def __init__(self) -> None:
        super().__init__(ERR_MCP_IMPORT_DUPLICATE_ID)


@dataclass
class MCPServerChange:
    """The stored definition used to authorize the write.

    An empty ``previous.id`` means the ID must be unused.
    """

    definition: models.MCPServerDefinition = field(
        default_factory=models.MCPServerDefinition
    )
    previous: models.MCPServerDefinition = field(
        default_factory=models.MCPServerDefinition
    )


class MCPServersBatchMixin:
    """CatalogRepo batch save with lock-checked scope and owner."""

    async def save_mcp_servers(
        self, changes: list[MCPServerChange]
    ) -> list[models.MCPServerDefinition]:
        saved: list[models.MCPServerDefinition] = []
        written_ids: set[str] = set()
        async with self._write_tx() as conn:
            for change in changes:
                value = await self._save_mcp_server_in_conn(
                    conn, change, written_ids
                )
                written_ids.add(value.id)
                saved.append(value)
        return saved

    async def _save_mcp_server_in_conn(self, conn, change, written_ids):
        value = copy.deepcopy(change.definition)
        value.scope = (value.scope or "").strip()
        row = (
            await conn.execute(
                text(
                    "SELECT id, payload FROM mcp_servers WHERE id = :id"
                    + self._lock_clause()
                ),
                {"id": value.id},
            )
        ).first()
        if row is None:
            if (change.previous.id or "") != "":
                raise MCPServerChangedError()
        else:
            mapping = row._mapping
            row_id = str(mapping.get("id") or "")
            if row_id in written_ids:
                raise MCPImportDuplicateIDError()
            raw = payload_value(row_get(mapping, "payload"))
            if not isinstance(raw, dict):
                raise ValueError("mcp server payload is invalid")
            current = models.MCPServerDefinition.from_wire(raw)
            current.scope = (current.scope or "").strip()
            previous = change.previous
            if (
                (previous.id or "") == ""
                or current.scope != previous.scope
                or current.project_id != previous.project_id
                or current.owner_user_id != previous.owner_user_id
                or current.market_id != previous.market_id
            ):
                raise MCPServerChangedError()
            value.id = row_id
            if (
                value.scope == current.scope
                and value.project_id == current.project_id
                and value.owner_user_id == current.owner_user_id
            ):
                restore_masked_mcp_secrets(value, current)
            if value.file_refs is None:
                value.file_refs = current.file_refs
        assets.validate_mcp_server(value)
        value.updated_at = utc_now()
        payload = json_text(value)
        updated = time_ptr(value.updated_at)
        try:
            if row is not None:
                row_id = str(row._mapping.get("id") or "")
                await conn.execute(
                    text(
                        "UPDATE mcp_servers SET name = :name, payload = :payload, "
                        "updated_at = :updated WHERE id = :id"
                    ),
                    {
                        "name": value.name,
                        "payload": payload,
                        "updated": updated,
                        "id": row_id,
                    },
                )
            else:
                await conn.execute(
                    text(
                        "INSERT INTO mcp_servers (id, name, payload, updated_at) "
                        "VALUES (:id, :name, :payload, :updated)"
                    ),
                    {
                        "id": value.id,
                        "name": value.name,
                        "payload": payload,
                        "updated": updated,
                    },
                )
        except IntegrityError as err:
            raise MCPServerChangedError() from err
        return value