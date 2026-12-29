"""Prepare platform-provided MCP servers for an execution target."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from hhcortex.domain.constants import KnowledgeMCPServerID, PlatformMCPServerID
from hhcortex.domain.models import AgentAssetBundle, MCPServerDefinition

from .github_mcp import bind_github_mcp_headers
from .mcp_credentials import bind_credential_mcp_headers


@dataclass
class MCPTarget:
    server_url: str = ""
    git_http_credentials: dict[str, Any] = field(default_factory=dict)
    extra_credentials: dict[str, str] = field(default_factory=dict)
    require_credentials: bool = False
    ssh_repositories_only: bool = False


def _copy_bundle(assets: AgentAssetBundle, servers: list[MCPServerDefinition]) -> AgentAssetBundle:
    return AgentAssetBundle(
        rules=list(assets.rules),
        skills=list(assets.skills),
        mcp_servers=servers,
        skill_files=dict(assets.skill_files),
        mcp_files=dict(assets.mcp_files),
    )


def _credential_token(credential: Any, key: str) -> str:
    if credential is None:
        return ""
    if key in ("token", "Token"):
        value = getattr(credential, "token", None)
        if value is None and isinstance(credential, dict):
            value = credential.get("token", credential.get("Token"))
        return value or ""
    return ""


def prepare_mcp_servers(assets: AgentAssetBundle, target: MCPTarget) -> tuple[AgentAssetBundle, list[str], Exception | None]:
    warnings: list[str] = []
    github_token = ""
    credential = target.git_http_credentials.get("github.com") if target.git_http_credentials else None
    if credential is not None:
        token = getattr(credential, "token", None)
        if token is None and isinstance(credential, dict):
            token = credential.get("token", credential.get("Token"))
        if token:
            github_token = token
    servers = list(assets.mcp_servers)
    if target.ssh_repositories_only and github_token == "":
        filtered: list[MCPServerDefinition] = []
        for server in servers:
            if server.auth_type == "github-token":
                warnings.append("Git SSH 仓库可直接推送分支；未配置 GitHub Token，已跳过 " + server.id)
                continue
            filtered.append(server)
        servers = filtered
        assets = _copy_bundle(assets, servers)
    bound, github_err = bind_github_mcp_headers(assets, github_token, target.require_credentials)
    if github_err is not None:
        return bound, [], github_err
    bound, cred_dropped, cred_err = bind_credential_mcp_headers(
        bound, target.extra_credentials, target.require_credentials
    )
    if cred_err is not None:
        return bound, [], cred_err
    for name in cred_dropped:
        warnings.append("未配置所需凭证，已跳过 " + name)
    base = target.server_url.strip().rstrip("/")
    if base != "":
        bound = _copy_bundle(bound, rebase_platform_mcp(bound.mcp_servers, base))
    else:
        kept, dropped = drop_unreachable_platform_mcp(bound.mcp_servers)
        bound = _copy_bundle(bound, kept)
        for server_id in dropped:
            warnings.append(
                "未注入 "
                + server_id
                + "：当前执行实例未配置平台地址（AGENTFLOW_PLATFORM_MCP_URL 或 AGENTFLOW_API_URL，需为沙箱可访问的地址）"
            )
    return bound, warnings, None


def is_platform_mcp(server_id: str) -> bool:
    return (
        server_id == PlatformMCPServerID
        or server_id == KnowledgeMCPServerID
        or server_id.startswith(KnowledgeMCPServerID + "-")
    )


def _copy_server(server: MCPServerDefinition) -> MCPServerDefinition:
    return MCPServerDefinition(**{f: getattr(server, f) for f in MCPServerDefinition.__dataclass_fields__})


def rebase_platform_mcp(servers: list[MCPServerDefinition], base: str) -> list[MCPServerDefinition]:
    out: list[MCPServerDefinition] = []
    for server in servers:
        copied = _copy_server(server)
        if is_platform_mcp(copied.id):
            copied.url = base + platform_mcp_path(copied.url)
        out.append(copied)
    return out


def drop_unreachable_platform_mcp(servers: list[MCPServerDefinition]) -> tuple[list[MCPServerDefinition], list[str]]:
    kept: list[MCPServerDefinition] = []
    dropped: list[str] = []
    for server in servers:
        if is_platform_mcp(server.id) and "://" not in (server.url or ""):
            dropped.append(server.id)
            continue
        kept.append(server)
    return kept, dropped


def platform_mcp_path(raw: str) -> str:
    try:
        parsed = urlsplit(raw or "")
    except ValueError:
        return raw
    if parsed.path:
        if parsed.query:
            return parsed.path + "?" + parsed.query
        return parsed.path
    return raw