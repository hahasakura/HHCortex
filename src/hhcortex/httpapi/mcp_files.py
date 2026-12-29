"""MCP server file endpoints."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from . import mcp, skill_files


class MCPFilesMixin:
    async def editable_mcp(self, request: Request, server: Any, server_id: str) -> tuple[Any, Response | None]:
        store = mcp._store_of(server)
        catalog = getattr(store, "catalog", None) if store is not None else None
        existing = await gh.await_maybe(catalog.mcp_server(server_id)) if catalog is not None else None
        if existing is None:
            return None, gh.json_response({"error": "MCP 不存在"}, 404)
        denied = await self.allow_mcp_server_write(request, server, existing)  # type: ignore[attr-defined]
        if denied is not None:
            return existing, denied
        if str(getattr(existing, "market_id", "") or "") != "":
            return existing, gh.json_response({"error": "市场 MCP 不能上传自定义程序"}, 400)
        return existing, None

    async def mcp_files(self, request: Request, server: Any) -> Response:
        server_id = str((request.path_params or {}).get("id") or "").strip()
        _existing, denied = await self.editable_mcp(request, server, server_id)
        if denied is not None:
            return denied
        try:
            form = await skill_files.parse_multipart(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": "上传内容无效或超过 65MB 请求上限"}, 400) if exc.status == 400 else gh.respond(exc)
        try:
            from hhcortex.domain import assets

            max_file_bytes = int(assets.MCPFileMaxBytes)
            max_count = int(assets.MCPMaxFileCount)
            total_max = int(assets.MCPTotalMaxBytes)
        except Exception:
            max_file_bytes, max_count, total_max = 1 << 20, 500, 64 << 20
        try:
            inputs, _seen = await skill_files.build_upload_inputs(
                form,
                max_file_bytes=max_file_bytes,
            )
        except skill_files._ConflictError as exc:
            return gh.json_response({"error": str(exc)}, 409)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        except ValueError as exc:
            return gh.json_response({"error": str(exc)}, 400)
        total = sum(len(item.content) for item in inputs)
        if len(inputs) > max_count or total > total_max:
            return gh.json_response({"error": "MCP 文件数量或总量超过限制"}, 400)
        store = mcp._store_of(server)
        catalog = getattr(store, "catalog", None) if store is not None else None
        try:
            if catalog is not None:
                await gh.await_maybe(catalog.put_mcp_files(server_id, inputs))
        except Exception as exc:
            return gh.respond(exc)
        saved = await gh.await_maybe(catalog.mcp_server(server_id)) if catalog is not None else None
        return gh.json_response(mcp._public_mcp_server(saved))

    async def mcp_file(self, request: Request, server: Any) -> Response:
        server_id = str((request.path_params or {}).get("id") or "").strip()
        file_path = str((request.path_params or {}).get("path") or "")
        file_path = file_path.removeprefix("/")
        _existing, denied = await self.editable_mcp(request, server, server_id)
        if denied is not None:
            return denied
        try:
            from hhcortex.domain.assets import validate_relative_file_path

            validate_relative_file_path(file_path)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        store = mcp._store_of(server)
        catalog = getattr(store, "catalog", None) if store is not None else None
        method = request.method.upper()
        if method == "GET":
            content = await gh.await_maybe(catalog.mcp_file_content(server_id, file_path)) if catalog is not None else None
            if content is None:
                return gh.json_response({"error": "file not found"}, 404)
            return skill_files.content_response(bytes(content), file_path)
        if method == "DELETE":
            try:
                if catalog is not None:
                    await gh.await_maybe(catalog.delete_mcp_file(server_id, file_path))
            except Exception as exc:
                return gh.respond(exc)
            saved = await gh.await_maybe(catalog.mcp_server(server_id)) if catalog is not None else None
            return gh.json_response(mcp._public_mcp_server(saved))
        return gh.json_response({"error": "method not allowed"}, 405)


def register_routes(server: Any) -> mcp.MCPHandlers:
    handler = mcp.ensure_handler(server)
    if not isinstance(handler, MCPFilesMixin):
        # Attach the mixin methods to the shared handler class once.
        for name in ("editable_mcp", "mcp_files", "mcp_file"):
            setattr(mcp.MCPHandlers, name, getattr(MCPFilesMixin, name))
    server.post("/api/mcp-servers/:id/files", handler.mcp_files)
    server.get("/api/mcp-servers/:id/files/*path", handler.mcp_file)
    server.delete("/api/mcp-servers/:id/files/*path", handler.mcp_file)
    return handler


__all__ = ["MCPFilesMixin", "register_routes"]