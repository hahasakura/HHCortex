"""Project settings, archive and join-request HTTP handlers."""

from __future__ import annotations

import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import project_access as pa
from .business_permissions import (
    business_domain_identity,
    maybe_ok,
    now_utc,
    repo_call,
    server_of,
)
from .project_join_requests import ProjectJoinRequestsMixin
from .server import HandlerBase

logger = logging.getLogger(__name__)


async def _call(handler: Any, subrepo_name: str, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    return await repo_call(handler, subrepo_name, names, *args, default=default)


async def _known_workflow(store: Any, workflow_id: str) -> bool:
    from hhcortex.repo.catalog import default_workflow_id

    ident = (workflow_id or "").strip()
    if ident == "":
        return False
    catalog = getattr(store, "catalog", None)
    workflow = None
    if catalog is not None:
        method = getattr(catalog, "workflow", None)
        if callable(method):
            workflow = await gh.await_maybe(method(ident))
    if workflow is not None:
        return True
    return ident == default_workflow_id("tapd", "requirement") or ident == default_workflow_id("gongfeng", "issue")


async def normalize_project_sop_bindings(
    store: Any, project_id: str, items: list[Any] | None
) -> list[Any]:
    """Validate SOP bindings, workflows and assignees."""
    from hhcortex.domain.workflow import normalize_sop_bindings

    bindings = normalize_sop_bindings(items)
    users = getattr(store, "users", None) if store is not None else None
    catalog = getattr(store, "catalog", None) if store is not None else None
    for binding in bindings:
        if not await _known_workflow(store, binding.workflow_id):
            raise ValueError(f"LOOP {binding.workflow_id} 不存在")
        if int(binding.assignee_user_id or 0) > 0:
            user = None
            if users is not None:
                method = getattr(users, "user", None)
                if callable(method):
                    user = await gh.await_maybe(method(binding.assignee_user_id))
            if user is None:
                raise ValueError("步骤责任人必须是有效用户")
        workflow = None
        if catalog is not None:
            method = getattr(catalog, "workflow", None)
            if callable(method):
                workflow = await gh.await_maybe(method(binding.workflow_id))
        if workflow is not None:
            wf_project = str(getattr(workflow, "project_id", "") or "").strip()
            if (
                wf_project != ""
                and wf_project != project_id
                and not bool(getattr(workflow, "shared", False))
                and not bool(getattr(workflow, "generic", False))
            ):
                raise ValueError(f"LOOP {binding.workflow_id} 不属于当前项目")
    return bindings


class ProjectsHandlers(HandlerBase, ProjectJoinRequestsMixin):
    """projectsHandlers: project settings, archive and business-domain assignment."""

    async def _project(self, project_id: str) -> Any:
        try:
            value = await _call(self, "projects", ("project", "Project"), project_id, default=None)
        except Exception as exc:
            if type(exc).__name__ == "LookupError":
                return None
            raise
        project, _found = await maybe_ok(value)
        return project

    async def projects(self, request: Request) -> Response:
        server = server_of(self)
        if request.method == "GET":
            try:
                all_projects = await _call(
                    self, "projects", ("projects", "Projects"), default=[]
                )
            except Exception as exc:
                return gh.respond(exc)
            projects = list(all_projects or [])
            if gh.query(request, "scope", "").strip().lower() == "all":
                from hhcortex.domain.project import public_project, public_project_summary

                out: list[Any] = []
                for project in projects:
                    if await pa.project_read_allowed(request, server, project):
                        out.append(public_project(project))
                    else:
                        out.append(public_project_summary(project))
                return gh.json_response(out, 200)
            visible = await pa.filter_visible_projects(request, server, projects)
            from hhcortex.domain.project import public_projects

            return gh.json_response(public_projects(visible), 200)

        if request.method not in ("PUT", "POST"):
            return gh.not_found_text()

        from hhcortex.domain.models import Project

        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        try:
            v = Project.from_wire(body)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        tapd_clear = bool(body.get("tapdClear", False))
        create_only = bool(body.get("createOnly", False))
        if v.id == "" or v.name == "":
            return gh.json_response({"error": "id and name are required"}, 400)

        existing = await self._project(v.id)
        exists = existing is not None
        if not exists:
            from hhcortex.domain.ids import validate_resource_id

            try:
                validate_resource_id(v.id)
            except Exception as exc:
                return gh.json_response({"error": "项目" + str(exc)}, 400)
        if v.business_domain_id != "" and (
            not exists or v.business_domain_id != existing.business_domain_id
        ):
            return gh.json_response({"error": "请通过业务域归属接口调整项目归属"}, 400)
        if exists:
            v.business_domain_id = existing.business_domain_id
        if exists and existing.archived_at is not None and not create_only:
            return gh.json_response(
                {
                    "error": (
                        "项目「"
                        + existing.name
                        + "」已删除，标识 "
                        + existing.id
                        + " 仍被占用；请换一个标识，或先恢复该项目"
                    )
                },
                409,
            )
        v.archived_at = None
        v.archived_by = 0

        if ac.auth_required():
            user = await ac.request_user(request, True, server)
            if user is None:
                return gh.json_response({"error": "请先登录"}, 401)
            admin = await ac.is_platform_admin(request, server)
            user_id = int(getattr(user, "id", 0) or 0)
            if not admin and (not exists or not create_only):
                if exists and existing.owner_id != user_id:
                    return gh.json_response(
                        {"error": "只有项目 Owner 或平台管理员可以修改项目设置"}, 403
                    )
                if not exists:
                    if v.owner_id == 0:
                        v.owner_id = user_id
                    if v.owner_id != user_id:
                        return gh.json_response(
                            {"error": "新项目 Owner 必须为当前用户"}, 403
                        )

        if exists and create_only:
            return gh.json_response(
                {"code": "project_id_conflict", "error": "项目标识已被占用，请换一个"}, 409
            )

        is_new = not exists
        if exists:
            if v.owner_id == 0:
                v.owner_id = existing.owner_id
            if v.sop_bindings is None:
                v.sop_bindings = existing.sop_bindings
            if v.sop_playbooks is None:
                v.sop_playbooks = existing.sop_playbooks

        try:
            await self.apply_project_playbook(v)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)

        from hhcortex.repo.catalog import GENERIC_BACKEND_DELIVERY_WORKFLOW_ID

        if is_new and str(v.workflow_id or "").strip() == "":
            v.workflow_id = GENERIC_BACKEND_DELIVERY_WORKFLOW_ID

        if v.owner_id > 0:
            owner = await _call(self, "users", ("user", "User"), v.owner_id, default=None)
            owner_obj, owner_found = await maybe_ok(owner)
            if not owner_found or owner_obj is None:
                return gh.json_response(
                    {"error": "project owner must reference an existing user"}, 400
                )

        from hhcortex.domain.project import normalize_project_member_role

        seen_members: set[int] = set()
        for member in list(v.members or []):
            role, ok = normalize_project_member_role(member.role)
            if not ok:
                return gh.json_response(
                    {"error": "project member role must be maintainer, member or viewer"}, 400
                )
            member.role = role
            if member.user_id <= 0 or member.user_id in seen_members:
                return gh.json_response(
                    {"error": "project members must reference unique existing users"}, 400
                )
            member_user = await _call(
                self, "users", ("user", "User"), member.user_id, default=None
            )
            member_obj, member_found = await maybe_ok(member_user)
            if not member_found or member_obj is None:
                return gh.json_response(
                    {"error": "project member must reference an existing user"}, 400
                )
            seen_members.add(member.user_id)

        if v.default_repository_id != "":
            repository = await _call(
                self, "catalog", ("repository", "Repository"), v.default_repository_id, default=None
            )
            repo_obj, repo_found = await maybe_ok(repository)
            if (
                not repo_found
                or repo_obj is None
                or str(getattr(repo_obj, "project_id", "") or "") != v.id
            ):
                return gh.json_response(
                    {"error": "default repository must belong to project"}, 400
                )

        if v.key == "":
            v.key = v.id.upper()
        v.tapd_workspace_id = (v.tapd_workspace_id or "").strip()
        v.tapd_iteration_id = (v.tapd_iteration_id or "").strip()
        current = await self._project(v.id)
        if current is not None:
            if tapd_clear:
                v.tapd_workspace_id = ""
                v.tapd_iteration_id = ""
            else:
                if v.tapd_workspace_id == "":
                    v.tapd_workspace_id = current.tapd_workspace_id
                if v.tapd_iteration_id == "":
                    v.tapd_iteration_id = current.tapd_iteration_id
        elif tapd_clear:
            v.tapd_workspace_id = ""
            v.tapd_iteration_id = ""

        from hhcortex.domain.run_eval import (
            effective_run_eval_policy,
            run_eval_policy_is_zero,
        )

        if current is not None and run_eval_policy_is_zero(v.run_eval):
            v.run_eval = current.run_eval
        elif not run_eval_policy_is_zero(v.run_eval):
            v.run_eval = effective_run_eval_policy(v.run_eval)

        if exists and v.members is not None and v.members_version == "":
            return gh.json_response(
                {"error": "更新成员名单需要 membersVersion，请刷新项目后重试"}, 409
            )

        try:
            if is_new:
                await _call(self, "projects", ("create_project", "CreateProject"), v)
            else:
                await _call(self, "projects", ("put_project", "PutProject"), v)
        except Exception as exc:
            if type(exc).__name__ == "ProjectConflictError":
                body_out: dict[str, Any] = {"error": str(exc)}
                code = str(getattr(exc, "code", "") or "")
                if code:
                    body_out["code"] = code
                ordered = {key: body_out[key] for key in sorted(body_out)}
                return gh.json_response(ordered, 409)
            return gh.respond(exc)

        if is_new:
            try:
                from . import mcp as mcp_module
                from . import mcp_market

                ensure_err = await mcp_market.ensure_default_project_mcps(self.store, v.id)
                if ensure_err is not None:
                    logger.warning("ensure default MCPs for project %s: %s", v.id, ensure_err)
                else:
                    await mcp_module.configure_sync(server, self.store)
            except Exception as exc:
                logger.warning("ensure default MCPs for project %s: %s", v.id, exc)

        stored = await self._project(v.id)
        from hhcortex.domain.project import public_project

        return gh.json_response(public_project(stored if stored is not None else Project()), 200)

    async def apply_project_playbook(self, project: Any) -> None:
        if project is None:
            return
        from hhcortex.domain.workflow import (
            normalize_sop_playbooks,
            project_default_playbook,
        )

        if project.sop_playbooks is not None:
            books = normalize_sop_playbooks(project.sop_playbooks)
            for book in books:
                bindings = await normalize_project_sop_bindings(
                    self.store, project.id, book.bindings
                )
                book.bindings = bindings
            project.sop_playbooks = books
            book, ok = project_default_playbook(project)
            if ok and len(book.bindings) > 0:
                project.workflow_id = book.bindings[0].workflow_id
            return
        if project.sop_bindings is None:
            return
        bindings = await normalize_project_sop_bindings(
            self.store, project.id, project.sop_bindings
        )
        if len(bindings) == 0:
            project.sop_bindings = None
            return
        project.sop_bindings = bindings
        project.workflow_id = bindings[0].workflow_id

    async def project_detail(self, request: Request) -> Response:
        project_id = str(request.path_params.get("id", "") or "")
        project = await self._project(project_id)
        if project is None:
            return gh.json_response({"error": "project not found"}, 404)
        denied = await pa.require_project_reader(request, server_of(self), project.id)
        if denied is not None:
            return denied
        from hhcortex.domain.project import public_project

        return gh.json_response(public_project(project), 200)

    async def deleteProject(self, request: Request) -> Response:
        project, uid, denied = await self.project_for_archive(request)
        if denied is not None:
            return denied
        if project.archived_at is not None:
            return gh.json_response({"error": "项目不存在或已删除"}, 404)
        blockers = await self.project_delete_blockers(project.id)
        if blockers:
            return gh.json_response(
                {
                    "error": "项目「"
                    + project.name
                    + "」还有"
                    + "、".join(blockers)
                    + "，请先停止后再删除"
                },
                409,
            )
        try:
            await _call(
                self,
                "projects",
                ("set_project_archived", "SetProjectArchived"),
                project.id,
                now_utc(),
                uid,
            )
        except Exception as exc:
            return gh.respond(exc)
        stored = await self._project(project.id)
        from hhcortex.domain.models import Project
        from hhcortex.domain.project import public_project

        return gh.json_response(public_project(stored if stored is not None else Project()), 200)

    async def restoreProject(self, request: Request) -> Response:
        project, _uid, denied = await self.project_for_archive(request)
        if denied is not None:
            return denied
        if project.archived_at is not None:
            try:
                await _call(
                    self,
                    "projects",
                    ("set_project_archived", "SetProjectArchived"),
                    project.id,
                    None,
                    0,
                )
            except Exception as exc:
                return gh.respond(exc)
        stored = await self._project(project.id)
        from hhcortex.domain.models import Project
        from hhcortex.domain.project import public_project

        return gh.json_response(public_project(stored if stored is not None else Project()), 200)

    async def project_for_archive(self, request: Request) -> tuple[Any, int, Response | None]:
        project_id = str(request.path_params.get("id", "") or "")
        project = await self._project(project_id)
        if project is None:
            return None, 0, gh.json_response({"error": "项目不存在"}, 404)
        if not ac.auth_required():
            return project, 0, None
        user = await ac.request_user(request, True, server_of(self))
        if user is None:
            return None, 0, gh.json_response({"error": "请先登录"}, 401)
        user_id = int(getattr(user, "id", 0) or 0)
        if project.owner_id != user_id and not await ac.is_platform_admin(request, server_of(self)):
            return None, 0, gh.json_response(
                {"error": "只有项目 Owner 或平台管理员可以删除或恢复项目"}, 403
            )
        return project, user_id, None

    async def project_delete_blockers(self, project_id: str) -> list[str]:
        from hhcortex.domain.models import AnalyticsFilter
        from hhcortex.domain.run_eval import terminal_run_status

        out: list[str] = []
        try:
            runs = await _call(
                self,
                "runs",
                ("run_summaries_for", "RunSummariesFor"),
                AnalyticsFilter(project_ids=[project_id]),
                "",
                default=None,
            )
        except Exception:
            return ["运行记录无法读取"]
        runs = list(runs or [])
        issue_project: dict[str, str] = {}
        for run in runs:
            ctx = getattr(run, "execution_context", None)
            issue_id = str(getattr(ctx, "issue_id", "") or "")
            if (
                issue_id
                and not str(getattr(ctx, "project_id", "") or "").strip()
                and issue_id not in issue_project
            ):
                issue = await _call(
                    self, "issues", ("issue", "Issue"), issue_id, default=None
                )
                issue_obj, found = await maybe_ok(issue)
                issue_project[issue_id] = (
                    str(getattr(issue_obj, "project_id", "") or "") if found and issue_obj else ""
                )
        active = 0
        for run in runs:
            ctx = getattr(run, "execution_context", None)
            issue_id = str(getattr(ctx, "issue_id", "") or "")
            run_project = pa.run_project_id(run, issue_project.get(issue_id, ""))
            if run_project.strip() != project_id:
                continue
            if not terminal_run_status(str(getattr(run, "status", "") or "")):
                active += 1
        if active > 0:
            out.append(f"{active} 个未结束的运行")
        jobs: list[str] = []
        try:
            schedule_jobs = await _call(
                self, "catalog", ("schedule_jobs", "ScheduleJobs"), default=[]
            )
        except Exception:
            return out
        for job in list(schedule_jobs or []):
            if bool(getattr(job, "enabled", False)) and str(
                getattr(job, "project_id", "") or ""
            ) == project_id:
                jobs.append("「" + str(getattr(job, "name", "") or "") + "」")
        if jobs:
            out.append("启用中的定时任务" + "".join(jobs))
        return out

    async def businessDomainAssignment(self, request: Request) -> Response:
        uid, admin = await business_domain_identity(self, request)
        project_id = str(request.path_params.get("id", "") or "")
        project = await self._project(project_id)
        if project is None:
            return gh.json_response({"error": "项目不存在"}, 404)
        if request.method == "GET":
            if not admin and project.owner_id != uid:
                return gh.json_response(
                    {"error": "只有平台管理员和项目 Owner 可以查看归属历史"}, 403
                )
            try:
                rows = await _call(
                    self,
                    "business_domains",
                    ("project_business_domain_history", "ProjectBusinessDomainHistory"),
                    project.id,
                    default=[],
                )
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(rows, 200)
        if request.method != "PUT":
            return gh.not_found_text()
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        business_domain_id = str(body.get("businessDomainId") or "").strip()
        expected_domain_id = str(body.get("expectedDomainId") or "").strip()
        reason = str(body.get("reason") or "").strip()
        if not admin and (
            uid <= 0 or project.owner_id != uid or project.business_domain_id != ""
        ):
            return gh.json_response(
                {"error": "项目 Owner 只能设置首次归属；迁移或清除归属需要平台管理员"}, 403
            )
        if len(reason) > 500:
            return gh.json_response({"error": "归属调整原因不能超过 500 字"}, 400)
        try:
            await _call(
                self,
                "business_domains",
                ("set_project_business_domain", "SetProjectBusinessDomain"),
                project.id,
                expected_domain_id,
                business_domain_id,
                uid,
                reason,
                not admin,
            )
        except Exception as exc:
            name = type(exc).__name__
            if name == "BusinessAssignmentForbiddenError":
                return gh.json_response({"error": str(exc)}, 403)
            if name == "BusinessAssignmentConflictError":
                return gh.json_response({"error": str(exc)}, 409)
            if name in ("BusinessDomainNotFoundError", "LookupError", "NoResultFound"):
                return gh.json_response({"error": "项目或业务域不存在"}, 404)
            return gh.json_response({"error": str(exc)}, 400)
        fresh = await self._project(project.id)
        if fresh is None:
            return gh.json_response(
                {"error": "业务归属已更新，但读取项目失败，请刷新后重试"}, 500
            )
        from hhcortex.domain.project import public_project

        return gh.json_response(public_project(fresh), 200)


def projects_handlers(server: Any) -> ProjectsHandlers:
    handlers = getattr(server, "handlers", None)
    existing = None
    if isinstance(handlers, dict):
        existing = handlers.get("projects")
    if existing is None:
        existing = getattr(server, "projects", None)
    if not isinstance(existing, ProjectsHandlers):
        existing = ProjectsHandlers(server)
    if isinstance(handlers, dict):
        handlers["projects"] = existing
    try:
        server.projects = existing
    except Exception:
        pass
    return existing


def register_routes(server: Any) -> None:
    handler = projects_handlers(server)
    server.put("/api/projects/:id/business-domain", handler.businessDomainAssignment)
    server.get(
        "/api/projects/:id/business-domain/history", handler.businessDomainAssignment
    )
    server.get("/api/projects", handler.projects)
    server.put("/api/projects", handler.projects)
    server.post("/api/projects", handler.projects)
    server.get("/api/projects/:id", handler.project_detail)
    server.delete("/api/projects/:id", handler.deleteProject)
    server.post("/api/projects/:id/restore", handler.restoreProject)
    server.post("/api/projects/:id/join-requests", handler.createJoinRequest)
    server.get("/api/project-join-requests", handler.joinRequests)
    server.post("/api/project-join-requests/:id/approve", handler.approveJoinRequest)
    server.post("/api/project-join-requests/:id/reject", handler.rejectJoinRequest)
    server.post("/api/project-join-requests/:id/withdraw", handler.withdrawJoinRequest)


__all__ = [
    "ProjectsHandlers",
    "normalize_project_sop_bindings",
    "projects_handlers",
    "register_routes",
]