"""Project RSI settings: SOP detection and evolution budget.

These fields are written only by
their dedicated settings endpoints; the general project save preserves them.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from hhcortex.domain import models

from ._db import json_text, payload_json_text, payload_value
from ._rows import row_get, row_str


@dataclass
class SOPDetectionProject:
    id: str = ""
    config: models.SOPDetectionConfig = field(
        default_factory=models.SOPDetectionConfig
    )


def _decode_payload_project(raw: Any) -> models.Project:
    value = payload_value(raw)
    if value is None:
        return models.Project()
    return models.Project.from_wire(value)


class ProjectsSOPDetectionMixin:
    """ProjectsRepo methods for SOP detection config and evolution budget."""

    async def sop_detection_projects(self) -> list[SOPDetectionProject]:
        enabled = payload_json_text("sopDetection.enabled", is_mysql=self._is_mysql())
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, payload FROM projects WHERE "
                        f"{enabled} = :truth OR {enabled} = :one ORDER BY id"
                    ),
                    {"truth": "true", "one": 1},
                )
            ).fetchall()
        out: list[SOPDetectionProject] = []
        for row in rows:
            mapping = row._mapping if hasattr(row, "_mapping") else row
            try:
                project = _decode_payload_project(row_get(mapping, "payload"))
            except (TypeError, ValueError, KeyError):
                continue
            if (
                project.archived_at is None
                and project.sop_detection is not None
                and project.sop_detection.enabled
            ):
                out.append(
                    SOPDetectionProject(
                        id=row_str(mapping, "id"),
                        config=project.sop_detection,
                    )
                )
        return out

    async def put_sop_detection(
        self, project_id: str, setting: models.SOPDetectionConfig
    ) -> None:
        setting = copy.deepcopy(setting)
        lock = self._lock_clause()
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT payload FROM projects WHERE id = :id" + lock),
                    {"id": project_id},
                )
            ).first()
            if row is None:
                raise LookupError("record not found")
            project = _decode_payload_project(row[0])
            if project.archived_at is not None:
                raise LookupError("record not found")
            current = project.sop_detection
            if current is not None and current.enabled and setting.enabled:
                setting.enabled_at = current.enabled_at
            project.sop_detection = setting
            await conn.execute(
                text("UPDATE projects SET payload = :payload WHERE id = :id"),
                {"payload": json_text(project), "id": project_id},
            )

    async def put_evolution_budget(
        self, project_id: str, budget: models.EvoBudgetConfig
    ) -> None:
        budget = copy.deepcopy(budget)
        lock = self._lock_clause()
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT payload FROM projects WHERE id = :id" + lock),
                    {"id": project_id},
                )
            ).first()
            if row is None:
                raise LookupError("record not found")
            project = _decode_payload_project(row[0])
            if project.archived_at is not None:
                raise LookupError("record not found")
            project.evolution_budget = budget
            await conn.execute(
                text("UPDATE projects SET payload = :payload WHERE id = :id"),
                {"payload": json_text(project), "id": project_id},
            )