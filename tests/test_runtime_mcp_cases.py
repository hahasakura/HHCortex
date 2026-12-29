"""MCP credential binding, call-config, CLI, and platform preparation tests.

Overlaps kept alongside existing tests:

- Credential binding, platform rebasing and GitHub policy overlap ``test_runtime_conv_mcp.py``; this file keeps each scenario intact with exact assertions.
- Call-config server cases overlap ``test_runtime_conv_mcp.py::test_mcp_call_config_servers_*``; this file adds empty-config JSON and exact transport/alias checks.
- CLI cases extend the stdio tests in ``test_runtime_conv_mcp.py`` with main dispatch cases (list, tools, call, argument validation, alias matching and config load errors).

Platform/implementation adaptations:

- The fake stdio MCP server is written as a Python server script and run through ``sys.executable`` on Windows.
- ``mcp_call_main`` is async and accepts ``stdout``/``stderr`` streams, so CLI tests await it and pass ``io.StringIO`` sinks.
- ``MCPTarget.GitHTTPCredentials`` accepts ``{"github.com": {"token": "..."}}`` (the same shape used by existing runtime tests).
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from hhcortex.domain.constants import KnowledgeMCPServerID, PlatformMCPServerID
from hhcortex.domain.models import AgentAssetBundle, MCPServerDefinition
from hhcortex.runtime.github_mcp import bind_github_mcp_headers
from hhcortex.runtime.mcp_call import (
    MCPCallConfigFile,
    MCPCallServer,
    authorization_header,
    load_mcp_call_config,
    match_mcp_call_server,
    mcp_call_config_servers,
    mcp_call_main,
    mcp_call_server_matches,
    run_stdio_mcp,
    stdio_mcp_call,
)
from hhcortex.runtime.mcp_credentials import bind_credential_mcp_headers
from hhcortex.runtime.platform_mcp import MCPTarget, prepare_mcp_servers


def _credential_server(
    name: str, kind: str, headers: dict[str, str] | None = None
) -> MCPServerDefinition:
    return MCPServerDefinition(
        id="srv-" + name,
        name=name,
        transport="http",
        url="https://" + name + ".example",
        auth_type="credential",
        credential_kind=kind,
        headers=headers if headers is not None else {},
    )


def test_bind_credential_mcp_headers_injects_bearer() -> None:
    assets = AgentAssetBundle(mcp_servers=[_credential_server("gateway", "corp-gateway")])
    out, dropped, err = bind_credential_mcp_headers(assets, {"corp-gateway": "tok-1"}, True)
    assert err is None
    assert dropped == []
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-1"
    assert "Authorization" not in assets.mcp_servers[0].headers


def test_bind_credential_mcp_headers_replaces_stored_authorization() -> None:
    assets = AgentAssetBundle(
        mcp_servers=[
            _credential_server(
                "gateway", "corp-gateway", {"authorization": "stale", "X-Keep": "v"}
            )
        ]
    )
    out, _, err = bind_credential_mcp_headers(assets, {"corp-gateway": "tok-2"}, True)
    assert err is None
    server = out.mcp_servers[0]
    assert server.headers["Authorization"] == "Bearer tok-2"
    assert not any(
        key.casefold() == "authorization" and key != "Authorization"
        for key in server.headers
    )
    assert server.headers["X-Keep"] == "v"


def test_bind_credential_mcp_headers_missing_credential_fails_when_required() -> None:
    assets = AgentAssetBundle(mcp_servers=[_credential_server("gateway", "corp-gateway")])
    _, _, err = bind_credential_mcp_headers(assets, None, True)
    assert err is not None
    assert "corp-gateway" in str(err)


def test_bind_credential_mcp_headers_drops_missing_when_optional() -> None:
    assets = AgentAssetBundle(
        mcp_servers=[
            _credential_server("needs-cred", "absent"),
            _credential_server("has-cred", "corp-gateway"),
        ]
    )
    out, dropped, err = bind_credential_mcp_headers(assets, {"corp-gateway": "tok-3"}, False)
    assert err is None
    assert dropped == ["needs-cred"]
    assert [server.name for server in out.mcp_servers] == ["has-cred"]
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-3"


def test_bind_credential_mcp_headers_missing_kind_fails() -> None:
    assets = AgentAssetBundle(mcp_servers=[_credential_server("gateway", "  ")])
    _, _, err = bind_credential_mcp_headers(assets, {"x": "y"}, True)
    assert err is not None


def test_bind_credential_mcp_headers_ignores_other_servers() -> None:
    plain = MCPServerDefinition(
        id="p", name="plain", transport="http", url="https://plain.example"
    )
    assets = AgentAssetBundle(mcp_servers=[plain])
    out, _, err = bind_credential_mcp_headers(assets, None, True)
    assert err is None
    assert not out.mcp_servers[0].headers


def test_prepare_mcp_servers_binds_credential_auth() -> None:
    assets = AgentAssetBundle(mcp_servers=[_credential_server("gateway", "corp-gateway")])
    out, warnings, err = prepare_mcp_servers(
        assets, MCPTarget(extra_credentials={"corp-gateway": "tok-4"})
    )
    assert err is None
    assert warnings == []
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-4"


def test_prepare_mcp_servers_drops_missing_credential_when_optional() -> None:
    assets = AgentAssetBundle(
        mcp_servers=[
            _credential_server("needs-cred", "absent"),
            _credential_server("has-cred", "corp-gateway"),
        ]
    )
    out, warnings, err = prepare_mcp_servers(
        assets, MCPTarget(extra_credentials={"corp-gateway": "tok-5"})
    )
    assert err is None
    assert len(warnings) == 1
    assert "needs-cred" in warnings[0]
    assert [server.name for server in out.mcp_servers] == ["has-cred"]
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-5"


def test_bind_credential_mcp_headers_same_name_servers_filter_independently() -> None:
    missing = _credential_server("gateway", "absent")
    missing.id = "project-gateway"
    extra = {"corp-gateway": "tok-6"}

    with_cred = _credential_server("gateway", "corp-gateway")
    with_cred.id = "personal-gateway"
    out, dropped, err = bind_credential_mcp_headers(
        AgentAssetBundle(mcp_servers=[missing, with_cred]), extra, False
    )
    assert err is None
    assert dropped == ["gateway"]
    assert [server.id for server in out.mcp_servers] == ["personal-gateway"]
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-6"

    plain = MCPServerDefinition(
        id="personal-gateway",
        name="gateway",
        transport="http",
        url="https://plain.example",
    )
    out, dropped, err = bind_credential_mcp_headers(
        AgentAssetBundle(mcp_servers=[missing, plain]), extra, False
    )
    assert err is None
    assert dropped == ["gateway"]
    assert [server.id for server in out.mcp_servers] == ["personal-gateway"]


def test_github_mcp_binds_only_to_official_host_without_mutating_stored_assets() -> None:
    assets = AgentAssetBundle(
        mcp_servers=[
            MCPServerDefinition(
                id="github",
                auth_type="github-token",
                url="https://api.githubcopilot.com/mcp/",
                headers={"X-Test": "value"},
            )
        ]
    )
    bound, err = bind_github_mcp_headers(assets, "user-token", True)
    assert err is None
    assert bound.mcp_servers[0].headers["Authorization"] == "Bearer user-token"
    assert "Authorization" not in assets.mcp_servers[0].headers
    _, err = bind_github_mcp_headers(assets, "", True)
    assert err is not None
    assets.mcp_servers[0].url = "https://attacker.invalid/mcp"
    _, err = bind_github_mcp_headers(assets, "user-token", True)
    assert err is not None


def test_prepare_mcp_servers_rebases_for_execution_machines() -> None:
    servers = [
        MCPServerDefinition(
            id=KnowledgeMCPServerID,
            url="http://127.0.0.1:8080/runners/knowledge/mcp",
        ),
        MCPServerDefinition(id=PlatformMCPServerID, url="/mcp"),
        MCPServerDefinition(id="third-party", url="http://kb.example/mcp"),
    ]
    got, warnings, err = prepare_mcp_servers(
        AgentAssetBundle(mcp_servers=servers),
        MCPTarget(server_url="https://loop.example/"),
    )
    assert err is None
    assert warnings == []
    assert [server.url for server in got.mcp_servers] == [
        "https://loop.example/runners/knowledge/mcp",
        "https://loop.example/mcp",
        "http://kb.example/mcp",
    ]
    assert servers[0].url == "http://127.0.0.1:8080/runners/knowledge/mcp"


def test_prepare_mcp_servers_drops_unaddressable_for_cloud() -> None:
    got, warnings, err = prepare_mcp_servers(
        AgentAssetBundle(
            mcp_servers=[
                MCPServerDefinition(
                    id=KnowledgeMCPServerID, url="/runners/knowledge/mcp"
                ),
                MCPServerDefinition(
                    id=PlatformMCPServerID, url="http://10.0.0.1:8080/mcp"
                ),
                MCPServerDefinition(id="relative-third-party", url="/not-ours"),
            ]
        ),
        MCPTarget(),
    )
    assert err is None
    assert len(got.mcp_servers) == 2
    assert got.mcp_servers[0].id == PlatformMCPServerID
    assert len(warnings) == 1
    assert KnowledgeMCPServerID in warnings[0]
    assert "AGENTFLOW_PLATFORM_MCP_URL" in warnings[0]


def test_prepare_mcp_servers_github_credential_policy() -> None:
    assets = AgentAssetBundle(
        mcp_servers=[
            MCPServerDefinition(
                id="github",
                name="GitHub",
                auth_type="github-token",
                url="https://api.githubcopilot.com/mcp/",
            )
        ]
    )
    _, _, err = prepare_mcp_servers(assets, MCPTarget(require_credentials=True))
    assert err is not None
    got, _, err = prepare_mcp_servers(assets, MCPTarget())
    assert err is None
    assert got.mcp_servers[0].headers.get("Authorization", "") == ""
    got, _, err = prepare_mcp_servers(
        assets,
        MCPTarget(
            git_http_credentials={"github.com": {"token": "ghp_test"}},
            require_credentials=True,
        ),
    )
    assert err is None
    assert got.mcp_servers[0].headers["Authorization"] == "Bearer ghp_test"


def test_mcp_call_config_servers_normalizes_transport_and_skips_incomplete() -> None:
    servers = [
        MCPServerDefinition(
            id="stdio-default", name="Local", command="/bin/mcp", args=["--serve"]
        ),
        MCPServerDefinition(
            id="http-upper",
            name="Remote",
            transport=" HTTP ",
            url="https://mcp.example.com/mcp",
            auth_type="bearer",
            headers={"X-Team": "a"},
            timeout_sec=30,
        ),
        MCPServerDefinition(id="http-missing-url", transport="http", url="  "),
        MCPServerDefinition(
            id="stdio-missing-command", transport="stdio", command=" "
        ),
    ]
    got = mcp_call_config_servers(servers)
    assert len(got) == 2
    local, remote = got
    assert local.id == "stdio-default"
    assert local.transport == "stdio"
    assert local.command == "/bin/mcp"
    assert local.args == ["--serve"]
    assert remote.id == "http-upper"
    assert remote.transport == "http"
    assert remote.url == "https://mcp.example.com/mcp"
    assert remote.auth_type == "bearer"
    assert remote.timeout_sec == 30
    assert remote.headers["X-Team"] == "a"
    assert remote.aliases[0] == "http-upper"
    servers[0].args[0] = "mutated"
    servers[1].headers["X-Team"] = "mutated"
    assert local.args == ["--serve"]
    assert remote.headers["X-Team"] == "a"


def test_mcp_call_config_servers_empty_marshals_as_array() -> None:
    raw = json.dumps(
        MCPCallConfigFile(servers=mcp_call_config_servers([])).to_wire(),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert raw == '{"servers":[]}'


def test_mcp_call_config_servers_carries_identity_environment_and_working_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HHCORTEX_TEST_MCP_CALL_TOKEN", "tok-123")
    servers = [
        MCPServerDefinition(
            id="mcp-github-1",
            name="GitHub",
            market_id="market-github",
            command="/bin/github-mcp",
            working_directory="tools/../srv",
            environment={
                "PLAIN": "value",
                "TOKEN": "Bearer ${secret:HHCORTEX_TEST_MCP_CALL_TOKEN}",
                "MISSING": "${secret:HHCORTEX_TEST_MCP_CALL_UNSET}",
            },
        ),
        MCPServerDefinition(
            id="Files.Server",
            command="bin/files-mcp",
            working_directory="data",
            file_refs=[{"path": "bin/files-mcp"}],  # type: ignore[list-item]
        ),
    ]
    got = mcp_call_config_servers(servers)
    assert len(got) == 2
    gh, files = got
    assert gh.name == "GitHub"
    assert gh.market_id == "market-github"
    assert gh.cwd == "srv"
    assert gh.environment == {"PLAIN": "value", "TOKEN": "Bearer tok-123"}
    assert "MISSING" not in gh.environment
    assert gh.aliases[:3] == ["mcp-github-1", "market-github", "GitHub"]
    assert files.cwd == ".agentflow/mcp/filesserver/data"
    assert files.environment == {}


def _write_python_stdio_server(
    root: Path,
    filename: str = "server.py",
    final_json: str = "",
) -> Path:
    """Write a Python stdio MCP server usable on Windows."""
    script = root / filename
    if final_json:
        source = (
            "import json, sys\n"
            "sys.stdin.readline()\n"
            'print(json.dumps({"id": 1, "result": {}}), flush=True)\n'
            "sys.stdin.readline()\n"
            "sys.stdin.readline()\n"
            f"print({final_json!r}, flush=True)\n"
        )
    else:
        source = (
            "import json, sys\n"
            "sys.stdin.readline()\n"
            'print(json.dumps({"jsonrpc": "2.0", "id": 99, "result": {}}), flush=True)\n'
            'print(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}), flush=True)\n'
            "sys.stdin.readline()\n"
            "request = sys.stdin.readline()\n"
            'if "tools/list" in request:\n'
            '    print(json.dumps({"jsonrpc": "2.0", "id": 2, "result": '
            '{"tools": [{"name": "read"}, {"name": ""}, {"name": "write"}]}}), flush=True)\n'
            "else:\n"
            '    print(json.dumps({"jsonrpc": "2.0", "id": 2, "result": '
            '{"content": [{"type": "text", "text": "done"}, {"type": "image", "text": "ignored"}], '
            '"isError": False}}), flush=True)\n'
        )
    script.write_text(source, encoding="utf-8")
    return script


async def _run_cli(
    args: list[str],
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = await mcp_call_main(args, out, err)
    return code, out.getvalue(), err.getvalue()


async def test_mcp_call_cli_stdio_tools_calls_and_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _write_python_stdio_server(tmp_path, "mcp-server")
    config_path = tmp_path / "mcp.json"
    config = MCPCallConfigFile(
        servers=[
            MCPCallServer(
                id="mcp-local-id",
                name="Local Server",
                market_id="market",
                command=sys.executable,
                args=[str(server)],
                transport="stdio",
                aliases=["local"],
                environment={"CVR": "1"},
            ),
            MCPCallServer(
                id="http-one",
                name="Remote",
                url="http://127.0.0.1:1",
                transport="http",
                auth_type="github-token",
            ),
        ]
    )
    config_path.write_text(
        json.dumps(config.to_wire(), ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setenv("AGENTFLOW_MCP_CONFIG", str(config_path))
    loaded = load_mcp_call_config()
    assert len(loaded.servers) == 2

    code, out, _ = await _run_cli(["list"])
    assert code == 0
    listed = json.loads(out)
    assert [row["id"] for row in listed] == ["mcp-local-id", "http-one"]

    code, out, _ = await _run_cli(["tools", "local"])
    assert code == 0
    assert json.loads(out) == ["read", "write"]

    code, out, _ = await _run_cli(["call", "Local Server", "read", '{"path":"x"}'])
    assert code == 0
    assert out.strip() == "done"

    code, _, err = await _run_cli(["call", "local", "read", "[]"])
    assert code == 1
    assert "JSON 对象" in err

    code, _, err = await _run_cli(["call", "Remote", "read"])
    assert code == 1
    assert "GitHub" in err

    for args in ([], ["bad"], ["tools"], ["call"]):
        code, _, _ = await _run_cli(args)
        assert code != 0, args


async def test_mcp_call_matching_aliases_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    servers = [
        MCPCallServer(
            id="one", name="Same", market_id="m1", aliases=["alias"]
        ),
        MCPCallServer(
            id="two", name="Same", market_id="m2", aliases=["other"]
        ),
    ]
    with pytest.raises(ValueError):
        match_mcp_call_server(servers, "")
    got = match_mcp_call_server(servers, "alias")
    assert got.id == "one"
    with pytest.raises(ValueError, match="多个"):
        match_mcp_call_server(servers, "Same")
    with pytest.raises(ValueError):
        match_mcp_call_server(servers, "absent")
    assert mcp_call_server_matches(servers[0], "m1")
    assert not mcp_call_server_matches(servers[0], "none")
    assert authorization_header({" Authorization ": " token "}) == "token"
    assert authorization_header(None) == ""

    monkeypatch.setenv("AGENTFLOW_MCP_CONFIG", "")
    with pytest.raises(ValueError):
        load_mcp_call_config()
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_MCP_CONFIG", str(bad))
    with pytest.raises(ValueError):
        load_mcp_call_config()


async def test_mcp_stdio_raw_and_error_responses(tmp_path: Path) -> None:
    root = tmp_path / "server-root"
    root.mkdir()
    script = root / "server.py"

    def write_server(final_json: str) -> None:
        _write_python_stdio_server(root, "server.py", final_json)

    server = MCPCallServer(
        name="fake",
        command=sys.executable,
        args=[str(script)],
        transport="stdio",
        timeout_sec=2,
    )
    write_server(
        '{"id":2,"result":{"content":[{"type":"text","text":"bad"}],"isError":true}}'
    )
    with pytest.raises(ValueError, match="mcp tool x: bad"):
        await stdio_mcp_call(server, "x", {})
    write_server('{"id":2,"result":"raw"}')
    got = await stdio_mcp_call(server, "x", {})
    assert got == '"raw"'
    write_server('{"id":2,"error":{"code":-1,"message":"failure"}}')
    with pytest.raises(ValueError, match=r"mcp error \[-1\]: failure"):
        await run_stdio_mcp(server, "tools/list", {})
    server.command = str(root / "missing")
    with pytest.raises(ValueError):
        await run_stdio_mcp(server, "tools/list", None)