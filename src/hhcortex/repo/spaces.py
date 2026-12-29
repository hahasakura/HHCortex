"""Requirement spaces: the conversation state layered on chat rooms.

A space links one requirement to members,
versioned artifacts and threads; every version of an artifact is kept.
"""

from __future__ import annotations

import copy
from typing import Any, TypeVar

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models

from ._db import json_text, payload_one, payload_value, time_ptr, upsert, utc_now

T = TypeVar("T")


class ArtifactConflictError(Exception):
    """Artifact conflict: an edit based on a stale artifact version."""

    def __init__(self) -> None:
        super().__init__("产物已被其他人更新，请刷新后再保存")


def _decode_payload(raw: Any, cls: type[T]) -> T | None:  # noqa: UP047
    """Decode one JSON payload column; ``None`` when the value is unusable."""
    if raw is None:
        return None
    try:
        value = payload_value(raw)
    except (TypeError, ValueError):
        return None
    if value is None:
        return None
    try:
        return cls.from_wire(value)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


class SpacesRepo:
    """SpacesRepo owns requirement_spaces, members, artifacts and threads."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    # --- spaces -------------------------------------------------------------

    async def space(self, space_id: str) -> models.RequirementSpace | None:
        async with self.engine.connect() as conn:
            return await payload_one(
                conn,
                "requirement_spaces",
                (space_id or "").strip(),
                models.RequirementSpace.from_wire,
            )

    async def put_space(self, value: models.RequirementSpace) -> None:
        value = copy.deepcopy(value)
        now = utc_now()
        old = await self.space(value.id)
        if old is not None:
            value.created_at = old.created_at
        elif value.created_at is None or value.created_at.year <= 1:
            value.created_at = now
        value.updated_at = now
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "requirement_spaces",
                {
                    "id": value.id,
                    "project_id": value.project_id,
                    "issue_id": value.issue_id,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                    "updated_at": time_ptr(value.updated_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def space_by_issue(self, issue_id: str) -> models.RequirementSpace | None:
        issue_id = (issue_id or "").strip()
        if issue_id == "":
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM requirement_spaces "
                        "WHERE issue_id = :issue ORDER BY created_at LIMIT 1"
                    ),
                    {"issue": issue_id},
                )
            ).first()
        if row is None:
            return None
        return _decode_payload(row._mapping["payload"], models.RequirementSpace)

    # --- members ------------------------------------------------------------

    async def space_members(self, space_id: str) -> list[models.SpaceMember]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT payload FROM space_members "
                        "WHERE space_id = :space ORDER BY created_at"
                    ),
                    {"space": (space_id or "").strip()},
                )
            ).fetchall()
        out: list[models.SpaceMember] = []
        for row in rows:
            item = _decode_payload(row._mapping["payload"], models.SpaceMember)
            if item is not None:
                out.append(item)
        return out

    async def put_space_member(self, value: models.SpaceMember) -> None:
        value = copy.deepcopy(value)
        if value.added_at is None or value.added_at.year <= 1:
            value.added_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "space_members",
                {
                    "space_id": value.space_id,
                    "user_id": value.user_id,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.added_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def delete_space_member(self, space_id: str, user_id: int) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM space_members "
                    "WHERE space_id = :space AND user_id = :user"
                ),
                {"space": space_id, "user": user_id},
            )

    # --- artifacts ----------------------------------------------------------

    async def space_artifacts(self, space_id: str) -> list[models.SpaceArtifact]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT payload FROM space_artifacts "
                        "WHERE space_id = :space ORDER BY created_at"
                    ),
                    {"space": (space_id or "").strip()},
                )
            ).fetchall()
        out: list[models.SpaceArtifact] = []
        for row in rows:
            item = _decode_payload(row._mapping["payload"], models.SpaceArtifact)
            if item is not None:
                out.append(item)
        return out

    async def space_artifact(
        self, space_id: str, artifact_id: str
    ) -> models.SpaceArtifact | None:
        async with self.engine.connect() as conn:
            item = await payload_one(
                conn,
                "space_artifacts",
                (artifact_id or "").strip(),
                models.SpaceArtifact.from_wire,
            )
        if item is None or item.space_id != (space_id or "").strip():
            return None
        return item

    async def put_space_artifact(
        self, value: models.SpaceArtifact, base_version: int
    ) -> models.SpaceArtifact:
        """Store a new version of ``value``; 0 creates the artifact."""
        value = copy.deepcopy(value)
        async with self.engine.begin() as conn:
            now = utc_now()
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM space_artifacts WHERE id = :id"
                        + self._lock_clause()
                    ),
                    {"id": value.id},
                )
            ).first()
            if row is None:
                if base_version != 0:
                    raise ArtifactConflictError()
                value.version, value.created_at = 1, now
            else:
                old = _decode_payload(row._mapping["payload"], models.SpaceArtifact)
                if old is None or old.space_id != value.space_id:
                    raise ValueError(f"artifact {value.id} belongs to another space")
                if base_version != old.version:
                    raise ArtifactConflictError()
                value.version, value.created_at = old.version + 1, old.created_at
            value.updated_at = now
            await upsert(
                conn,
                "space_artifacts",
                {
                    "id": value.id,
                    "space_id": value.space_id,
                    "kind": value.kind,
                    "version": value.version,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                    "updated_at": time_ptr(value.updated_at),
                },
                is_mysql=self._is_mysql(),
            )
            await upsert(
                conn,
                "space_artifact_revisions",
                {
                    "artifact_id": value.id,
                    "version": value.version,
                    "space_id": value.space_id,
                    "payload": json_text(value),
                    "created_at": time_ptr(now),
                },
                is_mysql=self._is_mysql(),
            )
        return value

    async def space_artifact_revisions(
        self, space_id: str, artifact_id: str
    ) -> list[models.SpaceArtifact]:
        """Every stored version, newest first, without bodies."""
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT payload FROM space_artifact_revisions "
                        "WHERE artifact_id = :artifact AND space_id = :space "
                        "ORDER BY version DESC"
                    ),
                    {"artifact": artifact_id, "space": space_id},
                )
            ).fetchall()
        out: list[models.SpaceArtifact] = []
        for row in rows:
            item = _decode_payload(row._mapping["payload"], models.SpaceArtifact)
            if item is not None:
                item.body = ""
                out.append(item)
        return out

    async def space_artifact_revision(
        self, space_id: str, artifact_id: str, version: int
    ) -> models.SpaceArtifact | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM space_artifact_revisions "
                        "WHERE artifact_id = :artifact AND space_id = :space "
                        "AND version = :version LIMIT 1"
                    ),
                    {"artifact": artifact_id, "space": space_id, "version": version},
                )
            ).first()
        if row is None:
            return None
        return _decode_payload(row._mapping["payload"], models.SpaceArtifact)

    async def delete_space_artifact(self, space_id: str, artifact_id: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM space_artifact_revisions "
                    "WHERE artifact_id = :artifact AND space_id = :space"
                ),
                {"artifact": artifact_id, "space": space_id},
            )
            await conn.execute(
                text(
                    "DELETE FROM space_artifacts "
                    "WHERE id = :artifact AND space_id = :space"
                ),
                {"artifact": artifact_id, "space": space_id},
            )

    # --- threads ------------------------------------------------------------

    async def space_threads(self, space_id: str) -> list[models.SpaceThread]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT payload FROM space_threads "
                        "WHERE space_id = :space ORDER BY created_at"
                    ),
                    {"space": (space_id or "").strip()},
                )
            ).fetchall()
        out: list[models.SpaceThread] = []
        for row in rows:
            item = _decode_payload(row._mapping["payload"], models.SpaceThread)
            if item is not None:
                out.append(item)
        return out

    async def space_thread(
        self, space_id: str, thread_id: str
    ) -> models.SpaceThread | None:
        async with self.engine.connect() as conn:
            item = await payload_one(
                conn,
                "space_threads",
                (thread_id or "").strip(),
                models.SpaceThread.from_wire,
            )
        if item is None or item.space_id != (space_id or "").strip():
            return None
        return item

    async def space_run_thread(
        self, space_id: str, run_id: str
    ) -> models.SpaceThread | None:
        """The thread attached to one dispatched run."""
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM space_threads "
                        "WHERE space_id = :space AND run_id = :run LIMIT 1"
                    ),
                    {"space": space_id, "run": run_id},
                )
            ).first()
        if row is None:
            return None
        return _decode_payload(row._mapping["payload"], models.SpaceThread)

    async def put_space_thread(self, value: models.SpaceThread) -> None:
        value = copy.deepcopy(value)
        if value.created_at is None or value.created_at.year <= 1:
            value.created_at = utc_now()
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "space_threads",
                {
                    "id": value.id,
                    "space_id": value.space_id,
                    "run_id": value.run_id,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                },
                is_mysql=self._is_mysql(),
            )


__all__ = ["ArtifactConflictError", "SpacesRepo"]