"""Assistant session sandbox preference."""

from __future__ import annotations

from typing import Any

from . import gin_helpers as gh
from .assistant_preferences import current_user, handler_repo, repo_call


class AssistantSandboxMixin:
    async def session_sandbox(self, request: Any) -> Any:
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
            return gh.json_response({"error": str(err)}, 403)
        session = await repo_call(self, ("assistant_session", "AssistantSession"), owner, session_id, default=None)
        if session is None or getattr(session, "project_id", "") == "" or getattr(session, "shared", False) or getattr(session, "run_id", "") != "":
            return gh.json_response({"error": "仅普通项目会话可以选择运行环境"}, 403)
        body = await gh.decode(request)
        if not isinstance(body, dict):
            body = {}
        if "sandboxProfileId" not in body or body.get("sandboxProfileId") is None:
            return gh.json_response({"error": "请提供 sandboxProfileId，空字符串表示跟随项目默认"}, 400)
        value = str(body.get("sandboxProfileId") or "").strip()
        if value != "":
            repo = handler_repo(self)
            conv = getattr(repo, "conversation_sandbox", None) if repo is not None else None
            profile = None
            if conv is not None:
                profile = await gh.await_maybe(conv(session.project_id, value))
            if profile is None:
                try:
                    from . import project_access as pa

                    profile = pa.sandbox_profile(session.project_id, value)
                except Exception:
                    profile = None
            if profile is None:
                return gh.json_response({"error": "运行环境不存在"}, 400)
            value = getattr(profile, "id", value)
        try:
            await repo_call(self, ("set_assistant_session_sandbox", "SetAssistantSessionSandbox"), owner, session.id, value)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        stored = await repo_call(self, ("assistant_session", "AssistantSession"), owner, session.id, default=session)
        return gh.json_response(self.sanitize_assistant_session_for_viewer(stored, user.id))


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
    server.add_route("PUT", "/api/assistant/sessions/:id/sandbox", _route_proxy(server, "session_sandbox"))


__all__ = ["AssistantSandboxMixin", "register_routes"]