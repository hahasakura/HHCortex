"""Tracker MCP binding and catalog header resolution."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlparse


@dataclass
class MCPBinding:
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    source: str = ""


def _resolve_mcp_headers(server) -> dict[str, str]:
    """Resolve headers for a catalog MCP server.

    Lazily imports ``hhcortex.runtime.materialize`` because that package is
    being migrated in parallel; a local equivalent is used if unavailable.
    """
    try:
        from hhcortex.runtime.materialize import resolve_mcp_headers

        return dict(resolve_mcp_headers(server))
    except ImportError:
        pass
    headers = {str(k): str(v) for k, v in (getattr(server, "headers", None) or {}).items()}
    return headers


def bind_tracker_mcp(kind: str, cfg, servers, env_token: str) -> MCPBinding:
    kind = (kind or "").strip().lower()
    cfg_url = (getattr(cfg, "gongfeng_mcpurl", "") or "").strip()
    exact = ["gongfeng-delivery", "gongfeng"]
    needles = ["gongfeng"]
    if kind == "tapd":
        cfg_url = (getattr(cfg, "tapdmcpurl", "") or "").strip()
        exact = ["tapd-delivery", "tapd"]
        needles = ["tapd"]

    catalog, has_catalog = find_catalog_http(servers or [], exact, needles)
    out = MCPBinding(url=cfg_url, headers={})
    if has_catalog:
        url = (catalog.url or "").strip()
        if url:
            out.url = url
        try:
            hdrs = _resolve_mcp_headers(catalog)
        except Exception:
            hdrs = {}
        if hdrs:
            out.headers = dict(hdrs)
            out.source = "catalog:" + catalog.id

    if kind == "tapd" and not header_has(out.headers, "Authorization"):
        gf, ok = find_catalog_http(servers or [], ["gongfeng-delivery", "gongfeng"], ["gongfeng"])
        if ok:
            gf_url = (gf.url or "").strip()
            if not gf_url:
                gf_url = (getattr(cfg, "gongfeng_mcpurl", "") or "").strip()
            if out.url != "" and same_mcp_host(out.url, gf_url):
                try:
                    hdrs = _resolve_mcp_headers(gf)
                except Exception:
                    hdrs = {}
                if header_has(hdrs, "Authorization"):
                    out.headers = dict(hdrs)
                    out.source = "catalog:" + gf.id + "+tapd-url"

    if out.url == "":
        return out
    if not header_has(out.headers, "Authorization"):
        token = (env_token or "").strip()
        if token:
            out.headers["Authorization"] = bearer_header(token)
        if out.source == "":
            if token:
                out.source = "env:AGENTFLOW_MCP_TOKEN"
            else:
                out.source = "none"
    return out


def bind_project_owner_tracker_mcp(kind: str, cfg, servers, project_id: str, owner) -> MCPBinding:
    binding = bind_project_user_tracker_mcp(kind, cfg, servers, project_id, owner, "Owner")
    binding.source = "project-owner:" + (owner.login_name or "").strip()
    return binding


def bind_project_user_tracker_mcp(kind: str, cfg, servers, project_id: str, user, role: str) -> MCPBinding:
    project_id = (project_id or "").strip()
    role = (role or "").strip()
    if role == "":
        role = "用户"
    project_servers = []
    for server in servers or []:
        if (
            server.scope == "project"
            and (server.project_id or "").strip() == project_id
            and project_tracker_kind_match(kind, server)
        ):
            project_servers.append(server)
    binding = bind_tracker_mcp(kind, cfg, project_servers, "")
    if (binding.url or "").strip() == "":
        raise ValueError(f"项目 {project_id} 未配置 {tracker_display_name(kind)} MCP 地址")
    if not header_has(binding.headers, "Authorization"):
        raise ValueError(
            f"项目 {project_id} 的 {tracker_display_name(kind)} MCP 未配置认证：请在 MCP Headers 中提供 "
            f"Authorization（{role} {(user.login_name or '').strip()}）"
        )
    binding.headers = dict(binding.headers)
    binding.source = "project-user:" + (user.login_name or "").strip()
    return binding


def project_tracker_kind_match(kind: str, server) -> bool:
    kind = (kind or "").strip().lower()
    if kind == "":
        return False
    market = (server.market_id or "").strip().lower()
    if market == kind or market == kind + "-delivery":
        return True
    if kind == "tapd" and market == "70":
        return True
    if kind == "gongfeng" and market in ("61", "gongfeng-delivery"):
        return True
    key = " ".join(
        [
            server.id or "",
            server.name or "",
            server.url or "",
            server.market_id or "",
        ]
    ).strip().lower()
    return kind in key


def tracker_display_name(kind: str) -> str:
    if (kind or "").strip().lower() == "tapd":
        return "TAPD"
    return "工蜂"


def find_catalog_http(servers, exact_ids, needles):
    by_id = {}
    for srv in servers or []:
        if (srv.transport or "").strip().lower() != "http":
            continue
        by_id[srv.id] = srv
    for item_id in exact_ids:
        if item_id in by_id:
            return by_id[item_id], True
    matches = []
    for srv in servers or []:
        if (srv.transport or "").strip().lower() != "http":
            continue
        key = (f"{srv.id or ''} {srv.name or ''} {srv.url or ''}").lower()
        for needle in needles:
            if needle != "" and needle.lower() in key:
                matches.append(srv)
                break
    matches.sort(key=lambda item: item.id)
    if not matches:
        return None, False
    return matches[0], True


def bearer_header(value: str) -> str:
    value = (value or "").strip()
    if value.lower().startswith("bearer "):
        return value
    return "Bearer " + value


def header_has(headers, name: str) -> bool:
    for key, value in (headers or {}).items():
        if (key or "").strip().lower() == name.lower() and (value or "").strip() != "":
            return True
    return False


def same_mcp_host(a: str, b: str) -> bool:
    try:
        ua = urlparse((a or "").strip())
        ub = urlparse((b or "").strip())
    except ValueError:
        return False
    if not ua.netloc or not ub.netloc:
        return False
    return ua.netloc.lower() == ub.netloc.lower()


__all__ = [
    "MCPBinding",
    "bearer_header",
    "bind_project_owner_tracker_mcp",
    "bind_project_user_tracker_mcp",
    "bind_tracker_mcp",
    "find_catalog_http",
    "header_has",
    "project_tracker_kind_match",
    "same_mcp_host",
    "tracker_display_name",
]