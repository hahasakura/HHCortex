"""Task reservations: one row per LOOP dispatch, keyed by the task id.

The primary key is the cross-instance
idempotency key, so a repeated dispatch returns the stored reservation.
"""

from __future__ import annotations

import copy

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models

from ._db import json_text, payload_list, payload_one, time_ptr, upsert, utc_now


class TasksRepo:
    """TasksRepo owns tasks(跨实例幂等记录)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    async def tasks(self) -> list[models.Task]:
        async with self.engine.connect() as conn:
            out = await payload_list(conn, "tasks", models.Task.from_wire)
        return sorted(out, key=lambda task: task.created_at or utc_now(), reverse=True)

    async def task(self, task_id: str) -> models.Task | None:
        async with self.engine.connect() as conn:
            return await payload_one(conn, "tasks", task_id, models.Task.from_wire)

    async def release_task_reservation(self, task_id: str) -> None:
        """Remove an unstarted dispatch so it can be retried."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM tasks WHERE id = :id AND status = :status "
                    "AND COALESCE(run_id, '') = ''"
                ),
                {"id": task_id, "status": "queued"},
            )

    async def put_task(self, value: models.Task) -> None:
        value = copy.deepcopy(value)
        now = utc_now()
        old = await self.task(value.id)
        value.created_at = old.created_at if old is not None else now
        value.updated_at = now
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "tasks",
                {
                    "id": value.id,
                    "issue_id": value.issue_id,
                    "run_id": value.run_id,
                    "status": value.status,
                    "payload": json_text(value),
                    "created_at": time_ptr(value.created_at),
                    "updated_at": time_ptr(value.updated_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def update_task_status(self, value: models.Task, status: str) -> None:
        """Reconcile an existing task without re-creating a deleted one."""
        value.status, value.updated_at = status, utc_now()
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE tasks SET status = :status, payload = :payload, updated_at = :updated_at "
                    "WHERE id = :id AND issue_id = :issue_id AND COALESCE(run_id, '') = :run_id"
                ),
                {
                    "status": value.status,
                    "payload": json_text(value),
                    "updated_at": time_ptr(value.updated_at),
                    "id": value.id,
                    "issue_id": value.issue_id,
                    "run_id": value.run_id or "",
                },
            )

    async def create_task(self, value: models.Task) -> tuple[models.Task, bool]:
        """Reserve a task in its own transaction; returns (row, created)."""
        value = copy.deepcopy(value)
        async with self.engine.begin() as conn:
            return await self._create_task_in_tx(conn, value)

    async def _create_task_in_tx(self, conn, value: models.Task) -> tuple[models.Task, bool]:
        """Insert if absent; return the stored row and whether this call created it."""
        if not (value.id or "").strip() or not (value.issue_id or "").strip():
            raise ValueError("task id and issue id are required")
        now = utc_now()
        value.created_at, value.updated_at = now, now
        columns = {
            "id": value.id,
            "issue_id": value.issue_id,
            "run_id": value.run_id,
            "status": value.status,
            "payload": json_text(value),
            "created_at": time_ptr(value.created_at),
            "updated_at": time_ptr(value.updated_at),
        }
        names = sorted(columns)
        placeholders = ", ".join(f":{name}" for name in names)
        verb = "INSERT IGNORE" if self._is_mysql() else "INSERT OR IGNORE"
        result = await conn.execute(
            text(f"{verb} INTO tasks ({', '.join(names)}) VALUES ({placeholders})"), columns
        )
        if result.rowcount:
            return value, True
        existing = await payload_one(conn, "tasks", value.id, models.Task.from_wire)
        if existing is None:
            raise ValueError("task reservation was not persisted")
        return existing, False

    async def _delete_issue_tasks_in_tx(self, conn, issue_id: str) -> None:
        await conn.execute(
            text("DELETE FROM tasks WHERE issue_id = :issue_id"), {"issue_id": issue_id}
        )

    async def issue_has_tasks(self, issue_id: str) -> bool:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT 1 FROM tasks WHERE issue_id = :issue_id LIMIT 1"),
                    {"issue_id": issue_id},
                )
            ).first()
        return row is not None


__all__ = ["TasksRepo"]