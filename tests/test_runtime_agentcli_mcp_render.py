"""Agent CLI MCP config rendering tests.

Overlaps kept alongside existing tests:

- These cases overlap the chat-config assertions in ``test_runtime_agent_cli.py::test_write_agent_cli_mcp_config_chat``, ``test_runtime_agentcli_core.py::test_write_agent_cli_mcp_config_zcode`` and the ZCode/Kimi cases in ``test_runtime_agent_cli_zcode.py``. This file keeps the rendering scenarios: OpenCode server normalization, DeepSeek insert ordering/truncation, Kimi default tool timeout, and stdio args omission across Pi/Kimi/Cursor/Antigravity.

Implementation adaptations:

- The fixture uses ``host_agent_cli_home(home)`` targeting the host home directory.
- Tests assert parsed JSON structures (dict/list equality) with the same fields.
- The gate server id is ``GATE_MCP_SERVER_ID`` (``agentflow-gate``) from ``gate_mcp.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hhcortex.domain.models import MCPServerDefinition
from hhcortex.runtime.agent_cli import (
    AGENT_CLI_MCP_PATHS,
    AgentCLIMCPOptions,
    host_agent_cli_home,
    write_agent_cli_mcp_config,
)
from hhcortex.runtime.gate_mcp import GATE_MCP_SERVER_ID
from hhcortex.runtime.materialize import mcp_config_entries


def _read_doc(home: Path, rel: str) -> Any:
    return json.loads((home / rel).read_text(encoding="utf-8"))


def _home(tmp_path: Path, name: str = "home") -> tuple[Path, Any]:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    return root, host_agent_cli_home(str(root))


def test_write_agent_cli_mcp_config_open_code_servers(tmp_path: Path) -> None:
    home, cli_home = _home(tmp_path)
    entries = {
        "http": {
            "type": "http",
            "url": "http://127.0.0.1:1/mcp",
            "headers": {"Authorization": "Bearer x"},
        },
        "http-bare": {"url": "http://127.0.0.1:2/mcp"},
        "stdio-str": {
            "command": "node",
            "args": ["a.js", "--flag"],
            "env": {"K": "V"},
            "cwd": "/w",
        },
        "stdio-any": {"command": "py", "args": ["b.py"]},
        "empty": {},
        "invalid": "not-a-map",
    }
    write_agent_cli_mcp_config(
        "opencode", cli_home, entries, AgentCLIMCPOptions()
    )
    got = _read_doc(home, ".config/opencode/opencode.json")["mcp"]
    assert got == {
        "http": {
            "type": "remote",
            "url": "http://127.0.0.1:1/mcp",
            "enabled": True,
            "timeout": 600000,
            "headers": {"Authorization": "Bearer x"},
        },
        "http-bare": {
            "type": "remote",
            "url": "http://127.0.0.1:2/mcp",
            "enabled": True,
            "timeout": 600000,
        },
        "stdio-str": {
            "type": "local",
            "command": ["node", "a.js", "--flag"],
            "enabled": True,
            "timeout": 600000,
            "environment": {"K": "V"},
        },
        "stdio-any": {
            "type": "local",
            "command": ["py", "b.py"],
            "enabled": True,
            "timeout": 600000,
        },
    }


def test_write_agent_cli_mcp_config_deep_seek_inserts(tmp_path: Path) -> None:
    home, cli_home = _home(tmp_path)
    long_id = "agentflow.platform/" + "x" * 40
    entries = {
        "a-http": {
            "url": "http://127.0.0.1:1/mcp",
            "headers": {"H": "1"},
        },
        "b.stdio": {
            "command": "node",
            "args": ["s.js"],
            "env": {"K": "V"},
            "cwd": "/w",
        },
        long_id: {"command": "bin"},
        "skip": {},
    }
    write_agent_cli_mcp_config("dsh", cli_home, entries, AgentCLIMCPOptions())
    long_name = ("agentflow_platform_" + "x" * 40)[:32]
    want = [
        {
            "insert": [
                {
                    "id": "agentflow-mcp-a-http",
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {
                        "serverName": "a-http",
                        "toolCallTimeoutMs": 600000,
                        "transport": "streamable-http",
                        "url": "http://127.0.0.1:1/mcp",
                        "headers": {"H": "1"},
                    },
                },
                {
                    "id": "agentflow-mcp-" + long_name,
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {
                        "serverName": long_name,
                        "toolCallTimeoutMs": 600000,
                        "transport": "stdio",
                        "command": "bin",
                    },
                },
                {
                    "id": "agentflow-mcp-b_stdio",
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {
                        "serverName": "b_stdio",
                        "toolCallTimeoutMs": 600000,
                        "transport": "stdio",
                        "command": "node",
                        "args": ["s.js"],
                        "env": {"K": "V"},
                        "cwd": "/w",
                    },
                },
            ]
        }
    ]
    rel = AGENT_CLI_MCP_PATHS["dsh"]
    assert _read_doc(home, rel) == want

    empty, empty_home = _home(tmp_path, "empty")
    write_agent_cli_mcp_config(
        "dsh", empty_home, {"skip": {}}, AgentCLIMCPOptions()
    )
    assert _read_doc(empty, rel) == []


def test_write_agent_cli_mcp_config_kimi_tool_timeout(tmp_path: Path) -> None:
    home, cli_home = _home(tmp_path)
    entries = {
        "http": {
            "type": "http",
            "url": "http://127.0.0.1:1/mcp",
            "headers": {"Authorization": "Bearer x"},
        },
        "stdio": {"command": "node", "args": ["a.js"]},
    }
    write_agent_cli_mcp_config("kimi", cli_home, entries, AgentCLIMCPOptions())
    got = _read_doc(home, ".kimi-code/mcp.json")["mcpServers"]
    assert got == {
        "http": {
            "url": "http://127.0.0.1:1/mcp",
            "headers": {"Authorization": "Bearer x"},
            "toolTimeoutMs": 600000,
        },
        "stdio": {
            "command": "node",
            "args": ["a.js"],
            "toolTimeoutMs": 600000,
        },
    }


def test_write_agent_cli_mcp_config_stdio_args(tmp_path: Path) -> None:
    entries = mcp_config_entries(
        [
            MCPServerDefinition(id=GATE_MCP_SERVER_ID, command="gate-mcp"),
            MCPServerDefinition(id="empty-args", command="tool", args=[]),
            MCPServerDefinition(
                id="with-args", command="node", args=["server.js", "--stdio"]
            ),
        ]
    )
    for kind in ("pi", "kimi", "cursor", "agy"):
        home, cli_home = _home(tmp_path, f"home-{kind}")
        write_agent_cli_mcp_config(kind, cli_home, entries, AgentCLIMCPOptions())
        doc = _read_doc(home, AGENT_CLI_MCP_PATHS[kind])
        servers = doc["mcpServers"]
        for server_id in (GATE_MCP_SERVER_ID, "empty-args"):
            assert "args" not in servers[server_id], (kind, server_id)
        assert servers["with-args"]["args"] == ["server.js", "--stdio"]