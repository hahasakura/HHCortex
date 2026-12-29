"""Legacy platform-wide knowledge compatibility HTTP layer."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from hhcortex.httpapi import auth_context as ac
from hhcortex.httpapi import gin_helpers as gh


def _as_int(raw: Any, default: int = 0) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _random_id() -> str:
    import secrets

    return secrets.token_hex(8)


class KnowledgeLegacyMixin:
    def legacy_service(self) -> Any:
        if getattr(self, "legacy", None) is not None:
            return self.legacy
        repo = getattr(self, "repo", None)
        if repo is None:
            return None
        try:
            from hhcortex.knowledge.legacy_compat import LegacyService

            self.legacy = LegacyService(repo, _random_id)
        except Exception:
            self.legacy = None
        return self.legacy

    async def can_manage_legacy(self, request: Request) -> bool:
        if not ac.auth_required():
            return True
        return await ac.is_platform_admin(request, getattr(self, "server", None))

    async def legacy_actor(self, request: Request) -> str:
        user = await ac.request_user(request, True, getattr(self, "server", None))
        if user is not None and (getattr(user, "login_name", "") or "").strip():
            return user.login_name
        return "local"

    async def legacy_settings(self, request: Request) -> Response:
        svc = self.legacy_service()
        current = await svc.settings()
        can_manage = await self.can_manage_legacy(request)
        if request.method.upper() == "PUT":
            if not can_manage:
                return gh.json_response({"error": "只有平台管理员可以修改知识库接入配置"}, 403)
            try:
                payload = await gh.decode(request)
            except Exception as exc:
                return gh.respond(exc)
            from hhcortex.knowledge.legacy_compat import LegacySettingsInput

            input_ = LegacySettingsInput.from_wire(payload if isinstance(payload, dict) else {})
            try:
                current = await svc.update_settings(input_, await self.legacy_actor(request))
            except Exception as exc:
                return gh.respond(exc)
        from hhcortex.domain.knowledge_legacy import knowledge_settings_public, knowledge_settings_ready
        from hhcortex.knowledge.rules import PROXY_PATH, USAGE_RULE_CONTENT

        public = knowledge_settings_public(current)
        view = public.to_wire() if hasattr(public, "to_wire") else {}
        view["ready"] = knowledge_settings_ready(current)
        view["canManage"] = can_manage
        view["proxyPath"] = PROXY_PATH
        view["usageRule"] = USAGE_RULE_CONTENT
        return gh.json_response(view)

    async def legacy_check(self, request: Request) -> Response:
        if not await self.can_manage_legacy(request):
            return gh.json_response({"error": "只有平台管理员可以检查知识库连接"}, 403)
        try:
            payload = await gh.decode_optional(request)
        except Exception as exc:
            return gh.respond(exc)
        if not isinstance(payload, dict):
            payload = {}
        url = str(payload.get("url") or "")
        token = str(payload.get("token") or "")
        result = await self.legacy_service().check(request, url, token)
        return gh.json_response(result)

    async def legacy_sources(self, request: Request) -> Response:
        try:
            result = await self.legacy_service().sources(request, gh.query(request, "projectId"))
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(result or [])

    async def legacy_search(self, request: Request) -> Response:
        try:
            payload = await gh.decode(request)
        except Exception as exc:
            return gh.respond(exc)
        if not isinstance(payload, dict):
            payload = {}
        query = str(payload.get("query") or "")
        project_id = str(payload.get("projectId") or "")
        raw_sources = payload.get("sources")
        sources = [str(s) for s in raw_sources] if isinstance(raw_sources, list) else []
        try:
            result = await self.legacy_service().search(request, project_id, query, sources)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(result)

    async def legacy_document(self, request: Request) -> Response:
        start = _as_int(gh.query(request, "start"))
        end = _as_int(gh.query(request, "end"))
        try:
            doc = await self.legacy_service().document(
                request,
                gh.query(request, "projectId"),
                gh.query(request, "source"),
                gh.query(request, "path"),
                start,
                end,
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(doc)

    async def legacy_candidates(self, request: Request) -> Response:
        items = await self.legacy_service().candidates(gh.query(request, "projectId"))
        return gh.json_response(items or [])

    async def legacy_submissions(self, request: Request) -> Response:
        svc = self.legacy_service()
        if request.method.upper() == "GET":
            items = await svc.submissions(gh.query(request, "projectId"), gh.query(request, "status"))
            return gh.json_response(items or [])
        try:
            payload = await gh.decode(request)
        except Exception as exc:
            return gh.respond(exc)
        from hhcortex.knowledge.legacy_compat import LegacySubmissionInput

        input_ = LegacySubmissionInput.from_wire(payload if isinstance(payload, dict) else {})
        try:
            item = await svc.submit(input_, await self.legacy_actor(request))
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(item)

    async def legacy_submission(self, request: Request) -> Response:
        svc = self.legacy_service()
        submission_id = str((request.path_params or {}).get("id") or "")
        method = request.method.upper()
        if method == "GET":
            try:
                item = await svc.submission(submission_id)
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(item)
        if method == "DELETE":
            try:
                await svc.delete(submission_id)
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if method == "PUT":
            try:
                await svc.submission(submission_id)
            except Exception as exc:
                return gh.respond(exc)
            try:
                payload = await gh.decode(request)
            except Exception as exc:
                return gh.respond(exc)
            from hhcortex.knowledge.legacy_compat import LegacySubmissionEdit

            input_ = LegacySubmissionEdit.from_wire(payload if isinstance(payload, dict) else {})
            try:
                item = await svc.edit(submission_id, input_)
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(item)
        return gh.json_response({"error": "method not allowed"}, 405)

    async def legacy_publish(self, request: Request) -> Response:
        submission_id = str((request.path_params or {}).get("id") or "")
        try:
            item = await self.legacy_service().publish(
                request, submission_id, await self.legacy_actor(request)
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(item)

    async def legacy_reject(self, request: Request) -> Response:
        svc = self.legacy_service()
        submission_id = str((request.path_params or {}).get("id") or "")
        try:
            await svc.submission(submission_id)
        except Exception as exc:
            return gh.respond(exc)
        try:
            payload = await gh.decode_optional(request)
        except Exception as exc:
            return gh.respond(exc)
        note = str(payload.get("reviewNote") or "") if isinstance(payload, dict) else ""
        try:
            item = await svc.reject(submission_id, note, await self.legacy_actor(request))
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(item)


def legacy_handler(server: Any) -> Any:
    from .knowledge import knowledge_handler

    return knowledge_handler(server)


def register_routes(server: Any) -> None:
    handler = legacy_handler(server)
    server.get("/api/knowledge/settings", handler.legacy_settings)
    server.put("/api/knowledge/settings", handler.legacy_settings)
    server.post("/api/knowledge/check", handler.legacy_check)
    server.get("/api/knowledge/sources", handler.legacy_sources)
    server.post("/api/knowledge/search", handler.legacy_search)
    server.get("/api/knowledge/document", handler.legacy_document)
    server.get("/api/knowledge/candidates", handler.legacy_candidates)
    server.get("/api/knowledge/submissions", handler.legacy_submissions)
    server.post("/api/knowledge/submissions", handler.legacy_submissions)
    server.get("/api/knowledge/submissions/:id", handler.legacy_submission)
    server.put("/api/knowledge/submissions/:id", handler.legacy_submission)
    server.delete("/api/knowledge/submissions/:id", handler.legacy_submission)
    server.post("/api/knowledge/submissions/:id/publish", handler.legacy_publish)
    server.post("/api/knowledge/submissions/:id/reject", handler.legacy_reject)


__all__ = ["KnowledgeLegacyMixin", "register_routes"]