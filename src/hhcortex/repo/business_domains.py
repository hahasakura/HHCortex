"""Business domains and project assignments."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import models

from ._db import as_datetime, json_text, payload_value, time_ptr, upsert, utc_now
from .errors import (
    BusinessAssignmentConflictError,
    BusinessAssignmentForbiddenError,
    BusinessDomainConflictError,
    BusinessDomainNotFoundError,
)


def _naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _decode_domain(raw) -> models.BusinessDomain | None:
    if not isinstance(raw, dict):
        return None
    return models.BusinessDomain.from_wire(raw)


class BusinessDomainsRepo:
    """BusinessDomainsRepo owns the business-domain dictionary."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    async def business_domains(self) -> list[models.BusinessDomain]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(text("SELECT payload FROM business_domains ORDER BY name, id"))
            ).fetchall()
        out: list[models.BusinessDomain] = []
        for row in rows:
            value = _decode_domain(payload_value(row._mapping["payload"]))
            if value is not None:
                out.append(value)
        return out

    async def business_domain(self, domain_id: str) -> models.BusinessDomain:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT payload FROM business_domains WHERE id = :id"),
                    {"id": domain_id},
                )
            ).first()
        if row is None:
            raise BusinessDomainNotFoundError(domain_id)
        value = _decode_domain(payload_value(row._mapping["payload"]))
        if value is None:
            raise BusinessDomainNotFoundError(domain_id)
        return value

    async def put_business_domain(
        self, value: models.BusinessDomain, expected_updated_at: dt.datetime | None = None
    ) -> None:
        value.id = (value.id or "").strip()
        value.name = (value.name or "").strip()
        if not value.id or not value.name:
            raise ValueError("业务域标识和名称不能为空")
        expected = _naive_utc(expected_updated_at)
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT payload FROM business_domains "
                        f"WHERE id = :id{self._lock_clause()}"
                    ),
                    {"id": value.id},
                )
            ).first()
            previous: models.BusinessDomain | None = None
            if row is not None:
                previous = _decode_domain(payload_value(row._mapping["payload"]))
            exists = row is not None
            # MySQL DATETIME truncates precision; compare the exact payload version.
            if expected is None:
                if exists:
                    raise BusinessDomainConflictError()
            elif not exists or previous is None or _naive_utc(previous.updated_at) != expected:
                raise BusinessDomainConflictError()
            now = utc_now()
            value.updated_at = now
            value.created_at = now if previous is None else previous.created_at
            values = {
                "id": value.id,
                "name": value.name,
                "active": bool(value.active),
                "payload": json_text(value),
                "created_at": time_ptr(value.created_at),
                "updated_at": time_ptr(value.updated_at),
            }
            if exists:
                await conn.execute(
                    text(
                        "UPDATE business_domains SET name = :name, active = :active, "
                        "payload = :payload, updated_at = :updated_at WHERE id = :id"
                    ),
                    values,
                )
            else:
                await upsert(conn, "business_domains", values, is_mysql=self._is_mysql())

    # --- project assignments ------------------------------------------------

    async def set_project_business_domain(
        self,
        project_id: str,
        expected_id: str,
        target_id: str,
        actor_id: int,
        reason: str,
        owner_only: bool,
    ) -> None:
        """Validate the target and record a compare-and-swap assignment."""
        async with self.engine.begin() as conn:
            project = (
                await conn.execute(
                    text(
                        "SELECT owner_user_id, business_domain_id FROM projects "
                        f"WHERE id = :id{self._lock_clause()}"
                    ),
                    {"id": project_id},
                )
            ).first()
            if project is None:
                raise BusinessDomainNotFoundError(project_id)
            owner = project._mapping["owner_user_id"]
            current_id = project._mapping["business_domain_id"] or ""
            if owner_only and (
                actor_id <= 0 or owner is None or int(owner) != actor_id or current_id != ""
            ):
                raise BusinessAssignmentForbiddenError()
            if current_id != expected_id:
                raise BusinessAssignmentConflictError()
            if expected_id == target_id:
                return
            if target_id != "":
                target = (
                    await conn.execute(
                        text(
                            "SELECT active FROM business_domains "
                            f"WHERE id = :id{self._lock_clause()}"
                        ),
                        {"id": target_id},
                    )
                ).first()
                if target is None:
                    raise BusinessDomainNotFoundError(target_id)
                if not target._mapping["active"]:
                    raise ValueError("已停用的业务域不能接收项目")
            now = utc_now()
            await conn.execute(
                text(
                    "UPDATE projects SET business_domain_id = :domain_id, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {"domain_id": target_id, "updated_at": time_ptr(now), "id": project_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO business_domain_assignments "
                    "(project_id, from_domain_id, to_domain_id, actor_id, reason, created_at) "
                    "VALUES (:project_id, :from_domain_id, :to_domain_id, :actor_id, "
                    ":reason, :created_at)"
                ),
                {
                    "project_id": project_id,
                    "from_domain_id": expected_id,
                    "to_domain_id": target_id,
                    "actor_id": actor_id,
                    "reason": (reason or "").strip(),
                    "created_at": time_ptr(now),
                },
            )

    async def project_business_domain_history(
        self, project_id: str
    ) -> list[models.BusinessDomainAssignment]:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, project_id, from_domain_id, to_domain_id, actor_id, "
                        "reason, created_at FROM business_domain_assignments "
                        "WHERE project_id = :project_id ORDER BY id DESC LIMIT 100"
                    ),
                    {"project_id": project_id},
                )
            ).fetchall()
        out: list[models.BusinessDomainAssignment] = []
        for row in rows:
            value = row._mapping
            created = as_datetime(value["created_at"])
            out.append(
                models.BusinessDomainAssignment(
                    id=int(value["id"] or 0),
                    project_id=value["project_id"] or "",
                    from_domain_id=value["from_domain_id"] or "",
                    to_domain_id=value["to_domain_id"] or "",
                    actor_id=int(value["actor_id"] or 0),
                    reason=value["reason"] or "",
                    created_at=created if created is not None else dt.datetime.min,
                )
            )
        return out


__all__ = ["BusinessDomainsRepo"]