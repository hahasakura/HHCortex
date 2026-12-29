"""MCP server catalog endpoints."""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import project_access as pa
from . import server as server_module


def _store_of(server: Any) -> Any:
    return getattr(server, "store", None) or getattr(server, "repo", None)


async def configure_sync(server: Any, store: Any) -> None:
    sync = getattr(server, "sync", None)
    if sync is None or store is None:
        return
    catalog = getattr(store, "catalog", None)
    if catalog is None:
        return
    cfg = await gh.await_maybe(catalog.sync_config())
    configure = getattr(sync, "configure_with_store", None) or getattr(sync, "ConfigureWithStore", None)
    if callable(configure):
        await gh.await_maybe(configure(cfg, store))


def _public_mcp_server(value: Any) -> Any:
    try:
        from hhcortex.domain.mcp_masking import public_mcp_server

        return public_mcp_server(value)
    except Exception:
        return value


def _public_mcp_servers(values: list[Any]) -> list[Any]:
    try:
        from hhcortex.domain.mcp_masking import public_mcp_servers

        return list(public_mcp_servers(list(values)))
    except Exception:
        return list(values)


async def respond_mcp_write_error(err: BaseException) -> Response:
    try:
        from hhcortex.repo.mcp_batch import MCPImportDuplicateIDError, MCPServerChangedError
    except Exception:
        MCPImportDuplicateIDError = ()  # type: ignore[assignment]
        MCPServerChangedError = ()  # type: ignore[assignment]
    if isinstance(err, MCPImportDuplicateIDError):
        return gh.json_response({"error": str(err)}, 400)
    if isinstance(err, MCPServerChangedError):
        return gh.json_response({"error": str(err)}, 409)
    return gh.respond(err)


async def mcp_write_error_response(err: BaseException) -> Response:
    return await respond_mcp_write_error(err)


class MCPHandlers:
    """Handler group for MCP server catalog, files, probe and market routes."""

    def __init__(self, server: Any) -> None:
        self.server = server

    @property
    def store(self) -> Any:
        return _store_of(self.server)

    def _catalog(self) -> Any:
        store = self.store
        return getattr(store, "catalog", None) if store is not None else None

    async def allow_mcp_server_write(self, request: Request, server: Any, definition: Any) -> Response | None:
        scope = str(getattr(definition, "scope", "") or "")
        if scope == "personal":
            user = await ac.request_user(request, True, server)
            if (
                user is not None
                and int(getattr(user, "id", 0) or 0) > 0
                and int(getattr(user, "id", 0) or 0) == int(getattr(definition, "owner_user_id", 0) or 0)
            ):
                return None
            return gh.json_response({"error": "不能修改其他用户的个人 MCP"}, 403)
        project = str(getattr(definition, "project_id", "") or "").strip()
        if project != "":
            return await pa.require_project_writer(request, server, project)
        return await pa.require_platform_admin(request, server)

    async def authorize_mcp_destination(self, request: Request, server: Any, definition: Any) -> Response | None:
        definition.scope = str(getattr(definition, "scope", "") or "").strip()
        if definition.scope != "personal":
            return await self.allow_mcp_server_write(request, server, definition)
        user = await ac.request_user(request, True, server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "添加个人 MCP 前请先登录"}, 401)
        definition.owner_user_id = int(getattr(user, "id", 0) or 0)
        return None

    async def mcp_servers(self, request: Request, server: Any) -> Response:
        method = request.method.upper()
        catalog = self._catalog()
        if method == "GET":
            user_id = 0
            current = await ac.request_user(request, True, server)
            if current is not None:
                user_id = int(getattr(current, "id", 0) or 0)
            allowed_projects, _restricted = await pa.visible_project_id_set(request, server)
            items = await gh.await_maybe(catalog.mcp_servers()) if catalog is not None else []
            visible = server_module._visible_mcp_servers(list(items or []), user_id, allowed_projects)
            return gh.json_response(_public_mcp_servers(visible))
        if method == "DELETE":
            server_id = gh.query(request, "id").strip()
            existing = await gh.await_maybe(catalog.mcp_server(server_id)) if catalog is not None else None
            if existing is None:
                return gh.json_response({"error": "MCP 不存在"}, 404)
            denied = await self.allow_mcp_server_write(request, server, existing)
            if denied is not None:
                return denied
            try:
                if catalog is not None:
                    await gh.await_maybe(catalog.delete_mcp_server(server_id))
            except Exception as exc:
                return gh.respond(exc)
            return gh.respond(None)
        if method == "PUT":
            try:
                from hhcortex.domain.models import MCPServerDefinition
                from hhcortex.repo.mcp_batch import MCPServerChange

                value = await gh.decode(request, MCPServerDefinition)
            except gh.HTTPError as exc:
                return gh.respond(exc)
            except Exception as exc:
                return gh.respond(exc)
            existing = await gh.await_maybe(catalog.mcp_server(value.id)) if catalog is not None else None
            if existing is not None:
                denied = await self.allow_mcp_server_write(request, server, existing)
                if denied is not None:
                    return denied
                if str(getattr(existing, "market_id", "") or "") != "":
                    return gh.json_response({"error": "市场 MCP 不能直接修改，请移除后重新添加"}, 400)
                value.scope = existing.scope
                value.project_id = existing.project_id
                value.owner_user_id = existing.owner_user_id
                value.market_id = ""
                value.icon_url = ""
            else:
                denied = await self.authorize_mcp_destination(request, server, value)
                if denied is not None:
                    return denied
            try:
                change = MCPServerChange(definition=value, previous=existing or MCPServerDefinition())
                saved = await gh.await_maybe(catalog.save_mcp_servers([change]))
            except Exception as exc:
                return await respond_mcp_write_error(exc)
            await configure_sync(server, self.store)
            first = saved[0] if saved else value
            return gh.json_response(_public_mcp_server(first))
        return gh.json_response({"error": "method not allowed"}, 405)

    async def mcp_import(self, request: Request, server: Any) -> Response:
        try:
            from hhcortex.domain import assets
            from hhcortex.domain.models import MCPServerDefinition
            from hhcortex.repo.mcp_batch import MCPServerChange

            raw = await gh.decode(request)
            raw_text = json.dumps(raw, ensure_ascii=False)
            imported = assets.parse_mcp_import(raw_text)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        seen: dict[str, int] = {}
        for index, item in enumerate(imported):
            key = item.id.strip().lower()
            if key == "":
                continue
            if key in seen:
                first = seen[key]
                message = (
                    f"第 {index + 1} 项与第 {first + 1} 项的 id {json.dumps(item.id.strip(), ensure_ascii=False)} "
                    "重复，同一次导入中 id 不能重复（不区分大小写）"
                )
                return gh.json_response({"error": message}, 400)
            seen[key] = index
        catalog = self._catalog()
        changes: list[Any] = []
        for index, item in enumerate(imported):
            item.scope = (item.scope or "").strip()
            existing = await gh.await_maybe(catalog.mcp_server(item.id)) if catalog is not None else None
            if existing is not None:
                denied = await self.allow_mcp_server_write(request, server, existing)
                if denied is not None:
                    return denied
                if (str(getattr(existing, "scope", "") or "") == "personal") != (item.scope == "personal"):
                    return gh.json_response({"error": "不能通过导入更改个人 MCP 的范围"}, 409)
            denied = await self.authorize_mcp_destination(request, server, item)
            if denied is not None:
                return denied
            try:
                assets.validate_mcp_server(item)
            except Exception as exc:
                return gh.json_response({"error": f"第 {index + 1} 项无效: {exc}"}, 400)
            changes.append(MCPServerChange(definition=item, previous=existing or MCPServerDefinition()))
        try:
            saved = await gh.await_maybe(catalog.save_mcp_servers(changes)) if catalog is not None else []
        except Exception as exc:
            return await respond_mcp_write_error(exc)
        await configure_sync(server, self.store)
        saved_list = list(saved or [])
        return gh.json_response({"imported": len(saved_list), "servers": _public_mcp_servers(saved_list)})


    async def mcp_streamable(self, request: Request) -> Response:
        """Serve the stateless Streamable HTTP MCP endpoint at ``/mcp``.

        Delegates to ``hhcortex.mcpserver`` with an in-process API invoker.
        """
        try:
            from hhcortex.mcpserver.server import LocalInvoker
            from hhcortex.mcpserver.server import Server as MCPServer
        except Exception as exc:  # pragma: no cover - defensive
            return gh.respond(exc)
        apps = getattr(self.server, "_apps", None) or []
        app = apps[-1] if apps else None
        if app is None:
            app = server_module.create_app(self.server)
        cache = getattr(self, "_mcp_streamable", None)
        cache_key = id(app)
        if not isinstance(cache, tuple) or cache[0] != cache_key:
            cache = (cache_key, MCPServer(LocalInvoker.for_asgi(app)).http_handler())
            try:
                self._mcp_streamable = cache
            except Exception:
                pass
        asgi_app = cache[1]
        body = await request.body()
        raw_headers = []
        for key, value in request.headers.items():
            try:
                raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))
            except UnicodeEncodeError:
                pass
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method.upper(),
            "scheme": "http",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "query_string": bytes(request.scope.get("query_string", b"") or b""),
            "headers": raw_headers,
            "client": request.scope.get("client", ("127.0.0.1", 0)),
            "server": request.scope.get("server", ("hhcortex", 80)),
        }
        sent = False

        async def receive() -> dict[str, Any]:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        status = 200
        response_headers: list[tuple[str, str]] = []
        chunks: list[bytes] = []

        async def send(message: dict[str, Any]) -> None:
            nonlocal status, response_headers
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 200))
                response_headers = [
                    (key.decode("latin-1"), value.decode("latin-1"))
                    for key, value in message.get("headers", [])
                ]
            elif message.get("type") == "http.response.body":
                chunks.append(message.get("body", b"") or b"")

        from .conversation_sop import CHAT_SESSION_HEADER, conversation_session_token, reset_conversation_session

        conversation_token = conversation_session_token(request.headers.get(CHAT_SESSION_HEADER, ""))
        try:
            await asgi_app(scope, receive, send)
        except Exception as exc:
            return gh.respond(exc)
        finally:
            reset_conversation_session(conversation_token)
        headers: dict[str, str] = {}
        for key, value in response_headers:
            lower = key.lower()
            if lower in headers:
                headers[lower] = headers[lower] + ", " + value
            else:
                headers[lower] = value
        return Response(content=b"".join(chunks), status_code=status, headers=headers)


def ensure_handler(server: Any) -> MCPHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("mcp")
    if isinstance(existing, MCPHandlers):
        return existing
    attr = getattr(server, "mcp", None)
    if isinstance(attr, MCPHandlers):
        handlers["mcp"] = attr
        return attr
    handler = MCPHandlers(server)
    handlers["mcp"] = handler
    try:
        server.mcp = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> MCPHandlers:
    handler = ensure_handler(server)
    server.get("/api/mcp-servers", handler.mcp_servers)
    server.put("/api/mcp-servers", handler.mcp_servers)
    server.delete("/api/mcp-servers", handler.mcp_servers)
    server.post("/api/mcp-servers/import", handler.mcp_import)
    server.any("/mcp", handler.mcp_streamable)
    return handler


__all__ = [
    "MCPHandlers",
    "configure_sync",
    "ensure_handler",
    "mcp_write_error_response",
    "register_routes",
    "respond_mcp_write_error",
]