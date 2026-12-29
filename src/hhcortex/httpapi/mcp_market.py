"""MCP market catalog and install endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import mcp

MCP_MARKET_ITEM_MISSING = "MCP 市场条目不存在"
MCP_INSTALL_ID_ALTERNATES = 8
MCP_INSTALL_ID_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]+")


def _catalog_path() -> Any:
    from pathlib import Path

    return Path(__file__).resolve().parents[3] / "internal" / "httpapi" / "mcp_market_catalog.json"


def _load_catalog() -> dict[str, Any]:
    try:
        payload = json.loads(_catalog_path().read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except Exception:
        pass
    return {"source": "", "tag": "", "fetchedAt": "", "items": []}


class MCPMarketItem:
    def __init__(self, data: dict[str, Any]) -> None:
        self.id = str(data.get("id") or "")
        self.name = str(data.get("name") or "")
        self.description = str(data.get("description") or "")
        self.category = str(data.get("category") or "")
        self.tags = [str(item) for item in (data.get("tags") or [])]
        self.icon_url = str(data.get("iconUrl") or "")
        self.detail_url = str(data.get("detailUrl") or "")
        self.tool_examples = [str(item) for item in (data.get("toolExamples") or [])]
        self.url = str(data.get("url") or "")
        self.transport = str(data.get("transport") or "")
        self.auth_type = str(data.get("authType") or "")
        self.credential_kind = str(data.get("credentialKind") or "")
        self.official = bool(data.get("official", False))
        self.aliases = [str(item) for item in (data.get("aliases") or [])]

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out["id"] = self.id
        out["name"] = self.name
        out["description"] = self.description
        out["category"] = self.category
        out["tags"] = list(self.tags)
        if self.icon_url:
            out["iconUrl"] = self.icon_url
        if self.detail_url:
            out["detailUrl"] = self.detail_url
        if self.tool_examples:
            out["toolExamples"] = list(self.tool_examples)
        out["url"] = self.url
        out["transport"] = self.transport
        out["authType"] = self.auth_type
        if self.credential_kind:
            out["credentialKind"] = self.credential_kind
        out["official"] = self.official
        if self.aliases:
            out["aliases"] = list(self.aliases)
        return out


_CATALOG_CACHE: dict[str, Any] | None = None


def _catalog() -> dict[str, Any]:
    global _CATALOG_CACHE
    if _CATALOG_CACHE is None:
        raw = _load_catalog()
        items = [MCPMarketItem(item) for item in (raw.get("items") or []) if isinstance(item, dict)]
        _CATALOG_CACHE = {
            "source": str(raw.get("source") or ""),
            "tag": str(raw.get("tag") or ""),
            "fetchedAt": str(raw.get("fetchedAt") or ""),
            "items": items,
        }
    return _CATALOG_CACHE


def mcp_market_items() -> list[MCPMarketItem]:
    return list(_catalog()["items"])


def _clean_id_part(value: str) -> str:
    return MCP_INSTALL_ID_UNSAFE.sub("-", value or "").strip("-")


def mcp_install_id(market_id: str, scope: str, owner: str) -> str:
    value = f"mcp-{_clean_id_part(market_id)}-{_clean_id_part(scope)}-{_clean_id_part(owner)}"
    if len(value.encode("utf-8")) > 64:
        digest = hashlib.sha256(value.encode("utf-8")).digest()
        value = f"{value[:31]}-{digest[:16].hex()}"
    return value


def mcp_in_destination(server: Any, scope: str, owner: str) -> bool:
    server_scope = str(getattr(server, "scope", "") or "")
    if scope == "project":
        return server_scope == "project" and str(getattr(server, "project_id", "") or "") == owner
    if scope == "personal":
        return server_scope == "personal" and str(int(getattr(server, "owner_user_id", 0) or 0)) == owner
    return False


async def destination_mcp_install_id(
    store: Any, key: bytes | None, base: str, scope: str, owner: str
) -> str:
    catalog = getattr(store, "catalog", None) if store is not None else None

    async def lookup(server_id: str) -> Any:
        if catalog is None:
            return None
        return await gh.await_maybe(catalog.mcp_server(server_id))

    ident = mcp_install_id(base, scope, owner)
    existing = await lookup(ident)
    if existing is not None and mcp_in_destination(existing, scope, owner):
        return ident
    candidates = [ident]
    if key:
        for index in range(MCP_INSTALL_ID_ALTERNATES):
            mac = hmac.new(key, digestmod=hashlib.sha256)
            mac.update(b"hhcortex-mcp-install-id\x00" + ident.encode("utf-8"))
            if index > 0:
                mac.update(b"\x00" + str(index).encode("utf-8"))
            alt_base = f"{base}-{mac.digest()[:6].hex()}"
            candidates.append(mcp_install_id(alt_base, scope, owner))
    free = ""
    if existing is None:
        free = ident
    for candidate in candidates[1:]:
        found = await lookup(candidate)
        if found is not None and mcp_in_destination(found, scope, owner):
            return candidate
        if found is None and free == "":
            free = candidate
    if free != "":
        return free
    suffix = secrets.token_bytes(6).hex()
    return mcp_install_id(f"{base}-{suffix}", scope, owner)


def market_item(item_id: str) -> MCPMarketItem | None:
    ident = (item_id or "").strip()
    if ident == "":
        return None
    for item in mcp_market_items():
        if item.id == ident or ident in item.aliases:
            return item
    return None


def same_market_item(a: str, b: str) -> bool:
    item_a = market_item(a)
    item_b = market_item(b)
    if item_a is not None and item_b is not None:
        return item_a.id == item_b.id
    return a != "" and a == b


def mcp_market_search_text(item: MCPMarketItem) -> str:
    parts = [item.id, item.name, item.description, item.category, item.url]
    parts.extend(item.tags)
    parts.extend(item.aliases)
    parts.extend(item.tool_examples)
    return " ".join(parts).lower()


def filter_mcp_market(items: list[MCPMarketItem], q: str) -> list[MCPMarketItem]:
    query = (q or "").strip().lower()
    if query == "":
        return list(items)
    terms = query.split()
    out: list[MCPMarketItem] = []
    for item in items:
        hay = mcp_market_search_text(item)
        if all(term in hay for term in terms):
            out.append(item)
    return out


def public_mcp_server(value: Any) -> Any:
    return mcp._public_mcp_server(value)


def public_mcp_servers(values: list[Any]) -> list[Any]:
    return mcp._public_mcp_servers(values)


async def install_market_mcp(store: Any, market_id: str, project_id: str) -> tuple[Any, bool, Exception | None]:
    item = market_item(market_id)
    if item is None:
        return None, False, ValueError(MCP_MARKET_ITEM_MISSING)
    project_id = (project_id or "").strip()
    if project_id == "":
        return None, False, ValueError("项目级 MCP 需要当前项目")
    if store is None:
        return None, False, ValueError("项目不存在")
    projects = getattr(store, "projects", None)
    project = await gh.await_maybe(projects.project(project_id)) if projects is not None else None
    if project is None:
        return None, False, ValueError("项目不存在")
    catalog = getattr(store, "catalog", None)
    servers = await gh.await_maybe(catalog.mcp_servers()) if catalog is not None else []
    for existing in list(servers or []):
        if (
            same_market_item(str(getattr(existing, "market_id", "") or ""), item.id)
            and str(getattr(existing, "scope", "") or "") == "project"
            and str(getattr(existing, "project_id", "") or "") == project_id
        ):
            return existing, False, None
    from hhcortex.domain.models import MCPServerDefinition
    from hhcortex.repo.mcp_batch import MCPServerChange, MCPServerChangedError

    install_id = await destination_mcp_install_id(store, None, item.id, "project", project_id)
    server = MCPServerDefinition(
        id=install_id,
        market_id=item.id,
        name=item.name,
        description=item.description,
        icon_url=item.icon_url,
        transport=item.transport,
        url=item.url,
        auth_type=item.auth_type,
        credential_kind=item.credential_kind,
        scope="project",
        project_id=project_id,
        timeout_sec=60,
        updated_at=datetime.now(UTC),
    )
    try:
        saved = await gh.await_maybe(catalog.save_mcp_servers([MCPServerChange(definition=server)]))
    except MCPServerChangedError:
        existing = await gh.await_maybe(catalog.mcp_server(server.id))
        if (
            existing is not None
            and str(getattr(existing, "scope", "") or "") == "project"
            and str(getattr(existing, "project_id", "") or "") == project_id
            and same_market_item(str(getattr(existing, "market_id", "") or ""), item.id)
        ):
            return existing, False, None
        return None, False, MCPServerChangedError()
    except Exception as exc:
        return None, False, exc
    saved_list = list(saved or [])
    if not saved_list:
        return server, True, None
    return saved_list[0], True, None


async def ensure_default_project_mcps(store: Any, project_id: str) -> Exception | None:
    # defaultProjectMarketMCPAliases is intentionally empty in this build.
    _ = (store, project_id)
    return None


async def ensure_default_mcps_for_all_projects(store: Any) -> Exception | None:
    if store is None:
        return None
    projects = getattr(store, "projects", None)
    values = await gh.await_maybe(projects.projects()) if projects is not None else []
    for project in list(values or []):
        err = await ensure_default_project_mcps(store, str(getattr(project, "id", "") or ""))
        if err is not None:
            return err
    return None


def visible_mcp_servers_for_user(
    items: list[Any], user_id: int, allowed_projects: set[str] | dict[str, bool] | None
) -> list[Any]:
    out: list[Any] = []
    for item in items:
        if str(getattr(item, "scope", "") or "") == "personal":
            if user_id <= 0 or int(getattr(item, "owner_user_id", 0) or 0) != user_id:
                continue
        else:
            project = str(getattr(item, "project_id", "") or "").strip()
            if project != "" and allowed_projects is not None and project not in allowed_projects:
                continue
        out.append(item)
    return out


def with_market_icons(items: list[Any]) -> list[Any]:
    out = list(items)
    for index, item in enumerate(out):
        market = market_item(str(getattr(item, "market_id", "") or ""))
        if market is not None and market.icon_url.strip() != "":
            import copy

            copied = copy.copy(item)
            copied.icon_url = market.icon_url
            out[index] = copied
    return out


def _install_id_key(server: Any) -> bytes:
    client = getattr(server, "auth_client", None) if server is not None else None
    if client is None:
        try:
            from hhcortex.auth.client import new_client_from_env

            client = new_client_from_env()
        except Exception:
            client = None
    if client is None:
        return b""
    try:
        config = client.config() if callable(getattr(client, "config", None)) else getattr(client, "cfg", None)
        secret = str(getattr(config, "session_secret", "") or "")
        if secret == "":
            secret = str(getattr(client, "process_session_secret", "") or "")
        return secret.encode("utf-8")
    except Exception:
        return b""


def _sorted_dict(values: dict[str, Any]) -> dict[str, Any]:
    return {key: values[key] for key in sorted(values)}


class MarketHandlers:
    """Handler group for MCP market catalog and custom MCP install routes."""

    def __init__(self, server: Any) -> None:
        self.server = server

    @property
    def store(self) -> Any:
        return mcp._store_of(self.server)

    async def mcp_market(self, request: Request, server: Any) -> Response:
        catalog = _catalog()
        items = filter_mcp_market(list(catalog["items"]), gh.query(request, "q"))
        payload = _sorted_dict(
            {
                "source": catalog["source"],
                "fetchedAt": catalog["fetchedAt"],
                "total": len(catalog["items"]),
                "items": [item.to_wire() for item in items],
            }
        )
        return gh.json_response(payload)

    async def mcp_market_install(self, request: Request, server: Any) -> Response:
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(raw, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        market_id = str(raw.get("marketId") or "")
        scope = str(raw.get("scope") or "").strip()
        project_id = str(raw.get("projectId") or "")
        if scope != "project":
            return gh.json_response({"error": "市场 MCP 只能添加到项目；个人范围请添加自定义 MCP"}, 400)
        server_def, created, err = await install_market_mcp(self.store, market_id, project_id)
        if err is not None:
            message = str(err)
            if "MCP 市场条目不存在" in message:
                return gh.json_response({"error": message}, 404)
            if "项目级 MCP" in message:
                return gh.json_response({"error": message}, 400)
            if "项目不存在" in message:
                return gh.json_response({"error": message}, 404)
            return await self._respond_write_error(err)
        if not created:
            return gh.json_response({"error": "当前范围已经添加过这个 MCP"}, 409)
        await self._configure_sync(server)
        return gh.json_response(public_mcp_server(server_def), 201)

    async def mcp_custom_install(self, request: Request, server: Any) -> Response:
        try:
            raw = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(raw, dict):
            return gh.json_response({"error": "invalid request body"}, 400)
        try:
            from hhcortex.domain.models import MCPServerDefinition
            from hhcortex.repo.mcp_batch import MCPServerChange, MCPServerChangedError
        except Exception as exc:
            return gh.respond(exc)
        server_value = raw.get("server")
        try:
            server_def = MCPServerDefinition.from_wire(server_value if isinstance(server_value, dict) else {})
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        base_id = (server_def.id or "").strip()
        server_def.market_id = ""
        server_def.scope = str(raw.get("scope") or "").strip()
        server_def.project_id = ""
        server_def.owner_user_id = 0
        owner_key = ""
        if server_def.scope == "project":
            server_def.project_id = str(raw.get("projectId") or "").strip()
            if server_def.project_id == "":
                return gh.json_response({"error": "项目级 MCP 需要当前项目"}, 400)
            projects = getattr(self.store, "projects", None) if self.store is not None else None
            project = (
                await gh.await_maybe(projects.project(server_def.project_id)) if projects is not None else None
            )
            if project is None:
                return gh.json_response({"error": "项目不存在"}, 404)
            owner_key = server_def.project_id
        elif server_def.scope == "personal":
            user = await ac.request_user(request, True, server)
            if user is None or int(getattr(user, "id", 0) or 0) <= 0:
                return gh.json_response({"error": "添加个人 MCP 前请先登录"}, 401)
            server_def.owner_user_id = int(getattr(user, "id", 0) or 0)
            owner_key = str(server_def.owner_user_id)
        else:
            return gh.json_response({"error": "请选择项目级或个人级"}, 400)
        if base_id == "":
            return gh.json_response({"error": "自定义 MCP 需要标识"}, 400)
        server_def.id = await destination_mcp_install_id(
            self.store, _install_id_key(server), "custom-" + base_id, server_def.scope, owner_key
        )
        catalog = getattr(self.store, "catalog", None) if self.store is not None else None
        try:
            saved = await gh.await_maybe(catalog.save_mcp_servers([MCPServerChange(definition=server_def)]))
        except MCPServerChangedError:
            return gh.json_response({"error": "当前范围已经存在相同标识的自定义 MCP"}, 409)
        except Exception as exc:
            return await self._respond_write_error(exc)
        await self._configure_sync(server)
        saved_list = list(saved or [])
        first = saved_list[0] if saved_list else server_def
        return gh.json_response(public_mcp_server(first), 201)

    async def _configure_sync(self, server: Any) -> None:
        await mcp.configure_sync(server, self.store)

    async def _respond_write_error(self, err: BaseException) -> Response:
        return await mcp.respond_mcp_write_error(err)


def ensure_handler(server: Any) -> MarketHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("market")
    if isinstance(existing, MarketHandlers):
        return existing
    attr = getattr(server, "market", None)
    if isinstance(attr, MarketHandlers):
        handlers["market"] = attr
        return attr
    handler = MarketHandlers(server)
    handlers["market"] = handler
    try:
        server.market = handler
    except Exception:
        pass
    return handler


def register_routes(server: Any) -> MarketHandlers:
    handler = ensure_handler(server)
    server.get("/api/mcp-market", handler.mcp_market)
    server.post("/api/mcp-market/install", handler.mcp_market_install)
    server.post("/api/mcp-servers/custom", handler.mcp_custom_install)
    return handler


__all__ = [
    "MCPMarketItem",
    "MarketHandlers",
    "destination_mcp_install_id",
    "ensure_default_mcps_for_all_projects",
    "ensure_default_project_mcps",
    "ensure_handler",
    "filter_mcp_market",
    "install_market_mcp",
    "market_item",
    "mcp_in_destination",
    "mcp_install_id",
    "mcp_market_items",
    "register_routes",
    "same_market_item",
    "visible_mcp_servers_for_user",
    "with_market_icons",
]