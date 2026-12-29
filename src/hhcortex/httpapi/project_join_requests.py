"""Project join-request handlers (methods mixed into ``ProjectsHandlers``)."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .business_permissions import repo_call, server_of


def _domain_project():
    try:
        from hhcortex.domain import project as project_rules
    except Exception:
        return None
    return project_rules


def _normalize_role(raw: str) -> tuple[str, bool]:
    rules = _domain_project()
    func = getattr(rules, "normalize_project_member_role", None) if rules is not None else None
    if callable(func):
        role, ok = func(raw)
        return str(role or ""), bool(ok)
    value = (raw or "").strip().lower()
    if value == "":
        return "member", True
    if value in ("maintainer", "member", "viewer"):
        return value, True
    return "", False


def _can_review(project: Any, user_id: int) -> bool:
    rules = _domain_project()
    func = getattr(rules, "can_review_project_join", None) if rules is not None else None
    if callable(func):
        return bool(func(project, user_id))
    if project is None:
        return False
    if int(getattr(project, "owner_id", 0) or 0) == user_id:
        return True
    for member in getattr(project, "members", None) or []:
        if int(getattr(member, "user_id", 0) or 0) == user_id:
            role = str(getattr(member, "role", "") or "").strip().lower()
            return role == "maintainer"
    return False


def _has_member(project: Any, user_id: int) -> bool:
    rules = _domain_project()
    func = getattr(rules, "project_has_member", None) if rules is not None else None
    if callable(func):
        return bool(func(project, user_id))
    if project is None:
        return False
    for member in getattr(project, "members", None) or []:
        if int(getattr(member, "user_id", 0) or 0) == user_id:
            return True
    return False


def _project_conflict_app_error(message: str, code: str) -> Any:
    try:
        from hhcortex import apperr

        return apperr.new(apperr.Kind.CONFLICT, message).with_field("code", code)
    except Exception:
        return gh.HTTPError(409, message)


def join_role_grantable(project: Any, user_id: int, admin: bool, role: str) -> bool:
    if role in ("member", "viewer"):
        return True
    return role == "maintainer" and (
        admin or int(getattr(project, "owner_id", 0) or 0) == user_id
    )


class ProjectJoinRequestsMixin:
    """Join-request routes for projectsHandlers."""

    async def _join_request_user(self, request: Request) -> tuple[int, Response | None]:
        user = await ac.request_user(request, True, server_of(self))
        uid = int(getattr(user, "id", 0) or 0) if user is not None else 0
        if user is None or uid <= 0:
            return 0, gh.json_response({"error": "请先登录"}, 401)
        return uid, None

    async def createJoinRequest(self, request: Request) -> Response:
        uid, denied = await self._join_request_user(request)
        if denied is not None:
            return denied
        project_id = str(request.path_params.get("id", "") or "")
        project = await repo_call(
            self, "projects", ("project", "Project"), project_id, default=None
        )
        if project is None or getattr(project, "archived_at", None) is not None:
            return gh.json_response({"error": "项目不存在或已删除"}, 404)
        members = getattr(project, "members", None) or []
        if int(getattr(project, "owner_id", 0) or 0) == 0 and len(members) == 0:
            return gh.json_response({"error": "该项目对所有人开放，无需申请"}, 400)
        body = await gh.decode(request)
        if not isinstance(body, dict):
            body = {}
        role, valid = _normalize_role(str(body.get("role") or ""))
        if not valid or not join_role_grantable(project, uid, False, role):
            return gh.json_response({"error": "只能申请成员或只读角色"}, 400)
        reason = str(body.get("reason") or "").strip()
        if len(reason) > 500:
            return gh.json_response({"error": "申请理由不能超过 500 字"}, 400)
        try:
            value = await repo_call(
                self,
                "projects",
                ("create_project_join_request", "CreateProjectJoinRequest"),
                str(getattr(project, "id", "") or ""),
                uid,
                role,
                reason,
                default=None,
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(value, 200)

    async def joinRequests(self, request: Request) -> Response:
        uid, denied = await self._join_request_user(request)
        if denied is not None:
            return denied
        raw_project = gh.query(request, "projectId", "").strip()
        project_ids = [raw_project] if raw_project != "" else []
        status = gh.query(request, "status", "").strip()
        try:
            all_requests = await repo_call(
                self,
                "projects",
                ("project_join_requests", "ProjectJoinRequests"),
                project_ids,
                0,
                status,
                default=[],
            )
        except Exception as exc:
            return gh.respond(exc)
        admin = bool(await ac.is_platform_admin(request, server_of(self)))
        cache: dict[str, tuple[bool, bool]] = {}
        out: list[dict[str, Any]] = []
        for value in list(all_requests or []):
            project_id = str(getattr(value, "project_id", "") or "")
            if project_id not in cache:
                project = await repo_call(
                    self, "projects", ("project", "Project"), project_id, default=None
                )
                found = project is not None
                may_review = admin or (found and _can_review(project, uid))
                member = found and _has_member(project, uid)
                cache[project_id] = (may_review, member)
            may_review, member = cache[project_id]
            if may_review or int(getattr(value, "user_id", 0) or 0) == uid:
                wire = value.to_wire() if callable(getattr(value, "to_wire", None)) else dict(value)
                wire["viewerIsProjectMember"] = bool(member)
                out.append(wire)
        return gh.json_response(out, 200)

    async def _review_join_request(self, request: Request, approve: bool) -> Response:
        uid, denied = await self._join_request_user(request)
        if denied is not None:
            return denied
        try:
            request_id = int(str(request.path_params.get("id", "") or ""))
        except (TypeError, ValueError):
            request_id = 0
        value = await repo_call(
            self, "projects", ("project_join_request", "ProjectJoinRequest"), request_id, default=None
        )
        if value is None:
            return gh.json_response({"error": "申请不存在"}, 404)
        project_id = str(getattr(value, "project_id", "") or "")
        project = await repo_call(
            self, "projects", ("project", "Project"), project_id, default=None
        )
        admin = bool(await ac.is_platform_admin(request, server_of(self)))
        if project is None or (not admin and not _can_review(project, uid)):
            return gh.json_response(
                {"error": "只有项目 Owner、维护者或平台管理员可以审批加入申请"}, 403
            )
        body = await gh.decode_optional(request)
        if not isinstance(body, dict):
            body = {}
        role = str(getattr(value, "role", "") or "")
        requested_role = str(body.get("role") or "")
        if requested_role.strip() != "":
            role, valid = _normalize_role(requested_role)
            if not valid:
                return gh.json_response({"error": "角色只能是 maintainer、member 或 viewer"}, 400)
        if approve and not join_role_grantable(project, uid, admin, role):
            return gh.json_response(
                {"error": "只有项目 Owner 或平台管理员可以授予维护者角色"}, 403
            )
        try:
            updated = await repo_call(
                self,
                "projects",
                ("review_project_join_request", "ReviewProjectJoinRequest"),
                request_id,
                uid,
                admin,
                approve,
                role,
                default=None,
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(updated, 200)

    async def approveJoinRequest(self, request: Request) -> Response:
        return await self._review_join_request(request, True)

    async def rejectJoinRequest(self, request: Request) -> Response:
        return await self._review_join_request(request, False)

    async def withdrawJoinRequest(self, request: Request) -> Response:
        uid, denied = await self._join_request_user(request)
        if denied is not None:
            return denied
        try:
            request_id = int(str(request.path_params.get("id", "") or ""))
        except (TypeError, ValueError):
            request_id = 0
        try:
            value = await repo_call(
                self,
                "projects",
                ("withdraw_project_join_request", "WithdrawProjectJoinRequest"),
                request_id,
                uid,
                default=None,
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(value, 200)


__all__ = [
    "ProjectJoinRequestsMixin",
    "join_role_grantable",
]