"""Tests for MCP binding, platform preparation, and gate MCP helpers."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex.domain.constants import KnowledgeMCPServerID, PlatformMCPServerID
from hhcortex.domain.models import AgentAssetBundle, AgentDefinition, MCPFileRef, MCPServerDefinition
from hhcortex.gofmt import go_quote
from hhcortex.runtime.gate_mcp import (
    expand_platform_path,
    materialize_gate_mcp,
    mock_gate_decision,
    mock_gate_result,
    resolve_gate_mcp_binary,
)
from hhcortex.runtime.github_mcp import bind_github_mcp_headers
from hhcortex.runtime.mcp_call import (
    MCPCallConfigFile,
    MCPCallServer,
    bind_mcp_call_argv,
    load_mcp_call_config,
    mcp_call_config_servers,
    prepare_mcp_call,
    run_stdio_mcp,
    stdio_mcp_call,
    stdio_mcp_tools,
)
from hhcortex.runtime.mcp_credentials import bind_credential_mcp_headers
from hhcortex.runtime.platform_mcp import MCPTarget, prepare_mcp_servers


def _credential_server(name: str, kind: str, headers: dict[str, str] | None = None) -> MCPServerDefinition:
    return MCPServerDefinition(
        id="srv-" + name,
        name=name,
        transport="http",
        url="https://" + name + ".example",
        auth_type="credential",
        credential_kind=kind,
        headers=headers if headers is not None else {},
    )


def test_bind_credential_mcp_headers_injects_bearer_without_mutating() -> None:
    assets = AgentAssetBundle(mcp_servers=[_credential_server("gateway", "corp-gateway")])
    out, dropped, err = bind_credential_mcp_headers(assets, {"corp-gateway": "tok-1"}, True)
    assert err is None
    assert dropped == []
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-1"
    assert "Authorization" not in assets.mcp_servers[0].headers


def test_bind_credential_mcp_headers_replaces_stored_authorization() -> None:
    assets = AgentAssetBundle(
        mcp_servers=[_credential_server("gateway", "corp-gateway", {"authorization": "stale", "X-Keep": "v"})]
    )
    out, _, err = bind_credential_mcp_headers(assets, {"corp-gateway": "tok-2"}, True)
    assert err is None
    srv = out.mcp_servers[0]
    assert srv.headers["Authorization"] == "Bearer tok-2"
    assert not any(k.casefold() == "authorization" and k != "Authorization" for k in srv.headers)
    assert srv.headers["X-Keep"] == "v"


def test_bind_credential_mcp_headers_missing_credential_policy() -> None:
    assets = AgentAssetBundle(mcp_servers=[_credential_server("gateway", "corp-gateway")])
    _, _, err = bind_credential_mcp_headers(assets, None, True)
    assert err is not None
    assert "corp-gateway" in str(err)

    assets = AgentAssetBundle(
        mcp_servers=[
            _credential_server("needs-cred", "absent"),
            _credential_server("has-cred", "corp-gateway"),
        ]
    )
    out, dropped, err = bind_credential_mcp_headers(assets, {"corp-gateway": "tok-3"}, False)
    assert err is None
    assert dropped == ["needs-cred"]
    assert [srv.name for srv in out.mcp_servers] == ["has-cred"]
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-3"


def test_bind_credential_mcp_headers_same_name_servers_filter_independently() -> None:
    missing = _credential_server("gateway", "absent")
    missing.id = "project-gateway"
    with_cred = _credential_server("gateway", "corp-gateway")
    with_cred.id = "personal-gateway"
    out, dropped, err = bind_credential_mcp_headers(
        AgentAssetBundle(mcp_servers=[missing, with_cred]), {"corp-gateway": "tok-4"}, False
    )
    assert err is None
    assert dropped == ["gateway"]
    assert [srv.id for srv in out.mcp_servers] == ["personal-gateway"]
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-4"

    plain = MCPServerDefinition(
        id="personal-gateway", name="gateway", transport="http", url="https://plain.example"
    )
    out, dropped, err = bind_credential_mcp_headers(
        AgentAssetBundle(mcp_servers=[missing, plain]), {"corp-gateway": "tok-4"}, False
    )
    assert err is None
    assert dropped == ["gateway"]
    assert [srv.id for srv in out.mcp_servers] == ["personal-gateway"]


def test_bind_credential_mcp_headers_missing_kind_and_plain_server() -> None:
    blank = _credential_server("gateway", "  ")
    _, _, err = bind_credential_mcp_headers(AgentAssetBundle(mcp_servers=[blank]), {"x": "y"}, True)
    assert err is not None
    plain = MCPServerDefinition(id="p", name="plain", transport="http", url="https://plain.example")
    out, _, err = bind_credential_mcp_headers(AgentAssetBundle(mcp_servers=[plain]), None, True)
    assert err is None
    assert not out.mcp_servers[0].headers


def test_github_mcp_binds_only_official_host() -> None:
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


def test_prepare_mcp_servers_rebases_platform_urls() -> None:
    servers = [
        MCPServerDefinition(id=KnowledgeMCPServerID, url="http://127.0.0.1:8080/runners/knowledge/mcp"),
        MCPServerDefinition(id=PlatformMCPServerID, url="/mcp"),
        MCPServerDefinition(id="third-party", url="http://kb.example/mcp"),
    ]
    got, warnings, err = prepare_mcp_servers(
        AgentAssetBundle(mcp_servers=servers), MCPTarget(server_url="https://loop.example/")
    )
    assert err is None
    assert warnings == []
    assert [srv.url for srv in got.mcp_servers] == [
        "https://loop.example/runners/knowledge/mcp",
        "https://loop.example/mcp",
        "http://kb.example/mcp",
    ]
    assert servers[0].url == "http://127.0.0.1:8080/runners/knowledge/mcp"


def test_prepare_mcp_servers_drops_unaddressable_platform_mcp() -> None:
    got, warnings, err = prepare_mcp_servers(
        AgentAssetBundle(
            mcp_servers=[
                MCPServerDefinition(id=KnowledgeMCPServerID, url="/runners/knowledge/mcp"),
                MCPServerDefinition(id=PlatformMCPServerID, url="http://10.0.0.1:8080/mcp"),
                MCPServerDefinition(id="relative-third-party", url="/not-ours"),
            ]
        ),
        MCPTarget(),
    )
    assert err is None
    assert [srv.id for srv in got.mcp_servers] == [PlatformMCPServerID, "relative-third-party"]
    assert len(warnings) == 1
    assert KnowledgeMCPServerID in warnings[0]
    assert "AGENTFLOW_PLATFORM_MCP_URL" in warnings[0]


def test_prepare_mcp_servers_binds_credential_auth() -> None:
    assets = AgentAssetBundle(mcp_servers=[_credential_server("gateway", "corp-gateway")])
    out, warnings, err = prepare_mcp_servers(assets, MCPTarget(extra_credentials={"corp-gateway": "tok-4"}))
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
    out, warnings, err = prepare_mcp_servers(assets, MCPTarget(extra_credentials={"corp-gateway": "tok-5"}))
    assert err is None
    assert len(warnings) == 1
    assert "needs-cred" in warnings[0]
    assert [srv.name for srv in out.mcp_servers] == ["has-cred"]
    assert out.mcp_servers[0].headers["Authorization"] == "Bearer tok-5"


def test_prepare_mcp_servers_github_policy() -> None:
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
    assert "Authorization" not in got.mcp_servers[0].headers
    got, _, err = prepare_mcp_servers(
        assets,
        MCPTarget(git_http_credentials={"github.com": {"token": "ghp_test"}}, require_credentials=True),
    )
    assert err is None
    assert got.mcp_servers[0].headers["Authorization"] == "Bearer ghp_test"


def test_mcp_call_config_servers_normalizes_and_copies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HHCORTEX_TEST_MCP_CALL_TOKEN", "tok-123")
    servers = [
        MCPServerDefinition(id="stdio-default", name="Local", command="/bin/mcp", args=["--serve"]),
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
        MCPServerDefinition(id="stdio-missing-command", transport="stdio", command=" "),
    ]
    got = mcp_call_config_servers(servers)
    assert len(got) == 2
    local, remote = got
    encoded = MCPCallConfigFile(servers=got).to_wire()
    assert [s["id"] for s in encoded["servers"]] == ["stdio-default", "http-upper"]
    assert MCPCallConfigFile.from_wire(encoded).to_wire() == encoded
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
    assert local.args[0] == "--serve"
    assert remote.headers["X-Team"] == "a"


def test_mcp_call_config_servers_carries_identity_and_environment(monkeypatch: pytest.MonkeyPatch) -> None:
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
            file_refs=[MCPFileRef(path="bin/files-mcp")],
        ),
    ]
    got = mcp_call_config_servers(servers)
    assert len(got) == 2
    gh, files = got
    assert gh.name == "GitHub"
    assert gh.market_id == "market-github"
    assert gh.cwd == "srv"
    assert gh.environment == {"PLAIN": "value", "TOKEN": "Bearer tok-123"}
    assert gh.aliases[:3] == ["mcp-github-1", "market-github", "GitHub"]
    assert files.cwd == ".agentflow/mcp/filesserver/data"
    assert files.environment == {}


def test_mock_gate_decision_and_result_details() -> None:
    agent = AgentDefinition(prompt="demo [[mock:gate=rework,pass]]")
    assert mock_gate_decision(agent, ".agentflow/gate-results/review/attempt-1.json") == "rework"
    assert mock_gate_decision(agent, ".agentflow/gate-results/review/attempt-2.json") == "pass"
    assert mock_gate_decision(agent, ".agentflow/gate-results/review/attempt-3.json") == "pass"

    detailed = AgentDefinition(
        prompt=(
            "[[mock:gate=human]]\n"
            "[[mock:reason=自动化证据无法覆盖业务例外]]\n"
            "[[mock:action=请产品负责人确认是否接受该例外]]\n"
            "[[mock:summary=核心路径通过，例外策略待确认]]\n"
            "[[mock:finding=warning|退款策略存在歧义|需求文档未定义超过 30 天退款的处理方式]]"
        )
    )
    result = mock_gate_result(detailed, ".agentflow/gate-results/review/attempt-1.json")
    assert result.decision == "human"
    assert result.action_required == "请产品负责人确认是否接受该例外"
    assert len(result.findings) == 1
    assert result.findings[0].severity == "warning"
    assert "30 天" in result.findings[0].evidence


def test_materialize_gate_mcp_selects_platform_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pattern = str(tmp_path / "agentflow-gate-mcp-{os}-{arch}")
    host = expand_platform_path(pattern, "linux", "amd64")
    linux = expand_platform_path(pattern, "linux", "amd64")
    assert host == linux
    Path(linux).write_bytes(b"linux-binary")
    monkeypatch.setenv("AGENTFLOW_GATE_MCP_BINARY", pattern)
    config_root = tmp_path / "config"
    config_root.mkdir()
    server = materialize_gate_mcp(str(tmp_path), str(config_root), ".agentflow/config/reviewer/gate-mcp", "result.json", "docker")
    assert server.id == "agentflow-gate"
    assert server.environment["AGENTFLOW_GATE_RESULT_PATH"] == "result.json"
    assert (config_root / "gate-mcp").read_bytes() == b"linux-binary"
    assert server.command == ".agentflow/config/reviewer/gate-mcp"
    assert go_quote("a b") == '"a b"'


def test_resolve_gate_mcp_binary_rejects_unsupported_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLOW_GATE_MCP_BINARY", raising=False)
    with pytest.raises(ValueError, match="unsupported gate MCP operating system"):
        resolve_gate_mcp_binary("windows", "amd64")
    with pytest.raises(ValueError, match="unsupported gate MCP architecture"):
        resolve_gate_mcp_binary("linux", "386")


FAKE_STDIO_MCP_SERVER = """
import json
import sys

for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:
        continue
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "serverInfo": {"name": "fake", "version": "1"},
        }
        response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    elif method == "tools/list":
        tools = [{"name": "echo"}, {"name": "fail"}, {"name": "   "}]
        response = {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"tools": tools},
        }
    elif method == "tools/call":
        name = message["params"]["name"]
        if name == "echo":
            result = {
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "text", "text": "world"},
                ]
            }
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        elif name == "fail":
            result = {"content": [{"type": "text", "text": "boom"}], "isError": True}
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        else:
            error = {"code": -32601, "message": "no such tool"}
            response = {"jsonrpc": "2.0", "id": request_id, "error": error}
    else:
        response = {"jsonrpc": "2.0", "id": request_id, "result": {}}
    print(json.dumps(response), flush=True)
"""


def _fake_stdio_server(tmp_path: Path) -> MCPCallServer:
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_STDIO_MCP_SERVER, encoding="utf-8")
    return MCPCallServer(
        id="fake",
        name="Fake",
        command=sys.executable,
        args=["-u", str(script)],
        transport="stdio",
    )


async def test_mcp_call_stdio_tools_and_calls(tmp_path: Path) -> None:
    server = _fake_stdio_server(tmp_path)
    assert await stdio_mcp_tools(server) == ["echo", "fail"]
    assert await stdio_mcp_call(server, "echo", {"value": 1}) == "hello\nworld"
    with pytest.raises(ValueError, match="mcp tool fail: boom"):
        await stdio_mcp_call(server, "fail", {})
    with pytest.raises(ValueError, match=r"mcp error \[-32601\]: no such tool"):
        await run_stdio_mcp(server, "tools/call", {"name": "missing", "arguments": {}})


async def test_mcp_call_stdio_initialize_failure() -> None:
    server = MCPCallServer(
        id="dead",
        name="Dead",
        command=sys.executable,
        args=["-c", "import sys; sys.stderr.write('missing backend'); raise SystemExit(2)"],
        transport="stdio",
    )
    with pytest.raises(ValueError, match="mcp init: stdio MCP exited before response: missing backend"):
        await run_stdio_mcp(server, "tools/list", {})


async def test_prepare_mcp_call_writes_config_and_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.runtime import mcp_call as mcp_call_module

    monkeypatch.setattr(mcp_call_module, "_os_executable", lambda: sys.executable)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sandbox = SimpleNamespace(driver=lambda: "local")
    server = MCPServerDefinition(
        id="srv", name="Srv", transport="http", url="https://mcp.example/mcp"
    )
    env = await prepare_mcp_call(None, sandbox, str(workspace), [server])
    runtime = workspace / ".agentflow" / "runtime"
    config_path = runtime / "mcp-servers.json"
    wrapper_path = runtime / "bin" / "agentflow"
    assert env["AGENTFLOW_MCP_CONFIG"] == str(config_path)
    assert env["AGENTFLOW_BIN"] == str(wrapper_path)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["servers"][0]["id"] == "srv"
    assert config["servers"][0]["url"] == "https://mcp.example/mcp"
    assert (runtime / "bin" / "agentflow-helper").exists()
    assert "agentflow-helper" in wrapper_path.read_text(encoding="utf-8")

    monkeypatch.setenv("AGENTFLOW_MCP_CONFIG", str(config_path))
    loaded = load_mcp_call_config()
    assert [s.id for s in loaded.servers] == ["srv"]
    monkeypatch.delenv("AGENTFLOW_MCP_CONFIG")
    with pytest.raises(ValueError, match="未注入 MCP"):
        load_mcp_call_config()


def test_bind_mcp_call_argv_variants() -> None:
    local = SimpleNamespace(driver=lambda: "local")
    argv = ["sh", "-c", "echo hi"]
    bound = bind_mcp_call_argv(local, argv)
    assert bound is not argv
    assert bound[0] == "sh" and bound[1] == "-c"
    assert "AGENTFLOW_BIN" in bound[2]
    assert bind_mcp_call_argv(local, ["python", "x.py"]) == ["python", "x.py"]
    assert bind_mcp_call_argv(SimpleNamespace(driver=lambda: "docker"), argv) == argv
    isolated = SimpleNamespace(driver=lambda: "seatbelt")
    wrapped = bind_mcp_call_argv(isolated, ["python", "x.py"])
    assert wrapped[:3] == ["sh", "-c", wrapped[2]]
    assert wrapped[3:] == ["python", "x.py"]
    assert "AGENTFLOW_BIN" in wrapped[2]


def test_write_mock_gate_result_json_shape(tmp_path: Path) -> None:
    from hhcortex.runtime.gate_mcp import write_mock_gate_result

    agent = AgentDefinition(prompt="[[mock:gate=rework]][[mock:reason=failure]]")
    write_mock_gate_result(str(tmp_path), ".agentflow/gate-results/review/attempt-1.json", agent)
    raw = (tmp_path / ".agentflow" / "gate-results" / "review" / "attempt-1.json").read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["decision"] == "rework"
    assert data["reason"] == "failure"