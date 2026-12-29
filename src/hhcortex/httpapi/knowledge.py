"""User-owned personal knowledge connectors HTTP API.

The handler instance is shared by the
sibling knowledge_* modules through ``server.handlers["knowledge"]``.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from hhcortex.httpapi import auth_context as ac
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi.server import HandlerBase

from .knowledge_legacy import KnowledgeLegacyMixin
from .knowledge_oauth import KnowledgeOAuthMixin
from .knowledge_proxy import KnowledgeProxyMixin
from .knowledge_reference import (
    is_knowledge_search_or_read_tool,
    knowledge_reference_prompt_context,
    knowledge_server_meta,
    knowledge_tool_description,
    knowledge_tool_namespace,
)

logger = logging.getLogger(__name__)


def _first_non_empty(*values: str) -> str:
    for value in values:
        if value and value.strip():
            return value
    return ""


def _as_int(raw: Any, default: int = 0) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _record_to_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
    return {}


def _connector_input(payload: dict[str, Any]) -> Any:
    from hhcortex.domain import models as domain_models
    from hhcortex.knowledge.service import ConnectorInput

    raw_secret = payload.get("secret")
    if isinstance(raw_secret, domain_models.KnowledgeConnectorSecret):
        secret = raw_secret
    elif isinstance(raw_secret, dict):
        secret = domain_models.KnowledgeConnectorSecret.from_wire(raw_secret)
    else:
        secret = domain_models.KnowledgeConnectorSecret()
    auth_type = str(payload.get("authType") or "").strip()
    if not (secret.auth_type or "").strip() and auth_type:
        secret.auth_type = auth_type
    token = str(payload.get("token") or "").strip()
    if not (secret.token or "").strip() and token:
        secret.token = token
    headers = payload.get("headers")
    if not secret.headers and isinstance(headers, dict) and headers:
        secret.headers = {str(k): str(v) for k, v in headers.items()}
    raw_config = payload.get("config")
    config = None
    if isinstance(raw_config, domain_models.KnowledgeConnectorConfig):
        config = raw_config
    elif isinstance(raw_config, dict):
        config = domain_models.KnowledgeConnectorConfig.from_wire(raw_config)
    enabled = payload.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        enabled = bool(enabled)
    return ConnectorInput(
        id=str(payload.get("id") or "").strip(),
        name=str(payload.get("name") or ""),
        type=str(payload.get("type") or ""),
        endpoint=str(payload.get("endpoint") or ""),
        config=config,
        secret=secret,
        clear_secret=bool(payload.get("clearSecret")),
        enabled=enabled,
    )


def _random_id() -> str:
    import secrets

    return secrets.token_hex(8)


def knowledge_handler(server: Any) -> KnowledgeHandlers:
    handler = server.handlers.get("knowledge")
    if handler is None:
        handler = getattr(server, "knowledge", None)
    if handler is None:
        handler = KnowledgeHandlers(server)
    server.handlers["knowledge"] = handler
    try:
        server.knowledge = handler
    except Exception:
        pass
    return handler


class KnowledgeHandlers(KnowledgeLegacyMixin, KnowledgeOAuthMixin, KnowledgeProxyMixin, HandlerBase):
    """knowledgeHandlers: personal connectors plus the knowledge proxy."""

    def __init__(self, server: Any, **deps: Any) -> None:
        super().__init__(server, **deps)
        self.svc = deps.get("svc")
        self.exec = deps.get("exec")
        self.legacy = deps.get("legacy")
        self.activity = deps.get("activity")
        if self.activity is None:
            from .knowledge_proxy import KnowledgeActivityLog

            self.activity = KnowledgeActivityLog()

    @property
    def repo(self) -> Any:
        store = self.store if self.store is not None else getattr(self.server, "repo", None)
        if store is None:
            return None
        # MysqlStore 把各领域 Repo 挂在同名属性上；知识库服务需要的是
        # KnowledgeRepo（连接器 + 旧版 knowledge_settings/投稿方法都在它身上）。
        sub = getattr(store, "knowledge", None)
        return sub if sub is not None else store

    def service(self) -> Any:
        if self.svc is not None:
            return self.svc
        try:
            from hhcortex.knowledge.service import Service

            self.svc = Service(self.repo, _random_id)
        except Exception:
            self.svc = None
        return self.svc

    def executor(self) -> Any:
        if self.exec is not None:
            return self.exec
        svc = self.service()
        if svc is None:
            return None
        try:
            from hhcortex.knowledge.executor import Executor

            self.exec = Executor(svc)
        except Exception:
            self.exec = None
        return self.exec

    async def owner_user_id(self, request: Request) -> tuple[int, bool]:
        user = await ac.request_user(request, True, self.server)
        if user is not None and int(getattr(user, "id", 0) or 0) > 0:
            return int(user.id), True
        if not ac.auth_required():
            return 0, True
        return 0, False

    def _unauthorized(self) -> Response:
        return gh.json_response({"error": "请先登录"}, 401)

    async def _require_user(self, request: Request) -> tuple[int, Response | None]:
        uid, ok = await self.owner_user_id(request)
        if not ok:
            return 0, self._unauthorized()
        return uid, None

    # -- connector types -----------------------------------------------------

    async def connector_types(self, request: Request) -> Response:
        svc = self.service()
        return gh.json_response(svc.connector_types() if svc is not None else [])

    # -- connectors ----------------------------------------------------------

    async def list_connectors(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        svc = self.service()
        items = await svc.list_connectors(uid) if svc is not None else []
        return gh.json_response(items or [])

    async def create_connector(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        try:
            payload = await gh.decode(request)
        except Exception as exc:
            return gh.respond(exc)
        if not isinstance(payload, dict):
            payload = {}
        input_ = _connector_input(payload)
        input_.id = ""
        try:
            created = await self.service().create_connector(request, uid, input_)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(created, 201)

    async def get_connector(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        connector_id = str((request.path_params or {}).get("id") or "")
        item = await self.service().get_connector(uid, connector_id)
        if item is None:
            from hhcortex import apperr
            from hhcortex.knowledge.connector import ERR_CONNECTOR_NOT_FOUND

            return gh.respond(apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND))
        return gh.json_response(item)

    async def update_connector(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        try:
            payload = await gh.decode(request)
        except Exception as exc:
            return gh.respond(exc)
        if not isinstance(payload, dict):
            payload = {}
        connector_id = str((request.path_params or {}).get("id") or "")
        try:
            updated = await self.service().update_connector(request, uid, connector_id, _connector_input(payload))
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(updated)

    async def delete_connector(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        connector_id = str((request.path_params or {}).get("id") or "")
        try:
            await self.service().delete_connector(uid, connector_id)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response({"ok": True})

    async def check_connector(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        try:
            payload = await gh.decode_optional(request)
        except Exception as exc:
            return gh.respond(exc)
        if not isinstance(payload, dict):
            payload = {}
        conn_id = str(payload.get("connectorId") or "").strip()
        if not conn_id:
            conn_id = str(payload.get("id") or "").strip()
        result = await self.service().check_connector(request, uid, conn_id, _connector_input(payload))
        return gh.json_response(result)

    async def check_connector_by_id(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        try:
            payload = await gh.decode_optional(request)
        except Exception as exc:
            return gh.respond(exc)
        if not isinstance(payload, dict):
            payload = {}
        connector_id = str((request.path_params or {}).get("id") or "")
        result = await self.service().check_connector(request, uid, connector_id, _connector_input(payload))
        return gh.json_response(result)

    async def connector_sources(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        connector_id = str((request.path_params or {}).get("id") or "")
        try:
            sources = await self.service().list_connector_sources(request, uid, connector_id)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response([_record_to_dict(item) for item in (sources or [])])

    # -- reference options / check ------------------------------------------

    @staticmethod
    def _source_view(source: Any) -> dict[str, Any]:
        return {
            "description": getattr(source, "description", "") or "",
            "docCount": int(getattr(source, "doc_count", 0) or 0),
            "id": getattr(source, "id", "") or "",
            "name": getattr(source, "name", "") or "",
        }

    async def reference_options(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        svc = self.service()
        type_meta = {m.type: m for m in svc.connector_types()}
        target_id = gh.query(request, "connectorId").strip()
        want_sources = gh.query(request, "sources") == "true"
        if target_id != "" and want_sources:
            conn = await svc.get_connector(uid, target_id)
            if conn is None or not conn.enabled:
                from hhcortex import apperr
                from hhcortex.knowledge.connector import ERR_CONNECTOR_NOT_FOUND

                return gh.respond(apperr.new(apperr.Kind.NOT_FOUND, ERR_CONNECTOR_NOT_FOUND))
            try:
                sources = await svc.list_connector_sources(request, uid, target_id)
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response([self._source_view(s) for s in (sources or [])])

        connectors = await svc.list_connectors(uid)
        options: list[dict[str, Any]] = []
        for conn in connectors or []:
            if not conn.enabled:
                continue
            meta = type_meta.get(conn.type)
            item: dict[str, Any] = {
                "endpoint": conn.endpoint,
                "id": conn.id,
                "name": conn.name,
                "scoped": bool(getattr(meta, "supports_sub_sources", False)),
                "secretConfigured": bool(conn.secret_configured),
                "type": conn.type,
                "typeName": getattr(meta, "name", "") if meta is not None else "",
            }
            if want_sources and meta is not None and meta.supports_sub_sources:
                try:
                    sources = await svc.list_connector_sources(request, uid, conn.id)
                except Exception:
                    sources = None
                if sources is not None:
                    item["sources"] = [self._source_view(s) for s in sources]
                    item = {key: item[key] for key in sorted(item)}
            options.append(item)
        return gh.json_response(options)

    async def check_references(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        try:
            body = await gh.decode(request)
        except Exception as exc:
            return gh.respond(exc)
        raw_refs = body.get("knowledgeRefs") if isinstance(body, dict) else None
        from hhcortex.domain import knowledge_ref
        from hhcortex.domain import models as domain_models

        refs = [
            r if isinstance(r, domain_models.KnowledgeRef) else domain_models.KnowledgeRef.from_wire(r)
            for r in (raw_refs or [])
        ]
        try:
            knowledge_ref.validate_knowledge_refs(refs)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        try:
            from hhcortex.knowledge.connector import CALL_TIMEOUT
        except Exception:
            CALL_TIMEOUT = 30.0
        deadline = time.monotonic() + CALL_TIMEOUT
        exec_ = self.executor()
        svc = self.service()
        for ref in refs:
            if time.monotonic() > deadline:
                return gh.json_response({"error": "知识服务探测超时"}, 504)
            try:
                await exec_.reference_tools(request, uid, ref)
            except Exception as exc:
                return gh.json_response({"error": ref.connector_id + "：" + str(exc)}, 400)
            if ref.mode == "allowlist" and len(ref.sources) > 0:
                try:
                    sources = await svc.list_connector_sources(request, uid, ref.connector_id)
                except Exception:
                    return gh.json_response({"error": ref.connector_id + "：无法校验子知识库范围"}, 400)
                if sources:
                    allowed = {s.id for s in sources}
                    for source_id in ref.sources:
                        if source_id not in allowed:
                            return gh.json_response({"error": "知识库来源失效或未授权：" + source_id}, 400)
        return gh.empty_response(204)

    # -- usage ---------------------------------------------------------------

    async def get_usage(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        connector_id = gh.query(request, "connectorId").strip()
        limit = 50
        raw_limit = gh.query(request, "limit").strip()
        if raw_limit:
            parsed = _as_int(raw_limit)
            if parsed > 0:
                limit = parsed
        summary = await self.service().usage_summary(uid, connector_id, limit)
        return gh.json_response(summary)

    async def list_usage_events(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        from hhcortex.domain import models as domain_models

        filter_ = domain_models.KnowledgeUsageEventFilter(
            connector_id=gh.query(request, "connectorId").strip(),
            document_id=gh.query(request, "documentId").strip(),
            caller_kind=gh.query(request, "callerKind").strip(),
            query=gh.query(request, "query").strip(),
            limit=50,
        )
        raw_limit = gh.query(request, "limit").strip()
        if raw_limit:
            parsed = _as_int(raw_limit)
            if parsed > 0:
                filter_.limit = parsed
        raw_offset = gh.query(request, "offset").strip()
        if raw_offset:
            parsed = _as_int(raw_offset)
            if parsed >= 0:
                filter_.offset = parsed
        page = await self.service().usage_events(uid, filter_)
        return gh.json_response(page)

    async def reset_usage(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)
        if denied is not None:
            return denied
        connector_id = gh.query(request, "connectorId").strip()
        try:
            await self.service().reset_usage(uid, connector_id)
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response({"ok": True})


def register_routes(server: Any) -> None:
    handler = knowledge_handler(server)
    server.get("/api/knowledge/connector-types", handler.connector_types)
    server.get("/api/knowledge/connectors", handler.list_connectors)
    server.post("/api/knowledge/connectors", handler.create_connector)
    server.get("/api/knowledge/connectors/:id", handler.get_connector)
    server.put("/api/knowledge/connectors/:id", handler.update_connector)
    server.delete("/api/knowledge/connectors/:id", handler.delete_connector)
    server.post("/api/knowledge/connectors/check", handler.check_connector)
    server.post("/api/knowledge/connectors/:id/check", handler.check_connector_by_id)
    server.get("/api/knowledge/connectors/:id/sources", handler.connector_sources)
    server.get("/api/knowledge/reference-options", handler.reference_options)
    server.post("/api/knowledge/reference-check", handler.check_references)
    server.get("/api/knowledge/usage", handler.get_usage)
    server.get("/api/knowledge/usage/events", handler.list_usage_events)
    server.delete("/api/knowledge/usage", handler.reset_usage)


__all__ = [
    "KnowledgeHandlers",
    "is_knowledge_search_or_read_tool",
    "knowledge_handler",
    "knowledge_reference_prompt_context",
    "knowledge_server_meta",
    "knowledge_tool_description",
    "knowledge_tool_namespace",
    "register_routes",
]