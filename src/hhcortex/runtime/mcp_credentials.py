"""Bind saved personal credentials into HTTP MCP server headers."""

from __future__ import annotations

from hhcortex.domain.models import AgentAssetBundle, MCPServerDefinition
from hhcortex.gofmt import go_quote

MCP_AUTH_CREDENTIAL = "credential"


def clone_headers(headers: dict[str, str] | None) -> dict[str, str]:
    return dict(headers or {})


def bind_credential_mcp_headers(
    assets: AgentAssetBundle,
    extra: dict[str, str] | None,
    required: bool,
) -> tuple[AgentAssetBundle, list[str], Exception | None]:
    extra = extra or {}
    servers: list[MCPServerDefinition] = []
    dropped: list[str] = []
    for original in assets.mcp_servers:
        server = MCPServerDefinition(
            **{f: getattr(original, f) for f in MCPServerDefinition.__dataclass_fields__}
        )
        if (server.auth_type or "").strip().casefold() != MCP_AUTH_CREDENTIAL:
            servers.append(server)
            continue
        kind = (server.credential_kind or "").strip()
        if kind == "":
            out = AgentAssetBundle(
                rules=list(assets.rules),
                skills=list(assets.skills),
                mcp_servers=servers,
                skill_files=dict(assets.skill_files),
                mcp_files=dict(assets.mcp_files),
            )
            return (
                out,
                [],
                ValueError(f"MCP {server.name} declares credential authentication without a credentialKind"),
            )
        token = (extra.get(kind) or "").strip()
        if token == "":
            if required:
                out = AgentAssetBundle(
                    rules=list(assets.rules),
                    skills=list(assets.skills),
                    mcp_servers=servers,
                    skill_files=dict(assets.skill_files),
                    mcp_files=dict(assets.mcp_files),
                )
                return (
                    out,
                    [],
                    ValueError(
                        f"MCP {server.name} requires the saved credential {go_quote(kind)}; configure it in personal settings"
                    ),
                )
            dropped.append(server.name)
            continue
        server.headers = clone_headers(server.headers)
        for key in list(server.headers.keys()):
            if key.strip().casefold() == "authorization":
                del server.headers[key]
        server.headers["Authorization"] = "Bearer " + token
        servers.append(server)
    out = AgentAssetBundle(
        rules=list(assets.rules),
        skills=list(assets.skills),
        mcp_servers=servers,
        skill_files=dict(assets.skill_files),
        mcp_files=dict(assets.mcp_files),
    )
    dropped.sort()
    return out, dropped, None


def requires_mcp_credential(assets: AgentAssetBundle) -> bool:
    for server in assets.mcp_servers:
        if (server.auth_type or "").strip().casefold() == MCP_AUTH_CREDENTIAL:
            return True
    return False