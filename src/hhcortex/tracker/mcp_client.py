"""Tracker MCP client aliases."""

from __future__ import annotations

from hhcortex import mcpclient

MCPClient = mcpclient.Client


def new_mcp_client(url: str, headers: dict[str, str] | None = None) -> MCPClient:
    return mcpclient.new_client(url, headers)


NewMCPClient = new_mcp_client


__all__ = ["MCPClient", "NewMCPClient", "new_mcp_client"]