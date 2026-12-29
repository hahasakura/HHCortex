"""MCP credential masking for API responses."""

from __future__ import annotations

import re
from dataclasses import replace

from .models import MCPServerDefinition

MaskedSecretValue = "******"

_MCP_SECRET_REFERENCE = re.compile(r"^(?:Bearer )?\$\{secret:[A-Za-z0-9_]+\}$")


def public_mcp_server(server: MCPServerDefinition) -> MCPServerDefinition:
    return replace(
        server,
        headers=_mask_mcp_values(server.headers),
        environment=_mask_mcp_values(server.environment),
    )


def public_mcp_servers(servers: list[MCPServerDefinition]) -> list[MCPServerDefinition]:
    return [public_mcp_server(server) for server in servers]


def restore_masked_mcp_secrets(incoming: MCPServerDefinition, existing: MCPServerDefinition) -> None:
    incoming.headers = _restore_masked_values(incoming.headers, existing.headers)
    incoming.environment = _restore_masked_values(incoming.environment, existing.environment)


def _mask_mcp_values(values: dict[str, str] | None) -> dict[str, str] | None:
    if not values:
        return values
    out: dict[str, str] = {}
    for key, value in values.items():
        if value != "" and not _MCP_SECRET_REFERENCE.match(value):
            value = MaskedSecretValue
        out[key] = value
    return out


def _restore_masked_values(incoming: dict[str, str] | None, stored: dict[str, str] | None) -> dict[str, str]:
    incoming = dict(incoming) if incoming is not None else {}
    stored = stored or {}
    for key, value in list(incoming.items()):
        if value != MaskedSecretValue:
            continue
        if key in stored:
            incoming[key] = stored[key]
        else:
            del incoming[key]
    return incoming