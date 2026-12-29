"""Project visibility, write access and the run/asset write guards."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh

DEFAULT_SANDBOX_PROFILE_ID = "generic-docker"

PROJECT_WRITE_DENIED = "只有项目成员、项目 Owner 或平台管理员可以修改该项目的内容"
PROJECT_READ_DENIED = "只有项目成员、项目 Owner 或平台管理员可以查看该项目的内容"
PERSONAL_WORKSPACE_DENIED = "无权访问个人工作区"
PLATFORM_ADMIN_REQUIRED = "只有平台管理员可以修改平台级配置"
READ_RUN_DENIED = "只有项目成员、项目 Owner 或平台管理员可以查看该项目的内容"

GUARDED_RUN_WRITES = frozenset(
    {
        "/api/runs/:id",
        "/api/runs/:id/approve",
        "/api/runs/:id/reject",
        "/api/runs/:id/retry",
        "/api/runs/:id/decline-retry",
        "/api/runs/:id/cancel",
        "/api/runs/:id/pause",
        "/api/runs/:id/resume",
        "/api/runs/:id/refresh-sop",
        "/api/runs/:id/pass",
        "/api/runs/:id/eval",
        "/api/runs/:id/eval/apply",
        "/api/runs/:id/workspace/takeover",
        "/api/runs/:id/workspace/release",
        "/api/runs/:id/workspace/restore",
        "/api/runs/:id/workspace/file",
        "/api/runs/:id/workspace/terminal",
        "/api/runs/:id/preview/backend",
        "/api/runs/:id/preview",
        "/api/runs/:id/preview/sites/:site/backend",
    }
)


async def _call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            result = method(*args)
            if hasattr(result, "__await__"):
                result = await result
            return result
    return default


def _store_of(server: Any) -> Any:
    return ac._repo_of(server)


async def _project(store: Any, project_id: str) -> Any:
    projects = getattr(store, "projects", None) if store is not None else None
    return await _call(projects, ("project", "Project"), project_id, default=None)


async def _project_projects(store: Any) -> list[Any]:
    projects = getattr(store, "projects", None) if store is not None else None
    result = await _call(projects, ("projects", "Projects"), default=None)
    return list(result or [])


async def _issue(store: Any, issue_id: str) -> Any:
    issues = getattr(store, "issues", None) if store is not None else None
    return await _call(issues, ("issue", "Issue"), issue_id, default=None)


async def _run_header(store: Any, run_id: str) -> Any:
    runs = getattr(store, "runs", None) if store is not None else None
    result = await _call(runs, ("run_header", "RunHeader"), run_id, default=None)
    if result is None:
        from hhcortex.domain.models import Run

        return Run()
    return result


async def _run_with_nodes(store: Any, run_id: str) -> Any:
    runs = getattr(store, "runs", None) if store is not None else None
    return await _call(runs, ("run_with_nodes", "RunWithNodes"), run_id, default=None)


def _has_member(project: Any, user_id: int) -> bool:
    try:
        from hhcortex.domain.project import project_has_member

        return bool(project_has_member(project, user_id))
    except Exception:
        if user_id <= 0:
            return False
        if getattr(project, "owner_id", 0) == user_id:
            return True
        return any(
            getattr(member, "user_id", 0) == user_id
            for member in (getattr(project, "members", None) or [])
        )


def _has_writable_member(project: Any, user_id: int) -> bool:
    try:
        from hhcortex.domain.project import project_has_writable_member

        return bool(project_has_writable_member(project, user_id))
    except Exception:
        if user_id <= 0:
            return False
        if getattr(project, "owner_id", 0) == user_id:
            return True
        for member in getattr(project, "members", None) or []:
            role = (getattr(member, "role", "") or "").strip().lower()
            if getattr(member, "user_id", 0) == user_id and role != "viewer":
                return True
        return False


def _project_is_open(project: Any) -> bool:
    return getattr(project, "owner_id", 0) == 0 and len(getattr(project, "members", None) or []) == 0


def run_project_id(run: Any, issue_project: str) -> str:
    ctx = getattr(run, "execution_context", None)
    from_run = (getattr(ctx, "project_id", "") or "").strip()
    if from_run:
        return from_run
    return (issue_project or "").strip()


async def _run_is_personal_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_personal_workspace

        return bool(run_is_personal_workspace(run))
    except Exception:
        return False


async def project_member_writes(store: Any, project_id: str, user_id: int) -> bool:
    project = await _project(store, project_id)
    if project is None:
        return True
    if _project_is_open(project):
        return True
    return _has_writable_member(project, user_id)


async def project_writer_allowed(request: Request, server: Any, project_id: str, user_id: int) -> bool:
    if not ac.auth_required() or project_id == "" or await ac.is_platform_admin(request, server):
        return True
    return await project_member_writes(_store_of(server), project_id, user_id)


async def require_project_writer(request: Request, server: Any, *project_ids: str) -> Response | None:
    if not ac.auth_required():
        return None
    user = await ac.request_user(request, True, server)
    if user is None or await ac.is_platform_admin(request, server):
        return None
    for project_id in project_ids:
        if not await project_writer_allowed(request, server, project_id, getattr(user, "id", 0)):
            return gh.json_response({"error": PROJECT_WRITE_DENIED}, 403)
    return None


async def speaker_project_writer(store: Any, project_id: str, user: Any, user_id: int) -> bool:
    """Speaker project-writer check for agent tool sessions carrying a user."""
    if not ac.auth_required() or (project_id or "").strip() == "":
        return True
    login = str(getattr(user, "login_name", "") or "").strip()
    if login:
        users = getattr(store, "users", None)
        if await _call(users, ("is_platform_admin", "IsPlatformAdmin"), login, default=False):
            return True
    return await project_member_writes(store, project_id, int(user_id or 0))


async def project_read_allowed(request: Request, server: Any, project: Any) -> bool:
    if not ac.auth_required() or await ac.is_platform_admin(request, server):
        return True
    user = await ac.request_user(request, True, server)
    if user is None:
        return True
    return _project_is_open(project) or _has_member(project, getattr(user, "id", 0))


async def visible_project_id_set(request: Request, server: Any) -> tuple[set[str] | None, bool]:
    if not ac.auth_required() or await ac.is_platform_admin(request, server):
        return None, False
    user = await ac.request_user(request, True, server)
    if user is None:
        return None, False
    allowed: set[str] = set()
    for project in await _project_projects(_store_of(server)):
        if _project_is_open(project) or _has_member(project, getattr(user, "id", 0)):
            allowed.add(getattr(project, "id", ""))
    return allowed, True


async def filter_visible_projects(request: Request, server: Any, projects: list[Any]) -> list[Any]:
    if not ac.auth_required() or await ac.is_platform_admin(request, server):
        return list(projects)
    user = await ac.request_user(request, True, server)
    if user is None:
        return list(projects)
    out: list[Any] = []
    user_id = getattr(user, "id", 0)
    for project in projects:
        if _project_is_open(project) or _has_member(project, user_id):
            out.append(project)
    return out


async def require_project_reader(request: Request, server: Any, *project_ids: str) -> Response | None:
    if not ac.auth_required() or await ac.is_platform_admin(request, server):
        return None
    user = await ac.request_user(request, True, server)
    if user is None:
        return None
    store = _store_of(server)
    user_id = getattr(user, "id", 0)
    for raw in project_ids:
        project_id = (raw or "").strip()
        if not project_id:
            continue
        project = await _project(store, project_id)
        if project is None or _project_is_open(project) or _has_member(project, user_id):
            continue
        return gh.json_response({"error": PROJECT_READ_DENIED}, 403)
    return None


def workflow_visible(workflow: Any, allowed_projects: dict[str, bool] | None, restricted: bool) -> bool:
    if not restricted or getattr(workflow, "generic", False) or getattr(workflow, "shared", False):
        return True
    project_id = (getattr(workflow, "project_id", "") or "").strip()
    if project_id == "":
        return True
    return bool(allowed_projects and allowed_projects.get(project_id))


async def require_platform_admin(request: Request, server: Any) -> Response | None:
    if not ac.auth_required() or await ac.is_platform_admin(request, server):
        return None
    user = await ac.request_user(request, True, server)
    if user is None:
        return None
    return gh.json_response({"error": PLATFORM_ADMIN_REQUIRED}, 403)


async def asset_owner(store: Any, kind: str, asset_id: str) -> tuple[str, bool, bool]:
    if asset_id == "":
        return "", False, False
    if kind == "rules":
        repo = getattr(store, "catalog", None)
        value = await _call(repo, ("rule", "Rule"), asset_id, default=None)
        if value is None:
            return "", False, False
        project = getattr(value, "project_id", "") or ""
        return project, project == "", True
    if kind == "skills":
        repo = getattr(store, "catalog", None)
        value = await _call(repo, ("skill", "Skill"), asset_id, default=None)
        if value is None:
            return "", False, False
        project = getattr(value, "project_id", "") or ""
        return project, project == "", True
    if kind == "sandboxes":
        if asset_id.casefold() == DEFAULT_SANDBOX_PROFILE_ID:
            return "", True, True
        repo = getattr(store, "catalog", None)
        value = await _call(repo, ("sandbox", "Sandbox"), asset_id, default=None)
        if value is None:
            return "", False, False
        project = getattr(value, "project_id", "") or ""
        is_default = getattr(value, "id", "") == DEFAULT_SANDBOX_PROFILE_ID
        return project, project == "" or is_default, True
    if kind == "schedule-jobs":
        repo = getattr(store, "catalog", None)
        value = await _call(repo, ("schedule_job", "ScheduleJob"), asset_id, default=None)
        if value is None:
            return "", False, False
        return getattr(value, "project_id", "") or "", False, True
    if kind == "knowledge":
        repo = getattr(store, "knowledge", None)
        value = await _call(
            repo,
            ("knowledge_submission", "KnowledgeSubmission", "legacy_submission"),
            asset_id,
            default=None,
        )
        if value is None:
            return "", False, False
        return getattr(value, "project_id", "") or "", False, True
    return "", False, False


async def require_asset_writer(request: Request, server: Any, project: str, global_asset: bool) -> Response | None:
    if global_asset:
        return await require_platform_admin(request, server)
    return await require_project_writer(request, server, project)


async def allow_stored_asset(request: Request, server: Any, kind: str, asset_id: str) -> Response | None:
    project, global_asset, found = await asset_owner(_store_of(server), kind, asset_id)
    if not found:
        return None
    return await require_asset_writer(request, server, project, global_asset)


# ---------------------------------------------------------------------------
# Body peeking with replay


async def _buffer_body(scope: dict[str, Any], receive: Any, limit: int) -> tuple[bytes, Any]:
    existing = scope.get("hhcortex_body")
    if existing is not None:
        if len(existing) > limit:
            raise gh.HTTPError(413, gh.BODY_TOO_LARGE_MESSAGE)
        return existing, receive
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        msg_type = message.get("type")
        if msg_type == "http.disconnect":
            break
        body = message.get("body", b"") or b""
        if body:
            total += len(body)
            if total > limit:
                raise gh.HTTPError(413, gh.BODY_TOO_LARGE_MESSAGE)
            chunks.append(body)
        if not message.get("more_body", False):
            break
    raw = b"".join(chunks)
    scope["hhcortex_body"] = raw
    sent = False

    async def replay() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return await receive()

    return raw, replay


async def _peek_object(scope: dict[str, Any], receive: Any, limit: int = gh.DEFAULT_JSON_BODY_LIMIT) -> tuple[dict[str, Any], Any, Response | None]:
    try:
        raw, replay = await _buffer_body(scope, receive, limit)
    except gh.HTTPError as exc:
        status = exc.status if exc.status in (413, 400) else 413
        return {}, receive, gh.json_response({"error": exc.message}, status)
    try:
        data = gh.parse_json(raw)
    except gh.HTTPError as exc:
        return {}, replay, gh.json_response({"error": exc.message}, 400)
    if data is None:
        return {}, replay, gh.json_response({"error": "EOF"}, 400)
    if not isinstance(data, dict):
        return {}, replay, gh.json_response({"error": "invalid request body"}, 400)
    return data, replay, None


# ---------------------------------------------------------------------------
# Route template matching


def _match_template(server: Any, method: str, path: str) -> tuple[str, dict[str, str]] | None:
    matcher = getattr(server, "match_route_path", None)
    if not callable(matcher):
        return None
    matched = matcher(method, path)
    if not matched:
        return None
    if isinstance(matched, dict):
        return matched.get("template", ""), dict(matched.get("params") or {})
    if isinstance(matched, tuple) and len(matched) == 2:
        return str(matched[0]), dict(matched[1] or {})
    return None


# ---------------------------------------------------------------------------
# Guards


class RunWriteGuardMiddleware:
    def __init__(self, app: Any, server: Any = None) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        matched = _match_template(self.server, method, path)
        if matched is None:
            await self.app(scope, receive, send)
            return
        template, params = matched
        run_id = params.get("id", "") or ""
        if run_id == "" or not (template == "/api/runs/:id" or template.startswith("/api/runs/:id/")):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        store = _store_of(self.server)
        try:
            run = await _run_header(store, run_id)
        except BaseException as exc:
            await gh.respond(exc)(scope, receive, send)
            return
        ctx = getattr(run, "execution_context", None)
        personal = await _run_is_personal_workspace(run)
        if personal:
            user = await ac.request_user(request, True, self.server)
            responsible = getattr(ctx, "responsible_user_id", 0) or 0
            if (
                user is None
                or getattr(user, "id", 0) <= 0
                or getattr(user, "id", 0) != responsible
            ):
                await gh.json_response({"error": PERSONAL_WORKSPACE_DENIED}, 403)(scope, receive, send)
                return
        if getattr(run, "id", "") == "":
            await self.app(scope, receive, send)
            return
        issue_project = ""
        issue_id = getattr(ctx, "issue_id", "") or ""
        if issue_id:
            issue = await _issue(store, issue_id)
            if issue is not None:
                issue_project = getattr(issue, "project_id", "") or ""
        project_id = run_project_id(run, issue_project)
        if (
            project_id == ""
            and ac.auth_required()
            and (template == "/api/runs/:id/preview" or template.startswith("/api/runs/:id/preview/"))
        ):
            previews = getattr(store, "previews", None)
            stored = await _call(previews, ("preview_by_run", "PreviewByRun"), run_id, default=None)
            if stored is not None:
                project_id = (getattr(stored, "project_id", "") or "").strip()
            if project_id == "":
                runs = getattr(store, "runs", None)
                try:
                    project_id = await _call(
                        runs,
                        ("run_workflow_project_id", "RunWorkflowProjectID"),
                        run_id,
                        default="",
                    )
                except BaseException as exc:
                    await gh.respond(exc)(scope, receive, send)
                    return

        if method == "GET" or template not in GUARDED_RUN_WRITES:
            if not personal:
                if project_id != "":
                    denied = await require_project_reader(request, self.server, project_id)
                    if denied is not None:
                        await denied(scope, receive, send)
                        return
                elif (
                    template not in ("/api/runs/:id/preview", "/api/runs/:id/preview/download")
                    and ac.auth_required()
                    and not await ac.is_platform_admin(request, self.server)
                ):
                    user = await ac.request_user(request, True, self.server)
                    responsible = getattr(ctx, "responsible_user_id", 0) or 0
                    if user is not None and responsible != getattr(user, "id", 0):
                        await gh.json_response({"error": READ_RUN_DENIED}, 403)(scope, receive, send)
                        return
            await self.app(scope, receive, send)
            return

        denied = await require_project_writer(request, self.server, project_id)
        if denied is not None:
            await denied(scope, receive, send)
            return
        await self.app(scope, receive, send)


class AssetWriteGuardMiddleware:
    def __init__(self, app: Any, server: Any = None) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET").upper()
        if method == "GET" or not ac.auth_required():
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        matched = _match_template(self.server, method, path)
        if matched is None:
            await self.app(scope, receive, send)
            return
        template, params = matched
        request = Request(scope)
        deny, receive = await self._allow_asset_write(request, scope, receive, template, params)
        if deny is not None:
            await deny(scope, receive, send)
            return
        await self.app(scope, receive, send)

    async def _allow_asset_write(
        self,
        request: Request,
        scope: dict[str, Any],
        receive: Any,
        template: str,
        params: dict[str, str],
    ) -> tuple[Response | None, Any]:
        store = _store_of(self.server)
        if template in ("/api/sync/config", "/api/sync/now"):
            return await require_platform_admin(request, self.server), receive
        if template == "/api/sync/create":
            body, receive, err = await _peek_object(scope, receive)
            if err is not None:
                return err, receive
            issue = await _issue(store, str(body.get("issueId") or "").strip())
            project = getattr(issue, "project_id", "") if issue is not None else ""
            return await require_project_writer(request, self.server, project), receive
        if template in ("/api/mcp-market/install", "/api/mcp-servers/custom"):
            body, receive, err = await _peek_object(scope, receive)
            if err is not None:
                return err, receive
            asset_scope = str(body.get("scope") or "").strip()
            if asset_scope == "personal":
                return None, receive
            if asset_scope != "project":
                return await require_platform_admin(request, self.server), receive
            return (
                await require_project_writer(
                    request, self.server, str(body.get("projectId") or "").strip()
                ),
                receive,
            )
        if template in ("/api/schedule-jobs/:id", "/api/schedule-jobs/:id/run"):
            project, _global_asset, _found = await asset_owner(store, "schedule-jobs", params.get("id", ""))
            return await require_project_writer(request, self.server, project), receive
        if template == "/api/knowledge/submissions":
            body, receive, err = await _peek_object(scope, receive)
            if err is not None:
                return err, receive
            project = str(body.get("projectId") or "").strip()
            return await require_project_writer(request, self.server, project), receive
        if template in (
            "/api/knowledge/submissions/:id",
            "/api/knowledge/submissions/:id/publish",
            "/api/knowledge/submissions/:id/reject",
        ):
            project, _global_asset, _found = await asset_owner(store, "knowledge", params.get("id", ""))
            return await require_project_writer(request, self.server, project), receive
        if template in ("/api/skills/:id/files", "/api/skills/:id/files/*path"):
            return await allow_stored_asset(request, self.server, "skills", params.get("id", "")), receive
        if template.startswith("/api/"):
            kind = template[len("/api/"):]
            if kind in ("rules", "skills", "sandboxes", "schedule-jobs"):
                if request.method.upper() == "DELETE":
                    return await allow_stored_asset(
                        request, self.server, kind, (request.query_params.get("id", "") or "").strip()
                    ), receive
                body, receive, err = await _peek_object(scope, receive)
                if err is not None:
                    return err, receive
                asset_id = str(body.get("id") or "").strip()
                project = str(body.get("projectId") or "").strip()
                if kind == "sandboxes":
                    catalog = getattr(store, "catalog", None)
                    try:
                        reserved = await _call(
                            catalog, ("is_reserved_sandbox_id", "IsReservedSandboxID"), asset_id, default=False
                        )
                    except BaseException as exc:
                        return gh.json_response({"error": str(exc)}, 500), receive
                    if reserved:
                        return await require_platform_admin(request, self.server), receive
                denied = await allow_stored_asset(request, self.server, kind, asset_id)
                if denied is not None:
                    return denied, receive
                if project == "" and kind != "schedule-jobs":
                    stored_project, _global_asset, found = await asset_owner(store, kind, asset_id)
                    if found and stored_project != "":
                        return None, receive
                    return await require_platform_admin(request, self.server), receive
                return await require_project_writer(request, self.server, project), receive
        return None, receive


__all__ = [
    "GUARDED_RUN_WRITES",
    "PROJECT_READ_DENIED",
    "PROJECT_WRITE_DENIED",
    "AssetWriteGuardMiddleware",
    "RunWriteGuardMiddleware",
    "allow_stored_asset",
    "asset_owner",
    "filter_visible_projects",
    "project_member_writes",
    "project_read_allowed",
    "project_writer_allowed",
    "require_asset_writer",
    "require_platform_admin",
    "require_project_reader",
    "require_project_writer",
    "run_project_id",
    "speaker_project_writer",
    "visible_project_id_set",
    "workflow_visible",
]
