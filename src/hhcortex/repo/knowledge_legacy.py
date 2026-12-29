"""Legacy knowledge settings and review queue."""

from __future__ import annotations

import copy
import datetime as dt

from sqlalchemy import bindparam, text

from hhcortex.domain import models
from hhcortex.domain.constants import KnowledgeSubmissionPending

from ._db import json_text, payload_value, time_ptr, upsert_columns, utc_now
from .git_credentials import RecordNotFoundError

KNOWLEDGE_SETTINGS_ID = "default"


def _parse_dt(value: object) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value
    raw = str(value).strip()
    if raw == "":
        return None
    try:
        return dt.datetime.fromisoformat(raw)
    except ValueError:
        return None


def _knowledge_submission_from_row(row) -> models.KnowledgeSubmission:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    raw = payload_value(mapping.get("payload"))
    try:
        out = (
            models.KnowledgeSubmission.from_wire(raw)
            if isinstance(raw, dict)
            else models.KnowledgeSubmission()
        )
    except (TypeError, ValueError):
        out = models.KnowledgeSubmission()
    out.id = str(mapping.get("id") or "")
    out.project_id = str(mapping.get("project_id") or "")
    out.run_id = str(mapping.get("run_id") or "")
    out.artifact_id = str(mapping.get("artifact_id") or "")
    out.status = str(mapping.get("status") or "")
    created = _parse_dt(mapping.get("created_at"))
    if created is not None:
        out.created_at = created
    updated = _parse_dt(mapping.get("updated_at"))
    if updated is not None:
        out.updated_at = updated
    return out


class KnowledgeLegacyMixin:
    """Legacy knowledge_settings/knowledge_submissions compatibility methods."""

    async def knowledge_settings(self) -> models.KnowledgeSettings:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, payload, token, updated_at FROM knowledge_settings "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": KNOWLEDGE_SETTINGS_ID},
                )
            ).first()
        if row is None:
            return models.KnowledgeSettings()
        mapping = row._mapping
        raw = payload_value(mapping.get("payload"))
        try:
            out = (
                models.KnowledgeSettings.from_wire(raw)
                if isinstance(raw, dict)
                else models.KnowledgeSettings()
            )
        except (TypeError, ValueError):
            out = models.KnowledgeSettings()
        out.token = ""
        token = mapping.get("token")
        if token is not None:
            out.token = str(token)
        out.token_configured = out.token.strip() != ""
        updated = _parse_dt(mapping.get("updated_at"))
        if updated is not None:
            out.updated_at = updated
        return out

    async def put_knowledge_settings(self, settings: models.KnowledgeSettings) -> None:
        settings = copy.deepcopy(settings)
        now = utc_now()
        token = (settings.token or "").strip()
        settings.token = ""
        settings.token_configured = False
        settings.updated_at = now
        payload = json_text(settings)
        values = {
            "id": KNOWLEDGE_SETTINGS_ID,
            "payload": payload,
            "token": token if token != "" else None,
            "updated_at": time_ptr(now),
        }
        async with self.engine.begin() as conn:
            await upsert_columns(
                conn,
                "knowledge_settings",
                values,
                ["payload", "token", "updated_at"],
                is_mysql=self._is_mysql(),
            )

    async def knowledge_submissions(
        self, project_id: str, status: str, limit: int
    ) -> list[models.KnowledgeSubmission]:
        out: list[models.KnowledgeSubmission] = []
        if limit <= 0 or limit > 500:
            limit = 200
        clauses: list[str] = []
        params: dict[str, object] = {"limit": limit}
        project_id = (project_id or "").strip()
        status = (status or "").strip()
        if project_id != "":
            clauses.append("project_id = :project")
            params["project"] = project_id
        if status != "":
            clauses.append("status = :status")
            params["status"] = status
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id, project_id, run_id, artifact_id, status, payload, "
                            "created_at, updated_at FROM knowledge_submissions"
                            + where
                            + " ORDER BY updated_at DESC LIMIT :limit"
                        ),
                        params,
                    )
                ).fetchall()
        except Exception:
            return out
        for row in rows:
            item = _knowledge_submission_from_row(row)
            item.content = ""
            out.append(item)
        return out

    async def knowledge_submission(
        self, submission_id: str
    ) -> tuple[models.KnowledgeSubmission, bool]:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, project_id, run_id, artifact_id, status, payload, "
                        "created_at, updated_at FROM knowledge_submissions "
                        "WHERE id = :id LIMIT 1"
                    ),
                    {"id": (submission_id or "").strip()},
                )
            ).first()
        if row is None:
            return models.KnowledgeSubmission(), False
        return _knowledge_submission_from_row(row), True

    async def knowledge_submission_ids_by_artifact(
        self, artifact_ids: list[str]
    ) -> dict[str, str]:
        out: dict[str, str] = {}
        ids = list(artifact_ids)
        if not ids:
            return out
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id, artifact_id FROM knowledge_submissions "
                            "WHERE artifact_id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": ids},
                    )
                ).fetchall()
        except Exception:
            return out
        for row in rows:
            mapping = row._mapping
            artifact_id = (
                ""
                if mapping.get("artifact_id") is None
                else str(mapping["artifact_id"])
            )
            out[artifact_id] = str(mapping.get("id") or "")
        return out

    async def put_knowledge_submission(self, item: models.KnowledgeSubmission) -> None:
        item = copy.deepcopy(item)
        if (item.id or "").strip() == "":
            raise ValueError("knowledge submission id is required")
        now = utc_now()
        if item.created_at is None or item.created_at.year <= 1:
            item.created_at = now
        item.updated_at = now
        if item.status == "":
            item.status = KnowledgeSubmissionPending
        payload = json_text(item)
        async with self.engine.begin() as conn:
            await upsert_columns(
                conn,
                "knowledge_submissions",
                {
                    "id": item.id,
                    "project_id": item.project_id,
                    "run_id": item.run_id,
                    "artifact_id": item.artifact_id,
                    "status": item.status,
                    "payload": payload,
                    "created_at": time_ptr(item.created_at),
                    "updated_at": time_ptr(now),
                },
                [
                    "project_id",
                    "run_id",
                    "artifact_id",
                    "status",
                    "payload",
                    "updated_at",
                ],
                is_mysql=self._is_mysql(),
            )

    async def delete_knowledge_submission(self, submission_id: str) -> None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text("DELETE FROM knowledge_submissions WHERE id = :id"),
                {"id": (submission_id or "").strip()},
            )
        if (result.rowcount or 0) == 0:
            raise RecordNotFoundError("record not found")