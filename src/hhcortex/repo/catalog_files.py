"""The catalog repo owns skill and MCP file persistence through this mixin so ``CatalogRepo`` remains the single owner of the catalog domain."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import assets, constants, models

from ._db import json_text, payload_one, time_ptr, upsert, utc_now


class SkillExistsError(Exception):
    """Skill already exists error."""

    def __init__(self, message: str = "skill id already exists") -> None:
        super().__init__(message)


class SkillChangedError(Exception):
    """Skill changed error."""

    def __init__(self, message: str = "skill changed") -> None:
        super().__init__(message)


@dataclass
class SkillFileInput:
    """One binary skill file to persist."""

    path: str = ""
    content: bytes = b""
    mode: int = 0


class CatalogFilesMixin:
    engine: AsyncEngine

    def _is_mysql(self) -> bool:  # pragma: no cover - supplied by CatalogRepo
        raise NotImplementedError

    # --- skill files --------------------------------------------------------

    async def skill_file_refs(self, skill_id: str) -> list[models.SkillFileRef] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT path, size, sha256, unix_mode, updated_at "
                            "FROM skill_files WHERE skill_id = :id ORDER BY path"
                        ),
                        {"id": skill_id},
                    )
                ).mappings()
                return [_skill_file_ref(row) for row in rows]
        except Exception:
            return None

    async def skill_file_content(self, skill_id: str, path: str) -> bytes | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT content FROM skill_files "
                        "WHERE skill_id = :id AND path = :path"
                    ),
                    {"id": skill_id, "path": path},
                )
            ).first()
        if row is None:
            return None
        return _as_bytes(row[0])

    async def skill_file_contents(self, skill_id: str) -> dict[str, bytes] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT path, content FROM skill_files WHERE skill_id = :id"),
                        {"id": skill_id},
                    )
                ).all()
        except Exception:
            return None
        return {str(row[0]): _as_bytes(row[1]) for row in rows}

    async def skill_file_total_bytes(self, skill_id: str) -> int:
        try:
            async with self.engine.connect() as conn:
                total = (
                    await conn.execute(
                        text(
                            "SELECT COALESCE(SUM(size), 0) FROM skill_files "
                            "WHERE skill_id = :id"
                        ),
                        {"id": skill_id},
                    )
                ).scalar()
        except Exception:
            return 0
        return int(total or 0)

    async def put_skill_files(
        self, skill_id: str, files: list[SkillFileInput]
    ) -> None:
        if not skill_id:
            raise ValueError("skill id is required")
        if not files:
            raise ValueError("no skill files to store")
        now = utc_now()
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM skill_files WHERE skill_id = :id"), {"id": skill_id}
            )
            for file in files:
                await _write_skill_file_row(conn, skill_id, file, now, self._is_mysql())
            await _refresh_skill_file_refs(conn, skill_id, now, self._is_mysql())

    async def create_skill(self, value: models.SkillDefinition) -> None:
        value = copy.deepcopy(value)
        value.file_refs = []
        if not value.content:
            value.updated_at = utc_now()
            async with self.engine.begin() as conn:
                await _insert_skill(conn, value)
            return
        body = value.content.encode()
        value.content = ""
        await self.put_skill_snapshot(
            value, [SkillFileInput(path="SKILL.md", content=body)], create=True
        )

    async def put_skill_snapshot(
        self,
        value: models.SkillDefinition,
        files: list[SkillFileInput],
        *,
        create: bool,
    ) -> None:
        value = copy.deepcopy(value)
        if not value.id or not value.name:
            raise ValueError("skill id and name are required")
        if not files:
            raise ValueError("no skill files to store")
        previous_updated_at = value.updated_at
        now = utc_now()
        value.updated_at = now
        async with self.engine.begin() as conn:
            if create:
                await _insert_skill(conn, value)
            else:
                statement = "SELECT payload FROM skills WHERE id = :id"
                if self._is_mysql():
                    statement += " FOR UPDATE"
                row = (
                    await conn.execute(text(statement), {"id": value.id})
                ).first()
                if row is None:
                    raise SkillChangedError
                current = models.SkillDefinition.from_wire(_decode_payload(row[0]))
                if current.project_id != value.project_id or not _same_time(
                    current.updated_at, previous_updated_at
                ):
                    raise SkillChangedError
                value.id = current.id
                await conn.execute(
                    text(
                        "UPDATE skills SET name = :name, payload = :payload, "
                        "updated_at = :updated_at WHERE id = :id"
                    ),
                    {
                        "id": value.id,
                        "name": value.name,
                        "payload": json_text(value),
                        "updated_at": time_ptr(now),
                    },
                )
            await conn.execute(
                text("DELETE FROM skill_files WHERE skill_id = :id"), {"id": value.id}
            )
            for file in files:
                await _write_skill_file_row(
                    conn, value.id, file, now, self._is_mysql()
                )
            await _refresh_skill_file_refs(
                conn, value.id, now, self._is_mysql()
            )

    async def delete_skill_file(self, skill_id: str, path: str) -> None:
        if not skill_id or not path:
            raise ValueError("skill id and path are required")
        now = utc_now()
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM skill_files WHERE skill_id = :id AND path = :path"),
                {"id": skill_id, "path": path},
            )
            await _refresh_skill_file_refs(conn, skill_id, now, self._is_mysql())

    async def delete_skill_files(self, skill_id: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM skill_files WHERE skill_id = :id"), {"id": skill_id}
            )

    # --- MCP files ----------------------------------------------------------

    async def mcp_file_refs(self, mcp_id: str) -> list[models.MCPFileRef] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT path, size, sha256, unix_mode, updated_at "
                            "FROM mcp_files WHERE mcp_id = :id ORDER BY path"
                        ),
                        {"id": mcp_id},
                    )
                ).mappings()
                return [_mcp_file_ref(row) for row in rows]
        except Exception:
            return None

    async def mcp_file_content(self, mcp_id: str, file_path: str) -> bytes | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT content FROM mcp_files "
                        "WHERE mcp_id = :id AND path = :path"
                    ),
                    {"id": mcp_id, "path": file_path},
                )
            ).first()
        if row is None:
            return None
        return _as_bytes(row[0])

    async def mcp_file_contents(self, mcp_id: str) -> dict[str, bytes] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT path, content FROM mcp_files WHERE mcp_id = :id"),
                        {"id": mcp_id},
                    )
                ).all()
        except Exception:
            return None
        return {str(row[0]): _as_bytes(row[1]) for row in rows}

    async def put_mcp_files(self, mcp_id: str, files: list[SkillFileInput]) -> None:
        if not mcp_id:
            raise ValueError("MCP id is required")
        if not files:
            raise ValueError("no MCP files to store")
        now = utc_now()
        async with self.engine.begin() as conn:
            if (
                await payload_one(
                    conn, "mcp_servers", mcp_id, models.MCPServerDefinition.from_wire
                )
                is None
            ):
                raise ValueError(f"MCP {mcp_id} not found")
            await conn.execute(
                text("DELETE FROM mcp_files WHERE mcp_id = :id"), {"id": mcp_id}
            )
            for file in files:
                assets.validate_relative_file_path(file.path)
                if len(file.content) > constants.MCPFileMaxBytes:
                    raise ValueError(f"MCP 文件 {file.path} 超过 1MB 限制")
                await upsert(
                    conn,
                    "mcp_files",
                    {
                        "mcp_id": mcp_id,
                        "path": file.path,
                        "content": file.content,
                        "size": len(file.content),
                        "sha256": hashlib.sha256(file.content).hexdigest(),
                        "unix_mode": assets.normalize_skill_file_mode(file.mode),
                        "updated_at": now,
                    },
                    is_mysql=self._is_mysql(),
                )
            await _refresh_mcp_file_refs(conn, mcp_id, now, self._is_mysql())

    async def delete_mcp_file(self, mcp_id: str, file_path: str) -> None:
        if not mcp_id or not file_path:
            raise ValueError("MCP id and path are required")
        now = utc_now()
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM mcp_files WHERE mcp_id = :id AND path = :path"),
                {"id": mcp_id, "path": file_path},
            )
            await _refresh_mcp_file_refs(conn, mcp_id, now, self._is_mysql())


# ---------------------------------------------------------------------------
# helpers


def _as_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    if value is None:
        return b""
    return str(value).encode()


def _decode_payload(raw: Any) -> Any:
    import json

    if isinstance(raw, bytes | bytearray | memoryview):
        raw = bytes(raw).decode("utf-8")
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _same_time(left: dt.datetime | None, right: dt.datetime | None) -> bool:
    if left is None or right is None:
        return left is right
    return left.replace(tzinfo=None) == right.replace(tzinfo=None)


def _skill_file_ref(row: Any) -> models.SkillFileRef:
    from ._db import as_datetime

    return models.SkillFileRef(
        path=str(row["path"]),
        size=int(row["size"] or 0),
        sha256=str(row["sha256"] or ""),
        mode=int(row["unix_mode"] or 0),
        updated_at=as_datetime(row["updated_at"]),
    )


def _mcp_file_ref(row: Any) -> models.MCPFileRef:
    from ._db import as_datetime

    return models.MCPFileRef(
        path=str(row["path"]),
        size=int(row["size"] or 0),
        sha256=str(row["sha256"] or ""),
        mode=int(row["unix_mode"] or 0),
        updated_at=as_datetime(row["updated_at"]),
    )


async def _insert_skill(conn: Any, value: models.SkillDefinition) -> None:
    try:
        await conn.execute(
            text(
                "INSERT INTO skills (id, name, payload, updated_at) "
                "VALUES (:id, :name, :payload, :updated_at)"
            ),
            {
                "id": value.id,
                "name": value.name,
                "payload": json_text(value),
                "updated_at": time_ptr(value.updated_at),
            },
        )
    except IntegrityError as err:
        raise SkillExistsError from err


async def _write_skill_file_row(
    conn: Any, skill_id: str, file: SkillFileInput, now: dt.datetime, is_mysql: bool
) -> None:
    assets.validate_relative_file_path(file.path)
    if len(file.content) > constants.SkillFileMaxBytes:
        raise ValueError(
            f"skill 文件 {file.path} 超过 {constants.SkillFileMaxBytes >> 20}MB 限制"
        )
    await upsert(
        conn,
        "skill_files",
        {
            "skill_id": skill_id,
            "path": file.path,
            "content": file.content,
            "size": len(file.content),
            "sha256": hashlib.sha256(file.content).hexdigest(),
            "unix_mode": assets.normalize_skill_file_mode(file.mode),
            "updated_at": now,
        },
        is_mysql=is_mysql,
    )


async def _skill_file_rows(conn: Any, skill_id: str) -> list[models.SkillFileRef]:
    rows = (
        await conn.execute(
            text(
                "SELECT path, size, sha256, unix_mode, updated_at FROM skill_files "
                "WHERE skill_id = :id ORDER BY path"
            ),
            {"id": skill_id},
        )
    ).mappings()
    return [_skill_file_ref(row) for row in rows]


async def _refresh_skill_file_refs(
    conn: Any, skill_id: str, now: dt.datetime, is_mysql: bool
) -> None:
    skill = await payload_one(conn, "skills", skill_id, models.SkillDefinition.from_wire)
    if skill is None:
        raise ValueError(f"skill {skill_id} not found")
    skill.file_refs = await _skill_file_rows(conn, skill_id)
    skill.updated_at = now
    await upsert(
        conn,
        "skills",
        {
            "id": skill.id,
            "name": skill.name,
            "payload": json_text(skill),
            "updated_at": time_ptr(now),
        },
        is_mysql=is_mysql,
    )


async def _mcp_file_rows(conn: Any, mcp_id: str) -> list[models.MCPFileRef]:
    rows = (
        await conn.execute(
            text(
                "SELECT path, size, sha256, unix_mode, updated_at FROM mcp_files "
                "WHERE mcp_id = :id ORDER BY path"
            ),
            {"id": mcp_id},
        )
    ).mappings()
    return [_mcp_file_ref(row) for row in rows]


async def _refresh_mcp_file_refs(
    conn: Any, mcp_id: str, now: dt.datetime, is_mysql: bool
) -> None:
    server = await payload_one(
        conn, "mcp_servers", mcp_id, models.MCPServerDefinition.from_wire
    )
    if server is None:
        raise ValueError(f"MCP {mcp_id} not found")
    server.file_refs = await _mcp_file_rows(conn, mcp_id)
    server.updated_at = now
    await upsert(
        conn,
        "mcp_servers",
        {
            "id": server.id,
            "name": server.name,
            "payload": json_text(server),
            "updated_at": time_ptr(now),
        },
        is_mysql=is_mysql,
    )


__all__ = [
    "CatalogFilesMixin",
    "SkillChangedError",
    "SkillExistsError",
    "SkillFileInput",
]