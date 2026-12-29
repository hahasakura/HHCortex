"""Project credential HTTP handlers."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .auth_tokens import random_id
from .business_permissions import repo_call, server_of
from .server import HandlerBase


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


class ProjectCredentialsHandlers(HandlerBase):
    """projectCredentialsHandlers: per-project encrypted credential CRUD."""

    async def _authorize(self, request: Request, manage: bool) -> tuple[str, bool, Response | None]:
        server = server_of(self)
        user = await ac.request_user(request, True, server)
        uid = int(getattr(user, "id", 0) or 0) if user is not None else 0
        if user is None or uid <= 0:
            return "", False, gh.json_response({"error": "请先登录后访问项目凭据"}, 401)
        project_id = str(request.path_params.get("id", "") or "").strip()
        project = await repo_call(
            self, "projects", ("project", "Project"), project_id, default=None
        )
        use = False
        can_manage = False
        if project is not None and str(getattr(project, "id", "") or "") == project_id:
            try:
                from hhcortex.domain.project import project_credential_access
            except Exception:
                project_credential_access = None  # type: ignore[assignment]
            admin = bool(await ac.is_platform_admin(request, server))
            if callable(project_credential_access):
                use, can_manage = project_credential_access(project, uid, admin)
            else:
                archived = getattr(project, "archived_at", None)
                if archived is None:
                    if admin or int(getattr(project, "owner_id", 0) or 0) == uid:
                        use, can_manage = True, True
                    else:
                        for member in getattr(project, "members", None) or []:
                            if int(getattr(member, "user_id", 0) or 0) == uid:
                                role = str(getattr(member, "role", "") or "").strip().lower()
                                use = role in ("member", "maintainer")
                                can_manage = role == "maintainer"
                                break
        if not use or (manage and not can_manage):
            return "", False, gh.json_response({"error": "无权访问或管理该项目的凭据"}, 403)
        return project_id, bool(can_manage), None

    async def list(self, request: Request) -> Response:
        project_id, can_manage, denied = await self._authorize(request, False)
        if denied is not None:
            return denied
        try:
            items = await repo_call(
                self,
                "project_credentials",
                ("project_credentials", "ProjectCredentials"),
                project_id,
                default=[],
            )
        except Exception:
            return gh.json_response({"error": "读取项目凭据失败"}, 500)
        payload: dict[str, Any] = {}
        payload["canManage"] = can_manage
        payload["credentials"] = list(items or [])
        return _no_store(gh.json_response(payload, 200))

    async def save(self, request: Request) -> Response:
        project_id, _, denied = await self._authorize(request, True)
        if denied is not None:
            return denied
        try:
            raw = await gh._read_body_limited(request, 512 * 1024)
            import json

            data = json.loads(bytes(raw or b"").decode("utf-8"))
            from hhcortex.domain.models import ProjectCredentialInput

            input_value = ProjectCredentialInput.from_wire(data)
        except Exception:
            return _no_store(
                gh.json_response({"error": "项目凭据格式无效或超过大小限制"}, 400)
            )
        create = request.method == "POST"
        if create:
            credential_id = random_id()
        else:
            credential_id = str(request.path_params.get("credentialId", "") or "")
        try:
            credential = await repo_call(
                self,
                "project_credentials",
                ("save_project_credential", "SaveProjectCredential"),
                project_id,
                credential_id,
                create,
                input_value,
                default=None,
            )
        except Exception as exc:
            name = type(exc).__name__
            status = 400
            if name == "ProjectCredentialKeyError":
                status = 503
            elif name == "ProjectCredentialUnavailableError":
                status = 404
            elif name == "ProjectCredentialNameError":
                status = 409
            return _no_store(gh.json_response({"error": str(exc)}, status))
        status = 201 if create else 200
        return _no_store(gh.json_response(credential, status))

    async def delete(self, request: Request) -> Response:
        project_id, _, denied = await self._authorize(request, True)
        if denied is not None:
            return denied
        credential_id = str(request.path_params.get("credentialId", "") or "")
        try:
            await repo_call(
                self,
                "project_credentials",
                ("delete_project_credential", "DeleteProjectCredential"),
                project_id,
                credential_id,
                default=None,
            )
        except Exception as exc:
            if type(exc).__name__ == "ProjectCredentialUnavailableError":
                return _no_store(gh.json_response({"error": str(exc)}, 404))
            return _no_store(gh.json_response({"error": "删除项目凭据失败"}, 500))
        response = gh.empty_response(204)
        return _no_store(response)


def project_credentials_handlers(server: Any) -> ProjectCredentialsHandlers:
    handlers = getattr(server, "handlers", None)
    existing = handlers.get("projectCredentials") if isinstance(handlers, dict) else None
    if existing is None and isinstance(handlers, dict):
        existing = handlers.get("project_credentials")
    if existing is None:
        existing = getattr(server, "projectCredentials", None)
    if existing is None:
        existing = getattr(server, "project_credentials", None)
    if not isinstance(existing, ProjectCredentialsHandlers):
        existing = ProjectCredentialsHandlers(server)
    if isinstance(handlers, dict):
        handlers["projectCredentials"] = existing
        handlers["project_credentials"] = existing
    try:
        server.projectCredentials = existing
        server.project_credentials = existing
    except Exception:
        pass
    return existing


def register_routes(server: Any) -> None:
    handler = project_credentials_handlers(server)
    server.get("/api/projects/:id/credentials", handler.list)
    server.post("/api/projects/:id/credentials", handler.save)
    server.put("/api/projects/:id/credentials/:credentialId", handler.save)
    server.delete("/api/projects/:id/credentials/:credentialId", handler.delete)


__all__ = [
    "ProjectCredentialsHandlers",
    "project_credentials_handlers",
    "register_routes",
]