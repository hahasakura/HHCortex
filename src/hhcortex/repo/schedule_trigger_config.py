"""Project trigger config singleton."""

from __future__ import annotations

import copy

from sqlalchemy import text

from hhcortex.domain import models

from ._db import payload_json_text, payload_value
from ._rows import row_get

ERR_PROJECT_TRIGGER_CONFIG_EXISTS = "当前项目已有触发配置，请刷新后编辑已有配置"


class ProjectTriggerConfigExistsError(Exception):
    """Project trigger config already exists error."""

    def __init__(self) -> None:
        super().__init__(ERR_PROJECT_TRIGGER_CONFIG_EXISTS)


class ProjectTriggerConfigMixin:
    """CatalogRepo method serializing trigger config writes on the project row."""

    async def put_project_trigger_config(self, v: models.ScheduleJob) -> None:
        v = copy.deepcopy(v)
        lock = self._lock_clause()
        async with self._write_tx() as conn:
            project_row = (
                await conn.execute(
                    text("SELECT id FROM projects WHERE id = :id" + lock),
                    {"id": v.project_id},
                )
            ).first()
            if project_row is None:
                # Existing jobs may outlive their project record: allow in-place
                # edits, never creation or relocation.
                job_row = (
                    await conn.execute(
                        text("SELECT payload FROM schedule_jobs WHERE id = :id" + lock),
                        {"id": v.id},
                    )
                ).first()
                if job_row is None:
                    raise LookupError("record not found")
                raw = payload_value(row_get(job_row._mapping, "payload"))
                if not isinstance(raw, dict):
                    raise ValueError("schedule job payload is invalid")
                prior = models.ScheduleJob.from_wire(raw)
                if prior.project_id != v.project_id or prior.skip_dispatch:
                    raise LookupError("record not found")
            expr = payload_json_text("projectId", is_mysql=self._is_mysql())
            rows = (
                await conn.execute(
                    text(f"SELECT payload FROM schedule_jobs WHERE {expr} = :project"),
                    {"project": v.project_id},
                )
            ).fetchall()
            for row in rows:
                raw = payload_value(row_get(row._mapping, "payload"))
                if not isinstance(raw, dict):
                    raise ValueError("schedule job payload is invalid")
                existing = models.ScheduleJob.from_wire(raw)
                if not existing.skip_dispatch and existing.id != v.id:
                    raise ProjectTriggerConfigExistsError()
            await self._put_schedule_job_in_conn(conn, v)