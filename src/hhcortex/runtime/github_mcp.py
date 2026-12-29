"""Bind GitHub MCP authentication headers."""

from __future__ import annotations

from urllib.parse import urlsplit

from hhcortex.domain.models import AgentAssetBundle, MCPServerDefinition


def _clone_bundle(assets: AgentAssetBundle) -> AgentAssetBundle:
    servers = []
    for server in assets.mcp_servers:
        headers = None if server.headers is None else dict(server.headers)
        copied = MCPServerDefinition(
            **{
                **{f: getattr(server, f) for f in MCPServerDefinition.__dataclass_fields__},
                "headers": headers,
            }
        )
        servers.append(copied)
    return AgentAssetBundle(
        rules=list(assets.rules),
        skills=list(assets.skills),
        mcp_servers=servers,
        skill_files=dict(assets.skill_files),
        mcp_files=dict(assets.mcp_files),
    )


def bind_github_mcp_headers(assets: AgentAssetBundle, token: str, required: bool) -> tuple[AgentAssetBundle, Exception | None]:
    out = _clone_bundle(assets)
    for server in out.mcp_servers:
        if server.auth_type != "github-token":
            continue
        try:
            parsed = urlsplit(server.url or "")
            scheme = parsed.scheme
            host = parsed.hostname
            port = parsed.port
            username = parsed.username
        except ValueError:
            return out, ValueError("GitHub token authentication requires the official HTTPS MCP endpoint")
        host_port = f"{host}:{port}" if port is not None and port != 443 else host
        if (
            scheme != "https"
            or host != "api.githubcopilot.com"
            or username is not None
            or (port is not None and port != 443)
            or not (server.url or "").startswith("https://")
        ):
            return out, ValueError("GitHub token authentication requires the official HTTPS MCP endpoint")
        if host_port != "api.githubcopilot.com":
            return out, ValueError("GitHub token authentication requires the official HTTPS MCP endpoint")
        server.headers = {} if server.headers is None else dict(server.headers)
        for key in list(server.headers.keys()):
            if key.casefold() == "authorization":
                del server.headers[key]
        stripped = (token or "").strip()
        if stripped == "":
            if required:
                return out, ValueError("GitHub MCP requires the responsible user's Git token")
            continue
        server.headers["Authorization"] = "Bearer " + stripped
    return out, None