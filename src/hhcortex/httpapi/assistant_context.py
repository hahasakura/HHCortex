"""Session issue context helpers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from . import gin_helpers as gh
from .assistant_preferences import current_user, handler_repo, repo_call


async def _call_repo(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    repo = handler_repo(handler)
    if repo is None:
        return default
    for target in (repo, getattr(repo, "assistant", None), getattr(repo, "issues", None)):
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                value = await gh.await_maybe(fn(*args))
                if value is not None:
                    return value
    return default


async def _project_allowed(handler: Any, request: Any, project_id: str, user_id: int) -> bool:
    check = getattr(handler, "workbench_project_allowed", None)
    if callable(check):
        try:
            return bool(await gh.await_maybe(check(request, project_id, user_id)))
        except TypeError:
            try:
                return bool(await gh.await_maybe(check(project_id, user_id)))
            except Exception:
                pass
        except Exception:
            pass
    if project_id == "":
        return False
    try:
        from . import project_access as pa

        return await pa.project_writer_allowed(request, getattr(handler, "server", None), project_id, user_id)
    except Exception:
        return False


def _wire_set(value: Any) -> Any:
    if hasattr(value, "to_wire"):
        return value.to_wire()
    return value


class AssistantContextMixin:
    async def workbench_issue(self, project_id: str, issue_id: str) -> Any:
        if project_id == "":
            return None
        issue = await _call_repo(self, ("issue", "Issue"), issue_id, default=None)
        if issue is None:
            return None
        if getattr(issue, "project_id", "") != project_id:
            return None
        return issue

    async def validate_session_issue(self, request: Any, project_id: str, issue_id: str, user_id: int) -> str:
        if issue_id == "":
            return ""
        if project_id == "" or not await _project_allowed(self, request, project_id, user_id):
            return "请先选择有权限的项目，再关联需求"
        if await self.workbench_issue(project_id, issue_id) is None:
            return "需求不存在或不属于当前项目"
        return ""

    async def session_issue(self, request: Any) -> Any:
        user = await current_user(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        params = getattr(getattr(request, "state", None), "path_params", {}) or {}
        session_id = params.get("id", "")
        scope = await self.conversation_scope(request, session_id, "", "", user.id)
        if isinstance(scope, tuple):
            owner = scope[0]
            err = scope[2] if len(scope) > 2 else None
        else:
            owner, err = user.id, None
        if err is not None:
            message = str(err)
            return gh.json_response({"error": message}, 403)
        session = await repo_call(self, ("assistant_session", "AssistantSession"), owner, session_id, default=None)
        if session is None:
            return gh.json_response({"error": "会话不存在"}, 404)
        body = await gh.decode(request) or {}
        if not isinstance(body, dict):
            body = {}
        issue_id = str(body.get("issueId") or "").strip()
        updated_raw = body.get("updatedAt")
        updated_at = updated_raw
        if isinstance(updated_raw, str) and updated_raw:
            try:
                updated_at = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
            except ValueError:
                updated_at = None
        error = await self.validate_session_issue(request, getattr(session, "project_id", ""), issue_id, user.id)
        if error:
            return gh.json_response({"error": error}, 403)
        try:
            saved = await repo_call(
                self, ("set_assistant_session_issue", "SetAssistantSessionIssue"), owner, session.id, issue_id, updated_at
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        if saved is None:
            saved = session
        return gh.json_response(self.sanitize_assistant_session_for_viewer(saved, user.id))

    async def issue_conversations(self, request: Any) -> Any:
        user = await current_user(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        params = getattr(getattr(request, "state", None), "path_params", {}) or {}
        issue_id = params.get("id", "")
        issue = await _call_repo(self, ("issue", "Issue"), issue_id, default=None)
        if issue is None:
            return gh.json_response({"error": "需求不存在"}, 404)
        if not await _project_allowed(self, request, getattr(issue, "project_id", ""), user.id):
            return gh.json_response({"error": "无权访问项目"}, 403)
        request.state.assistant_issue_id = getattr(issue, "id", issue_id)
        return await self.list_sessions(request)

    def workbench_issue_sync(self, project_id: str, issue_id: str) -> Any:
        return None


def _route_proxy(server: Any, method: str) -> Any:
    async def endpoint(request: Any) -> Any:
        handler = server.handlers.get("assistant")
        if handler is None:
            from .assistant import AssistantHandlers

            handler = AssistantHandlers(server)
            server.handlers["assistant"] = handler
            server.assistant = handler
        return await getattr(handler, method)(request)

    return endpoint


def register_routes(server: Any) -> None:
    server.add_route("PUT", "/api/assistant/sessions/:id/issue", _route_proxy(server, "session_issue"))
    server.add_route("GET", "/api/issues/:id/conversations", _route_proxy(server, "issue_conversations"))


class _Placeholder:
    pass


__all__ = [
    "AssistantContextMixin",
    "register_routes",
]