"""Run project access helpers."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request

from . import auth_context as ac
from . import gin_helpers as gh


async def workbench_project_allowed(request: Request, server: Any, project_id: str, user_id: int) -> bool:
    if project_id == "":
        return True
    store = getattr(server, "store", None) or getattr(server, "repo", None)
    projects = getattr(store, "projects", None) if store is not None else None
    project = await gh.await_maybe(projects.project(project_id)) if projects is not None else None
    if project is None:
        return False
    if await ac.is_platform_admin(request, server):
        return True
    owner_id = int(getattr(project, "owner_id", 0) or 0)
    if owner_id == user_id or (owner_id == 0 and len(getattr(project, "members", None) or []) == 0):
        return True
    for member in getattr(project, "members", None) or []:
        if int(getattr(member, "user_id", 0) or 0) == user_id:
            return True
    return False


class RunAccessMixin:
    async def project_run_user(self, request: Request, project: str) -> tuple[int, Any]:
        """Return ``(user_id, None)`` or ``(0, Response)``."""
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return 0, gh.json_response({"error": "请先登录"}, 401)
        user_id = int(getattr(user, "id", 0) or 0)
        if project == "" or not await workbench_project_allowed(request, self.server, project, user_id):
            return 0, gh.json_response({"error": "无权访问任务项目"}, 403)
        return user_id, None


__all__ = ["RunAccessMixin", "workbench_project_allowed"]