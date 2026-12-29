"""Project persistence.

Projects are JSON-payload rows with the owner,
key and business domain mirrored into indexed columns, and the member roster
lives in project_members.
"""

from __future__ import annotations

import copy
import hashlib
import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import apperr
from hhcortex.domain import models
from hhcortex.domain import project as project_rules
from hhcortex.domain.constants import (
    JoinRequestApproved,
    JoinRequestPending,
    JoinRequestRejected,
    JoinRequestWithdrawn,
    ProjectRoleMaintainer,
)

from ._db import (
    as_datetime,
    json_text,
    payload_value,
    time_ptr,
    upsert,
    utc_now,
)
from .projects_sop_detection import ProjectsSOPDetectionMixin


class ProjectConflictError(Exception):
    """Optimistic-concurrency or uniqueness conflict on a project write."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def project_id_conflict() -> ProjectConflictError:
    return ProjectConflictError("项目标识已被占用，请换一个", "project_id_conflict")


def project_members_version(owner_id: int, members: list[models.ProjectMember]) -> str:
    """Stable digest of the owner and the role-normalized roster, by user id."""
    ordered = sorted(members, key=lambda member: member.user_id)
    digest = hashlib.sha256()
    digest.update(f"owner:{owner_id}\n".encode())
    for member in ordered:
        role, _ = project_rules.normalize_project_member_role(member.role)
        digest.update(f"{member.user_id}:{role}\n".encode())
    return digest.hexdigest()


def _project_from_row(row) -> models.Project:
    value = row._mapping
    raw = payload_value(value["payload"])
    data = raw if isinstance(raw, dict) else {}
    stored = models.Project.from_wire(data)
    stored.owner_id = int(value["owner_user_id"] or 0)
    stored.business_domain_id = value["business_domain_id"] or ""
    updated = as_datetime(value["updated_at"])
    if updated is not None:
        stored.updated_at = updated
    return stored


def _join_request_from_row(row) -> models.ProjectJoinRequest | None:
    value = row._mapping
    reviewer = value["reviewer_user_id"]
    created = as_datetime(value["created_at"])
    updated = as_datetime(value["updated_at"])
    reviewed = as_datetime(value["reviewed_at"])
    return models.ProjectJoinRequest(
        id=int(value["id"] or 0),
        project_id=value["project_id"] or "",
        user_id=int(value["user_id"] or 0),
        role=value["role"] or "",
        reason=value["reason"] or "",
        status=value["status"] or "",
        reviewer_id=int(reviewer) if reviewer is not None else 0,
        created_at=created,
        updated_at=updated,
        reviewed_at=reviewed,
    )


class ProjectsRepo(ProjectsSOPDetectionMixin):
    """ProjectsRepo owns projects and their member rosters."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    async def projects(self) -> list[models.Project]:
        """List live projects; archived ones are left out."""
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT business_domain_id, id, owner_user_id, payload, updated_at "
                        "FROM projects"
                    )
                )
            ).fetchall()
            member_rows = (
                await conn.execute(
                    text("SELECT project_id, user_id, role FROM project_members ORDER BY user_id")
                )
            ).fetchall()
        members: dict[str, list[models.ProjectMember]] = {}
        for row in member_rows:
            value = row._mapping
            members.setdefault(value["project_id"], []).append(
                models.ProjectMember(user_id=int(value["user_id"]), role=value["role"] or "")
            )
        out: list[models.Project] = []
        for row in rows:
            stored = _project_from_row(row)
            if stored.archived_at is not None:
                continue
            stored.members = members.get(stored.id) or []
            stored.members_version = project_members_version(stored.owner_id, stored.members)
            out.append(stored)
        return sorted(out, key=lambda item: item.name)

    async def project(self, project_id: str) -> models.Project | None:
        async with self.engine.connect() as conn:
            return await self.project_in_tx(conn, project_id)

    async def project_in_tx(self, conn, project_id: str) -> models.Project | None:
        """Read a project with members on a caller's connection."""
        row = (
            await conn.execute(
                text(
                    "SELECT business_domain_id, id, owner_user_id, payload, updated_at "
                    "FROM projects WHERE id = :id"
                ),
                {"id": project_id},
            )
        ).first()
        if row is None:
            return None
        stored = _project_from_row(row)
        stored.members = await self._members_in_tx(conn, stored.id)
        stored.members_version = project_members_version(stored.owner_id, stored.members)
        return stored

    async def _members_in_tx(self, conn, project_id: str) -> list[models.ProjectMember]:
        rows = (
            await conn.execute(
                text(
                    "SELECT user_id, role FROM project_members WHERE project_id = :pid "
                    "ORDER BY user_id"
                ),
                {"pid": project_id},
            )
        ).fetchall()
        return [
            models.ProjectMember(user_id=int(row._mapping["user_id"]), role=row._mapping["role"] or "")
            for row in rows
        ]

    async def project_memberships(self, ids: list[str]) -> dict[str, models.Project]:
        """Identity, ownership and membership of many projects for authorization."""
        out: dict[str, models.Project] = {}
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            if not batch:
                continue
            placeholders = ", ".join(f":id{i}" for i in range(len(batch)))
            params = {f"id{i}": value for i, value in enumerate(batch)}
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id, owner_user_id FROM projects "
                            f"WHERE id IN ({placeholders})"
                        ),
                        params,
                    )
                ).fetchall()
                members = (
                    await conn.execute(
                        text(
                            "SELECT project_id, user_id FROM project_members "
                            f"WHERE project_id IN ({placeholders})"
                        ),
                        params,
                    )
                ).fetchall()
            for row in rows:
                value = row._mapping
                out[value["id"]] = models.Project(
                    id=value["id"], owner_id=int(value["owner_user_id"] or 0)
                )
            for row in members:
                value = row._mapping
                stored = out.get(value["project_id"])
                if stored is not None:
                    if stored.members is None:
                        stored.members = []
                    stored.members.append(models.ProjectMember(user_id=int(value["user_id"])))
        return out

    async def put_project(self, value: models.Project) -> None:
        await self._write_project(value, create_only=False)

    async def create_project(self, value: models.Project) -> None:
        await self._write_project(value, create_only=True)

    async def _write_project(self, value: models.Project, *, create_only: bool) -> None:
        value = copy.deepcopy(value)
        now = utc_now()
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT business_domain_id, id, owner_user_id, payload, created_at, updated_at "
                        "FROM projects WHERE id = :id"
                    ),
                    {"id": value.id},
                )
            ).first()
            if create_only and row is not None:
                raise project_id_conflict()
            value.created_at, value.updated_at = now, now
            current = row._mapping if row is not None else None
            if current is not None:
                members = await self._members_in_tx(conn, value.id)
                owner_id = int(current["owner_user_id"] or 0)
                if (
                    value.members is not None
                    and value.members_version != project_members_version(owner_id, members)
                ):
                    raise ProjectConflictError("项目成员已变化，请刷新项目后重试")
                if value.owner_id == 0:
                    value.owner_id = owner_id
                if value.members is None:
                    value.members = members
                created = as_datetime(current["created_at"])
                if created is not None:
                    value.created_at = created
            # Separate RSI settings endpoints own SOPDetection and EvolutionBudget;
            # saving general project settings must never clear them.
            value.sop_detection = None
            value.evolution_budget = None
            if current is not None:
                stored_raw = payload_value(current["payload"])
                if isinstance(stored_raw, dict):
                    stored = models.Project.from_wire(stored_raw)
                    value.sop_detection = stored.sop_detection
                    value.evolution_budget = stored.evolution_budget
            payload = copy.deepcopy(value)
            payload.members, payload.members_version = None, ""
            payload.git_token, payload.code_buddy_api_key = "", ""
            # Only SetProjectBusinessDomain owns the assignment.
            value.business_domain_id = current["business_domain_id"] if current is not None else ""
            payload.business_domain_id = value.business_domain_id
            values = {
                "id": value.id,
                "business_domain_id": value.business_domain_id,
                "project_key": value.key,
                "name": value.name,
                "owner_user_id": value.owner_id if value.owner_id > 0 else None,
                "payload": json_text(payload),
                "created_at": time_ptr(value.created_at),
                "updated_at": time_ptr(value.updated_at),
            }
            if create_only:
                exists = (
                    await conn.execute(
                        text("SELECT 1 FROM projects WHERE id = :id"), {"id": value.id}
                    )
                ).first()
                if exists is not None:
                    raise project_id_conflict()
                columns = ", ".join(values)
                placeholders = ", ".join(f":{name}" for name in values)
                await conn.execute(
                    text(f"INSERT INTO projects ({columns}) VALUES ({placeholders})"), values
                )
            else:
                await upsert(conn, "projects", values, is_mysql=self._is_mysql())
            await conn.execute(
                text("DELETE FROM project_members WHERE project_id = :id"), {"id": value.id}
            )
            for member in value.members or []:
                if member.user_id <= 0:
                    continue
                role = (member.role or "").strip() or "member"
                await upsert(
                    conn,
                    "project_members",
                    {
                        "project_id": value.id,
                        "user_id": member.user_id,
                        "role": role,
                        "created_at": time_ptr(utc_now()),
                    },
                    is_mysql=self._is_mysql(),
                )
            if value.owner_id > 0:
                # Backfill issue responsibility for issues that have no assignee.
                issue_rows = (
                    await conn.execute(
                        text(
                            "SELECT id, payload FROM issues WHERE project_id = :pid "
                            "AND assignee_user_id IS NULL"
                        ),
                        {"pid": value.id},
                    )
                ).fetchall()
                for issue_row in issue_rows:
                    raw = payload_value(issue_row._mapping["payload"])
                    if not isinstance(raw, dict):
                        continue
                    issue = models.Issue.from_wire(raw)
                    issue.assignee_user_id = value.owner_id
                    await conn.execute(
                        text(
                            "UPDATE issues SET assignee_user_id = :owner, payload = :payload "
                            "WHERE id = :id"
                        ),
                        {
                            "owner": value.owner_id,
                            "payload": json_text(issue),
                            "id": issue_row._mapping["id"],
                        },
                    )

    # --- join requests ------------------------------------------------------

    async def create_project_join_request(
        self, project_id: str, user_id: int, role: str, reason: str
    ) -> models.ProjectJoinRequest:
        """Record a pending request; one pending row per user and project."""
        async with self.engine.begin() as conn:
            project = (
                await conn.execute(
                    text(
                        "SELECT owner_user_id, payload FROM projects "
                        f"WHERE id = :id{self._lock_clause()}"
                    ),
                    {"id": project_id},
                )
            ).first()
            if project is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, "项目不存在")
            raw = payload_value(project._mapping["payload"])
            archived = models.Project.from_wire(raw) if isinstance(raw, dict) else models.Project()
            if archived.archived_at is not None:
                raise apperr.new(apperr.Kind.NOT_FOUND, "项目不存在或已删除")
            owner = project._mapping["owner_user_id"]
            if owner is not None and int(owner) == user_id:
                raise apperr.new(apperr.Kind.CONFLICT, "你已经是该项目的 Owner")
            members = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM project_members "
                        "WHERE project_id = :project_id AND user_id = :user_id"
                    ),
                    {"project_id": project_id, "user_id": user_id},
                )
            ).scalar()
            if members:
                raise apperr.new(apperr.Kind.CONFLICT, "你已经是该项目的成员")
            pending = (
                await conn.execute(
                    text(
                        "SELECT id FROM project_join_requests WHERE project_id = :project_id "
                        "AND user_id = :user_id AND status = :status"
                    ),
                    {
                        "project_id": project_id,
                        "user_id": user_id,
                        "status": JoinRequestPending,
                    },
                )
            ).first()
            if pending is not None:
                raise apperr.new(
                    apperr.Kind.CONFLICT, "已有待审批的申请，请等待处理"
                ).with_field("requestId", int(pending._mapping["id"]))
            now = time_ptr(utc_now())
            result = await conn.execute(
                text(
                    "INSERT INTO project_join_requests "
                    "(project_id, user_id, role, reason, status, created_at, updated_at) "
                    "VALUES (:project_id, :user_id, :role, :reason, :status, "
                    ":created_at, :updated_at)"
                ),
                {
                    "project_id": project_id,
                    "user_id": user_id,
                    "role": role,
                    "reason": reason,
                    "status": JoinRequestPending,
                    "created_at": now,
                    "updated_at": now,
                },
            )
            request_id = result.lastrowid
            if not request_id:
                stored = (
                    await conn.execute(
                        text(
                            "SELECT id FROM project_join_requests WHERE project_id = :project_id "
                            "AND user_id = :user_id AND status = :status ORDER BY id DESC LIMIT 1"
                        ),
                        {"project_id": project_id, "user_id": user_id, "status": JoinRequestPending},
                    )
                ).first()
                request_id = int(stored._mapping["id"]) if stored is not None else 0
            created = (
                await conn.execute(
                    text(
                        "SELECT id, project_id, user_id, role, reason, status, "
                        "reviewer_user_id, created_at, updated_at, reviewed_at "
                        "FROM project_join_requests WHERE id = :id"
                    ),
                    {"id": request_id},
                )
            ).first()
        value = _join_request_from_row(created) if created is not None else None
        if value is None:
            raise apperr.new(apperr.Kind.UNAVAILABLE, "加入申请写入后无法读取")
        return value

    async def project_join_request(self, request_id: int) -> models.ProjectJoinRequest | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, project_id, user_id, role, reason, status, "
                        "reviewer_user_id, created_at, updated_at, reviewed_at "
                        "FROM project_join_requests WHERE id = :id"
                    ),
                    {"id": request_id},
                )
            ).first()
        return _join_request_from_row(row) if row is not None else None

    async def project_join_requests(
        self, project_ids: list[str], user_id: int, status: str
    ) -> list[models.ProjectJoinRequest]:
        sql = (
            "SELECT id, project_id, user_id, role, reason, status, reviewer_user_id, "
            "created_at, updated_at, reviewed_at FROM project_join_requests"
        )
        clauses: list[str] = []
        params: dict[str, object] = {}
        if project_ids:
            placeholders = ", ".join(f":p{i}" for i in range(len(project_ids)))
            clauses.append(f"project_id IN ({placeholders})")
            params.update({f"p{i}": value for i, value in enumerate(project_ids)})
        if user_id > 0:
            clauses.append("user_id = :user_id")
            params["user_id"] = user_id
        if status:
            clauses.append("status = :status")
            params["status"] = status
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC"
        async with self.engine.connect() as conn:
            rows = (await conn.execute(text(sql), params)).fetchall()
        return [value for row in rows if (value := _join_request_from_row(row)) is not None]

    async def review_project_join_request(
        self, request_id: int, reviewer_id: int, admin: bool, approve: bool, role: str
    ) -> models.ProjectJoinRequest:
        """Settle a pending request; approval adds the applicant in one tx."""
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, project_id, user_id, role, reason, status, "
                        "reviewer_user_id, created_at, updated_at, reviewed_at "
                        f"FROM project_join_requests WHERE id = :id{self._lock_clause()}"
                    ),
                    {"id": request_id},
                )
            ).first()
            if row is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, "申请不存在")
            request = _join_request_from_row(row)
            if request.status != JoinRequestPending:
                raise apperr.new(apperr.Kind.CONFLICT, "申请已处理，请刷新后查看")
            project = (
                await conn.execute(
                    text(
                        "SELECT owner_user_id, payload FROM projects "
                        f"WHERE id = :id{self._lock_clause()}"
                    ),
                    {"id": request.project_id},
                )
            ).first()
            if project is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, "项目不存在或已删除")
            raw = payload_value(project._mapping["payload"])
            value = models.Project.from_wire(raw) if isinstance(raw, dict) else models.Project()
            if value.archived_at is not None:
                raise apperr.new(apperr.Kind.NOT_FOUND, "项目不存在或已删除")
            owner = project._mapping["owner_user_id"]
            value.owner_id = int(owner) if owner is not None else 0
            value.members = await self._members_in_tx(conn, request.project_id)
            if not admin and not project_rules.can_review_project_join(value, reviewer_id):
                raise apperr.new(
                    apperr.Kind.FORBIDDEN,
                    "只有项目 Owner、维护者或平台管理员可以审批加入申请",
                )
            if approve:
                role, valid = project_rules.normalize_project_member_role(role)
                if not valid:
                    raise apperr.new(
                        apperr.Kind.INVALID, "角色只能是 maintainer、member 或 viewer"
                    )
                if (
                    role == ProjectRoleMaintainer
                    and not admin
                    and value.owner_id != reviewer_id
                ):
                    raise apperr.new(
                        apperr.Kind.FORBIDDEN,
                        "只有项目 Owner 或平台管理员可以授予维护者角色",
                    )
                if value.owner_id == request.user_id or project_rules.project_member_role(
                    value, request.user_id
                ):
                    raise apperr.new(
                        apperr.Kind.CONFLICT, "申请人已是项目 Owner 或成员，请刷新后查看"
                    )
            now = time_ptr(utc_now())
            status = JoinRequestRejected
            decided_role = request.role
            if approve:
                status = JoinRequestApproved
                decided_role = role
                await conn.execute(
                    text(
                        "INSERT INTO project_members "
                        "(project_id, user_id, role, created_at) "
                        "VALUES (:project_id, :user_id, :role, :created_at)"
                    ),
                    {
                        "project_id": request.project_id,
                        "user_id": request.user_id,
                        "role": role,
                        "created_at": now,
                    },
                )
                await conn.execute(
                    text("UPDATE projects SET updated_at = :updated_at WHERE id = :id"),
                    {"updated_at": now, "id": request.project_id},
                )
            await conn.execute(
                text(
                    "UPDATE project_join_requests SET status = :status, "
                    "reviewer_user_id = :reviewer_user_id, reviewed_at = :reviewed_at, "
                    "role = :role, updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "status": status,
                    "reviewer_user_id": reviewer_id,
                    "reviewed_at": now,
                    "role": decided_role,
                    "updated_at": now,
                    "id": request_id,
                },
            )
            settled = (
                await conn.execute(
                    text(
                        "SELECT id, project_id, user_id, role, reason, status, "
                        "reviewer_user_id, created_at, updated_at, reviewed_at "
                        "FROM project_join_requests WHERE id = :id"
                    ),
                    {"id": request_id},
                )
            ).first()
        value = _join_request_from_row(settled) if settled is not None else None
        if value is None:
            raise apperr.new(apperr.Kind.UNAVAILABLE, "加入申请处理后无法读取")
        return value

    async def withdraw_project_join_request(
        self, request_id: int, user_id: int
    ) -> models.ProjectJoinRequest:
        """Let the applicant cancel a pending request."""
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, project_id, user_id, role, reason, status, "
                        "reviewer_user_id, created_at, updated_at, reviewed_at "
                        f"FROM project_join_requests WHERE id = :id{self._lock_clause()}"
                    ),
                    {"id": request_id},
                )
            ).first()
            if row is None:
                raise apperr.new(apperr.Kind.NOT_FOUND, "申请不存在")
            request = _join_request_from_row(row)
            if request.user_id != user_id:
                raise apperr.new(apperr.Kind.NOT_FOUND, "申请不存在")
            if request.status != JoinRequestPending:
                raise apperr.new(apperr.Kind.CONFLICT, "申请已处理，无法撤回")
            now = time_ptr(utc_now())
            await conn.execute(
                text(
                    "UPDATE project_join_requests SET status = :status, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {"status": JoinRequestWithdrawn, "updated_at": now, "id": request_id},
            )
        request.status = JoinRequestWithdrawn
        request.updated_at = utc_now()
        return request

    async def set_project_archived(
        self, project_id: str, at, by: int = 0
    ) -> None:
        """Delete (at != None) or restore (at is None) a project."""
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT payload FROM projects WHERE id = :id"), {"id": project_id}
                )
            ).first()
            if row is None:
                raise LookupError("project not found")
            raw = payload_value(row._mapping["payload"])
            payload = raw if isinstance(raw, dict) else {}
            if at is not None:
                payload["archivedAt"] = time_ptr(at)
                payload["archivedBy"] = by
            else:
                payload.pop("archivedAt", None)
                payload.pop("archivedBy", None)
            await conn.execute(
                text(
                    "UPDATE projects SET payload = :payload, updated_at = :updated_at "
                    "WHERE id = :id"
                ),
                {
                    "payload": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    "updated_at": time_ptr(utc_now()),
                    "id": project_id,
                },
            )


__all__ = [
    "ProjectConflictError",
    "ProjectsRepo",
    "project_id_conflict",
    "project_members_version",
]