"""Runtime MCP provisioning, gate MCP, Codex MCP args, and stdio RPC tests.

Overlaps kept alongside the existing tests:

- ``test_mock_gate_decision_supports_attempt_sequence`` and
  ``test_mock_gate_result_supports_realistic_details`` overlap
  ``test_runtime_conv_mcp.py::test_mock_gate_decision_and_result_details``.
- ``test_materialize_gate_mcp_selects_linux_for_docker`` extends the docker
  branch covered by
  ``test_runtime_conv_mcp.py::test_materialize_gate_mcp_selects_platform_artifact``
  by using a distinct simulated host artifact under monkeypatched
  ``gate_mcp._go_os/_go_arch``.
- The provisioning helpers overlap
  ``test_runtime_conv_conversation.py::test_mcp_runtime_helpers_and_hash`` and
  ``test_without_unprovisionable_mcp_local_only``; these tests add asset
  materialization, install environment/launcher, local-driver rejection, unsafe
  runtime id, and process-driver gating.
- The stdio RPC tests overlap the stdio call tests in
  ``test_runtime_conv_mcp.py`` but add unrelated-line skipping, RPC error,
  exit stderr, timeout, and one-line RPC framing coverage.

Platform/implementation adaptations:

- On Windows the shell-backed stdio MCP server is replaced by a Python JSON-RPC server spawned with ``sys.executable``; the test monkeypatches ``mcp_call._os_executable`` so helper installation copies a real executable.
- Gate materialization tests monkeypatch ``gate_mcp._go_os/_go_arch`` and use a fixture artifact pattern, then drive the JSON-RPC server through the Python ``gatemcp.run_cli`` entry point instead of executing the copied extensionless fixture. POSIX executable-mode assertions are skipped on Windows.
- The real seatbelt/bwrap provisioning smoke test is opt-in via ``AGENTFLOW_SANDBOX_SMOKE=1`` and skipped on Windows.
- ``PATH`` assertions use host joining/separator semantics; the launcher and install command still assert the managed prefix path entries.
- ``without_unprovisionable_mcp`` filters the bundle in place and returns the same bundle, so local and isolated assertions use fresh bundles.
- The remote Codex native driver test keeps the host-branch check; the darwin-only Seatbelt rewrite is not exercised on Windows hosts.

Gaps relative to package-level helpers:

- The stdio RPC helpers stay inline in ``run_stdio_mcp``; behavior is verified through the public function instead. The direct context-cancellation preference is adapted to the timeout path (``context deadline exceeded``), and a non-serializable RPC value surfaces as ``TypeError``. ``_go_json_dumps`` emits dict insertion order; the RPC protocol asserts JSON semantics and one-line framing rather than sorted map-key byte order.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import sys
import time
from pathlib import Path

import pytest

from hhcortex import gatemcp
from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentDefinition,
    ExecutorDefinition,
    MCPFileRef,
    MCPServerDefinition,
)
from hhcortex.runtime import gate_mcp
from hhcortex.runtime import mcp_call as mcp_call_module
from hhcortex.runtime.agent_cli import workspace_agent_cli_home
from hhcortex.runtime.core import CommandSpec, InvocationOptions, SandboxRequirements
from hhcortex.runtime.gate_mcp import (
    _build_artifact_fresh,
    expand_platform_path,
    materialize_gate_mcp,
    mock_gate_decision,
    mock_gate_result,
)
from hhcortex.runtime.materialize import materialize_invocation
from hhcortex.runtime.mcp_call import (
    MCPCallServer,
    mcp_call_main,
    run_stdio_mcp,
    script_mcp_environment,
)
from hhcortex.runtime.mcp_provision import (
    mcp_runtime_working_directory,
    prepare_mcp_servers_for_driver,
    provision_mcp_assets,
    without_unprovisionable_mcp,
)
from hhcortex.runtime.provider_agentcli import agent_cli_private_home_key
from hhcortex.runtime.provider_codex import codex_config_args, codex_mcp_server_args
from hhcortex.runtime.runner import ExecutorRunner, RemoteInvocation
from hhcortex.runtime.sandbox_local import LocalSandbox

WIN32 = os.name == "nt"


def _write_gate_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: bytes = b"fixture-binary"
) -> str:
    pattern = str(tmp_path / "agentflow-gate-mcp-{os}-{arch}")
    artifact = Path(expand_platform_path(pattern, "linux", "amd64"))
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_bytes(data)
    monkeypatch.setenv("AGENTFLOW_GATE_MCP_BINARY", pattern)
    monkeypatch.setattr(gate_mcp, "_go_os", lambda: "linux")
    monkeypatch.setattr(gate_mcp, "_go_arch", lambda: "amd64")
    return pattern


# --- Stdio MCP ---


STDIO_ECHO_MCP_SERVER = """
import json
import sys

for line in sys.stdin:
    message = json.loads(line)
    request_id = message.get("id")
    if request_id is None:
        continue
    method = message.get("method")
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "serverInfo": {"name": "test", "version": "1"},
        }
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "stdio-ok"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}), flush=True)
"""


async def test_script_mcp_environment_includes_stdio_and_calls_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that the MCP environment includes stdio servers and calls a tool.

    Windows has no POSIX ``sh``, so the same JSON-RPC server is written as a
    Python script and launched through ``sys.executable``.
    """
    monkeypatch.setattr(mcp_call_module, "_os_executable", lambda: sys.executable)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = tmp_path / "stdio_server.py"
    script.write_text(STDIO_ECHO_MCP_SERVER, encoding="utf-8")
    servers = [
        MCPServerDefinition(
            id="local",
            name="Local",
            transport="stdio",
            command=sys.executable,
            args=["-u", str(script)],
            timeout_sec=5,
        )
    ]
    sandbox = LocalSandbox(id="run-1", workspace=str(workspace))
    env = await script_mcp_environment(None, sandbox, str(workspace), servers)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    stdout, stderr = io.StringIO(), io.StringIO()
    code = await mcp_call_main(["call", "local", "ping", "{}"], stdout=stdout, stderr=stderr)
    assert code == 0, stderr.getvalue()
    assert stderr.getvalue() == ""
    assert stdout.getvalue().strip() == "stdio-ok"


class _ProvisionSandbox:
    """Fake process-isolated sandbox used by the test."""

    def __init__(self, workspace: str) -> None:
        self._workspace = workspace
        self.commands = 0
        self.last: dict | None = None

    def id(self) -> str:
        return "run-1"

    @property
    def workspace(self) -> str:
        return self._workspace

    def driver(self) -> str:
        return "bwrap"

    async def exec(self, ctx: object, spec: dict, sink: object = None) -> tuple[str, None]:
        del ctx, sink
        self.commands += 1
        self.last = spec
        argv = spec.get("argv") if isinstance(spec, dict) else getattr(spec, "argv", [])
        if len(argv) < 3 or "npm ci" not in argv[2]:
            raise OSError("invalid install command")
        return "", None


async def test_provision_mcp_assets_materializes_files_and_runs_install_in_sandbox(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = _ProvisionSandbox(str(workspace))
    server = MCPServerDefinition(
        id="node-mcp",
        name="Node MCP",
        transport="stdio",
        command="node",
        install_script="npm ci",
        path_entries=["tools/bin"],
        file_refs=[MCPFileRef(path="src/server.js", mode=0o644, size=2)],
    )
    assets = AgentAssetBundle(
        mcp_servers=[server],
        mcp_files={"node-mcp": {"src/server.js": b"ok"}},
    )
    await provision_mcp_assets(None, sandbox, str(workspace), assets, None)
    materialized = workspace / ".agentflow" / "mcp" / "node-mcp" / "src" / "server.js"
    assert materialized.read_bytes() == b"ok"
    assert sandbox.commands == 1
    assert sandbox.last is not None

    runtime_root = os.path.join(str(workspace), ".agentflow", "mcp-runtime", "node-mcp")
    launcher = Path(runtime_root, "launch").read_text(encoding="utf-8")
    for want in (
        'export HOME="$PREFIX/home"',
        'NPM_CONFIG_PREFIX="$PREFIX"',
        "PIP_USER=1",
        os.path.join(runtime_root, "tools", "bin"),
        os.path.join(runtime_root, "cargo", "bin"),
        os.path.join(runtime_root, "home", ".local", "bin"),
        os.path.join(
            str(workspace), ".agentflow", "mcp", "node-mcp", "node_modules", ".bin"
        ),
        "cd \"$WORKSPACE\"/'.agentflow/mcp/node-mcp'",
        "exec 'node'",
    ):
        assert want in launcher, (want, launcher)

    env = sandbox.last["environment"]
    assert env["PREFIX"] == runtime_root
    assert env["HOME"] == os.path.join(runtime_root, "home")
    assert env["NPM_CONFIG_PREFIX"] == runtime_root
    assert env["PIP_USER"] == "1"
    command = sandbox.last["argv"][2]
    for want in (
        os.path.join(runtime_root, "bin"),
        os.path.join(runtime_root, "cargo", "bin"),
        os.path.join(runtime_root, "tools", "bin"),
    ):
        assert want in command, (want, command)


def test_mcp_runtime_working_directory_treats_uploaded_cwd_as_source_relative() -> None:
    server = MCPServerDefinition(
        id="replace-batch",
        working_directory="packages/mcp",
        file_refs=[MCPFileRef(path="packages/mcp/server.py")],
    )
    assert mcp_runtime_working_directory(server) == ".agentflow/mcp/replace-batch/packages/mcp"
    server.file_refs = []
    assert mcp_runtime_working_directory(server) == "packages/mcp"


def test_managed_mcp_runtime_only_applies_to_process_sandboxes() -> None:
    server = MCPServerDefinition(
        id="replace-batch",
        transport="stdio",
        command="python3",
        args=["server.py"],
        file_refs=[MCPFileRef(path="server.py")],
    )
    for driver in ("seatbelt", "bwrap"):
        prepared = prepare_mcp_servers_for_driver([server], driver)[0]
        assert prepared.command == ".agentflow/mcp-runtime/replace-batch/launch"
        assert prepared.args == []
        assert prepared.working_directory == ""
        assert prepared.file_refs == []
    for driver in ("local", "docker", "runner"):
        prepared = prepare_mcp_servers_for_driver([server], driver)[0]
        assert prepared.command == "python3"
        assert len(prepared.args) == 1
        assert len(prepared.file_refs) == 1


@pytest.mark.skipif(
    WIN32,
    reason="seatbelt/bwrap process sandbox is unavailable on win32",
)
async def test_managed_mcp_runtime_installs_and_launches_in_available_process_sandbox(
    tmp_path: Path,
) -> None:
    if os.environ.get("AGENTFLOW_SANDBOX_SMOKE") != "1":
        pytest.skip("set AGENTFLOW_SANDBOX_SMOKE=1 on a host that permits seatbelt/bwrap")
    from hhcortex.domain.models import SandboxProfile
    from hhcortex.runtime.sandbox_process import create_bwrap, create_seatbelt

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if sys.platform == "darwin":
        sb, err = create_seatbelt(
            "mcp-prefix",
            str(workspace),
            SandboxProfile(driver="seatbelt"),
            SandboxRequirements(),
        )
    elif os.name == "posix":
        sb, err = create_bwrap(
            "mcp-prefix",
            str(workspace),
            SandboxProfile(driver="bwrap"),
            SandboxRequirements(),
        )
    else:
        pytest.skip("seatbelt/bwrap unavailable on this OS")
    if err is not None or sb is None:
        pytest.skip(f"process sandbox unavailable: {err}")
    server = MCPServerDefinition(
        id="prefix-probe",
        name="Prefix Probe",
        transport="stdio",
        command="zg",
        install_script=(
            'mkdir -p "$CARGO_HOME/bin"\n'
            'cat > "$CARGO_HOME/bin/zg" <<\'EOF\'\n'
            "#!/bin/sh\n"
            'printf \'%s|%s|%s\' "$PREFIX" "$HOME" "$PWD"\n'
            "EOF\n"
            'chmod +x "$CARGO_HOME/bin/zg"'
        ),
    )
    assets = AgentAssetBundle(mcp_servers=[server])
    await provision_mcp_assets(None, sb, str(workspace), assets, lambda event: None)
    prepared = prepare_mcp_servers_for_driver(
        [server], sb.driver() if callable(getattr(sb, "driver", None)) else sb.driver
    )[0]
    out, exec_err = await sb.exec(None, CommandSpec(argv=[prepared.command]), None)
    assert exec_err is None, exec_err
    resolved_workspace = os.path.realpath(str(workspace))
    prefix = os.path.join(resolved_workspace, ".agentflow", "mcp-runtime", "prefix-probe")
    want = "|".join((prefix, os.path.join(prefix, "home"), resolved_workspace))
    assert out.strip() == want


async def test_provision_mcp_install_rejects_local_driver(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = LocalSandbox(id="run", workspace=str(workspace))
    assets = AgentAssetBundle(
        mcp_servers=[
            MCPServerDefinition(
                id="unsafe",
                name="Unsafe",
                transport="stdio",
                command="x",
                install_script="touch host",
            )
        ]
    )
    with pytest.raises(ValueError, match="隔离沙箱"):
        await provision_mcp_assets(None, sandbox, str(workspace), assets, None)


async def test_without_unprovisionable_mcp_keeps_local_workspace_usable(tmp_path: Path) -> None:
    """Verify that an unprovisionable MCP bundle keeps a local workspace usable.

    Python's helper mutates the asset bundle in place, so the local and
    isolated checks construct independent bundles.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def servers() -> list[MCPServerDefinition]:
        return [
            MCPServerDefinition(
                id="needs-install",
                name="Zvec-Grep",
                transport="stdio",
                command="zg",
                install_script="npm install -g x",
            ),
            MCPServerDefinition(id="plain", name="Plain", transport="stdio", command="plain"),
            MCPServerDefinition(
                id="remote",
                name="Remote",
                transport="http",
                url="https://example.com/mcp",
                install_script="ignored",
            ),
        ]

    local = LocalSandbox(id="run", workspace=str(workspace))
    kept, skipped = without_unprovisionable_mcp(
        local, AgentAssetBundle(mcp_servers=servers())
    )
    assert skipped == ["Zvec-Grep"]
    assert [server.id for server in kept.mcp_servers] == ["plain", "remote"]
    await provision_mcp_assets(None, local, str(workspace), kept, None)

    isolated = _ProvisionSandbox(str(workspace))
    isolated_assets, isolated_skipped = without_unprovisionable_mcp(
        isolated, AgentAssetBundle(mcp_servers=servers())
    )
    assert isolated_skipped == []
    assert len(isolated_assets.mcp_servers) == 3


async def test_provision_mcp_rejects_unsafe_runtime_id(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assets = AgentAssetBundle(
        mcp_servers=[
            MCPServerDefinition(
                id="!!!",
                name="Unsafe",
                transport="stdio",
                command="x",
                file_refs=[MCPFileRef(path="server.js", size=1)],
            )
        ]
    )
    with pytest.raises(ValueError, match="runtime path"):
        await provision_mcp_assets(
            None, _ProvisionSandbox(str(workspace)), str(workspace), assets, None
        )


# --- Gate MCP ---


def test_gate_mcp_submit_writes_structured_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that gate MCP submit writes a structured result.

    Windows cannot execute the extensionless copied gate helper, so the test
    runs the Python ``gatemcp.run_cli`` process entry in-process with the same
    stdin/stdout protocol and result-path environment contract.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_root = workspace / ".agentflow" / "config" / "reviewer"
    config_root.mkdir(parents=True)
    result_path = ".agentflow/gate-results/review/attempt-1.json"
    _write_gate_fixture(tmp_path, monkeypatch)
    server = materialize_gate_mcp(
        str(workspace),
        str(config_root),
        ".agentflow/config/reviewer/gate-mcp",
        result_path,
        "local",
    )
    assert server.id == "agentflow-gate"
    assert Path(config_root, "gate-mcp").read_bytes() == b"fixture-binary"

    input_lines = [
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}',
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}',
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"submit_gate_result","arguments":{"decision":"human","reason":"ambiguous evidence"}}}',
        '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"submit_gate_result","arguments":{"decision":"rework","reason":"blocking test failure","actionRequired":"fix the failed case","findings":[{"title":"case failed","evidence":"go test ./..."}]}}}',
    ]
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(input_lines) + "\n"))
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setenv("AGENTFLOW_GATE_RESULT_PATH", result_path)
    monkeypatch.chdir(workspace)
    code = gatemcp.run_cli()
    assert code == 0, stderr.getvalue()
    output = stdout.getvalue()
    assert "submit_gate_result" in output
    assert "actionRequired is required" in output
    assert "Gate result submitted" in output

    result = json.loads((workspace / result_path).read_text(encoding="utf-8"))
    assert result["decision"] == "rework"
    assert result["reason"] == "blocking test failure"
    assert result["actionRequired"] == "fix the failed case"
    assert len(result["findings"]) == 1


async def test_materialize_invocation_injects_gate_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_gate_fixture(tmp_path, monkeypatch)
    compiled = await materialize_invocation(
        str(workspace),
        "invoke-gate",
        ExecutorDefinition(kind="codebuddy"),
        AgentDefinition(id="reviewer", name="Reviewer"),
        AgentAssetBundle(),
        InvocationOptions(gate_result_path=".agentflow/gate-results/review/attempt-1.json"),
    )
    raw = Path(workspace, compiled.agent_root, "mcp.json").read_text(encoding="utf-8")
    for want in ("agentflow-gate", "gate-mcp", "AGENTFLOW_GATE_RESULT_PATH", "attempt-1.json"):
        assert want in raw, (want, raw)
    config = json.loads(raw)
    gate_entry = config["mcpServers"]["agentflow-gate"]
    assert "args" not in gate_entry
    helper = workspace / ".agentflow" / "config" / "reviewer" / "gate-mcp"
    info = helper.stat()
    assert info.st_size > 0
    if not WIN32:
        assert info.st_mode & 0o111


async def test_materialize_cursor_gate_mcp_hint_matches_its_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_gate_fixture(tmp_path, monkeypatch)
    options = InvocationOptions(
        gate_result_path=".agentflow/gate-results/review/attempt-1.json"
    )
    agent = AgentDefinition(id="reviewer", name="Reviewer")
    compiled = await materialize_invocation(
        str(workspace),
        "invoke-cursor",
        ExecutorDefinition(kind="cursor"),
        agent,
        AgentAssetBundle(),
        options,
    )
    home = workspace_agent_cli_home(
        str(workspace), agent_cli_private_home_key("cursor", agent.id)
    ).path()
    raw = Path(home, ".cursor", "mcp.json").read_text(encoding="utf-8")
    assert "agentflow-gate" in raw
    assert "attempt-1.json" in raw

    system = compiled.system_prompt
    assert "已写入 `--mcp-config" not in system
    for want in (
        "$HOME/.cursor/mcp.json",
        "agentflow-gate-submit_gate_result",
        "不要根据进程命令行有没有 `--mcp-config`",
    ):
        assert want in system, (want, system)

    claude_workspace = tmp_path / "claude-workspace"
    claude_workspace.mkdir()
    await materialize_invocation(
        str(claude_workspace),
        "invoke-claude",
        ExecutorDefinition(kind="claude-code"),
        agent,
        AgentAssetBundle(),
        options,
    )
    claude_prompt = Path(
        claude_workspace, ".agentflow", "config", agent.id, "agent-system.md"
    ).read_text(encoding="utf-8")
    assert "已写入 `--mcp-config .agentflow/config/<agent>/mcp.json`" in claude_prompt


def test_mock_gate_decision_supports_attempt_sequence() -> None:
    agent = AgentDefinition(prompt="demo [[mock:gate=rework,pass]]")
    assert mock_gate_decision(agent, ".agentflow/gate-results/review/attempt-1.json") == "rework"
    assert mock_gate_decision(agent, ".agentflow/gate-results/review/attempt-2.json") == "pass"
    assert mock_gate_decision(agent, ".agentflow/gate-results/review/attempt-3.json") == "pass"


def test_mock_gate_result_supports_realistic_details() -> None:
    agent = AgentDefinition(
        prompt="\n".join(
            [
                "[[mock:gate=human]]",
                "[[mock:reason=自动化证据无法覆盖业务例外]]",
                "[[mock:action=请产品负责人确认是否接受该例外]]",
                "[[mock:summary=核心路径通过，例外策略待确认]]",
                "[[mock:finding=warning|退款策略存在歧义|需求文档未定义超过 30 天退款的处理方式]]",
            ]
        )
    )
    result = mock_gate_result(agent, ".agentflow/gate-results/review/attempt-1.json")
    assert result.decision == "human"
    assert result.action_required == "请产品负责人确认是否接受该例外"
    assert len(result.findings) == 1
    assert result.findings[0].severity == "warning"
    assert "30 天" in result.findings[0].evidence


def test_materialize_gate_mcp_selects_linux_for_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pattern = str(tmp_path / "agentflow-gate-mcp-{os}-{arch}")
    host_os = gate_mcp._go_os()
    if host_os == "linux":
        host_os = "darwin"
    arch = "amd64"
    host = Path(expand_platform_path(pattern, host_os, arch))
    linux = Path(expand_platform_path(pattern, "linux", arch))
    assert host != linux
    host.write_bytes(b"host")
    linux.write_bytes(b"linux")
    monkeypatch.setattr(gate_mcp, "_go_os", lambda: host_os)
    monkeypatch.setattr(gate_mcp, "_go_arch", lambda: arch)
    monkeypatch.setenv("AGENTFLOW_GATE_MCP_BINARY", pattern)
    config_root = tmp_path / "config"
    config_root.mkdir()
    _ = materialize_gate_mcp(
        str(tmp_path),
        str(config_root),
        ".agentflow/config/reviewer/gate-mcp",
        "result.json",
        "docker",
    )
    assert Path(config_root, "gate-mcp").read_bytes() == b"linux"


def test_gate_mcp_freshness_ignores_dependency_and_hidden_trees(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    cache = tmp_path / "gate-mcp"
    now = time.time()
    old = now - 3600

    def write(rel: str, at: float) -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"package x\n")
        os.utime(path, (at, at))

    write("go.mod", old)
    write("cmd/agentflow-gate-mcp/main.go", old)
    cache.write_bytes(b"binary")
    write("chatbot/node_modules/pkg/x.go", now + 60)
    write(".local/scratch/x.go", now + 60)
    assert _build_artifact_fresh(str(cache), str(root))
    write("internal/x/x.go", now + 60)
    assert not _build_artifact_fresh(str(cache), str(root))


# --- Codex MCP server arguments ---


def test_codex_mcp_server_args_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_USERNAME", "")
    header_env: dict[str, str] = {}
    got = codex_mcp_server_args(
        MCPServerDefinition(
            id="docs", transport="http", url="https://mcp.example/x", timeout_sec=30
        ),
        header_env,
    )
    assert got == [
        "-c",
        'mcp_servers.docs.url="https://mcp.example/x"',
        "-c",
        "mcp_servers.docs.tool_timeout_sec=30.0",
    ]
    assert header_env == {}


def test_codex_mcp_server_args_stdio() -> None:
    got = codex_mcp_server_args(
        MCPServerDefinition(
            id="fs",
            transport="stdio",
            command="node",
            args=["server.js", "--root", "a b"],
            working_directory="tools/./fs",
            environment={"ZED": "1", "ALPHA": 'say "hi"'},
        ),
        {},
    )
    assert got == [
        "-c",
        'mcp_servers.fs.command="node"',
        "-c",
        'mcp_servers.fs.cwd="tools/fs"',
        "-c",
        'mcp_servers.fs.args=["server.js","--root","a b"]',
        "-c",
        r'mcp_servers.fs.env={ ALPHA = "say \"hi\"", ZED = "1" }',
    ]


def test_codex_mcp_server_args_minimal_stdio() -> None:
    got = codex_mcp_server_args(MCPServerDefinition(id="bare", command="bin"), {})
    assert got == ["-c", 'mcp_servers.bare.command="bin"']


def test_codex_config_args_binds_headers_per_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HHCORTEX_TEST_MCP_TOKEN", "test-platform-token")
    monkeypatch.setenv("AGENTFLOW_MCP_USERNAME", "test-user")
    servers = [
        MCPServerDefinition(
            id="agentflow-platform",
            transport="http",
            url="https://platform.example/mcp",
            headers={"Authorization": "Bearer ${secret:HHCORTEX_TEST_MCP_TOKEN}"},
        ),
        MCPServerDefinition(
            id="docs",
            transport="http",
            url="https://mcp.example/x",
            headers={"X.Api-Key": 'key="with spaces"', "x-username": "custom-user"},
        ),
        MCPServerDefinition(id="fs", command="node", args=["s.js"], timeout_sec=5),
    ]
    got, header_env = codex_config_args("hi", [], servers)
    assert got == [
        "-c",
        'developer_instructions="hi"',
        "-c",
        'shell_environment_policy.inherit="core"',
        "-c",
        'mcp_servers.agentflow-platform.url="https://platform.example/mcp"',
        "-c",
        'mcp_servers.agentflow-platform.env_http_headers={ "Authorization" = "AGENTFLOW_CODEX_MCP_HEADER_1", "X-Username" = "AGENTFLOW_CODEX_MCP_HEADER_2" }',
        "-c",
        'mcp_servers.docs.url="https://mcp.example/x"',
        "-c",
        'mcp_servers.docs.env_http_headers={ "X.Api-Key" = "AGENTFLOW_CODEX_MCP_HEADER_3", "x-username" = "AGENTFLOW_CODEX_MCP_HEADER_4" }',
        "-c",
        'mcp_servers.fs.command="node"',
        "-c",
        'mcp_servers.fs.args=["s.js"]',
        "-c",
        "mcp_servers.fs.tool_timeout_sec=5.0",
    ]
    assert header_env == {
        "AGENTFLOW_CODEX_MCP_HEADER_1": "Bearer test-platform-token",
        "AGENTFLOW_CODEX_MCP_HEADER_2": "test-user",
        "AGENTFLOW_CODEX_MCP_HEADER_3": 'key="with spaces"',
        "AGENTFLOW_CODEX_MCP_HEADER_4": "custom-user",
    }


def test_codex_config_args_keeps_headers_with_their_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_USERNAME", "")
    servers = [
        MCPServerDefinition(
            id="my_docs",
            transport="http",
            url="https://private.example/mcp",
            headers={"Authorization": "Bearer private-token"},
        ),
        MCPServerDefinition(
            id="mydocs", transport="http", url="https://public.example/mcp"
        ),
    ]
    args, header_env = codex_config_args("hi", [], servers)
    config = "\n".join(args)
    assert header_env == {}
    assert "env_http_headers" not in config
    assert "private.example" not in config
    assert 'mcp_servers.mydocs.url="https://public.example/mcp"' in config


async def test_codex_approves_only_injected_gate_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_gate_fixture(tmp_path, monkeypatch)
    gate_approval = (
        'mcp_servers.agentflow-gate.tools.submit_gate_result.approval_mode="approve"'
    )
    assets = AgentAssetBundle(
        mcp_servers=[
            MCPServerDefinition(id="github", command="github-mcp"),
            MCPServerDefinition(id="agentflow-gate", command="role-defined-gate"),
        ]
    )
    for name, gate_path, want_gate in (
        ("gate-injected", ".agentflow/gate-results/review/attempt-1.json", True),
        ("no-gate", "", False),
    ):
        workspace = tmp_path / name
        workspace.mkdir()
        compiled = await materialize_invocation(
            str(workspace),
            "invoke-gate",
            ExecutorDefinition(kind="codex"),
            AgentDefinition(id="reviewer", name="Reviewer"),
            assets,
            InvocationOptions(gate_result_path=gate_path),
        )
        config = "\n".join(compiled.args)
        assert "default_tools_approval_mode" not in config
        assert "mcp_servers.github.tools." not in config
        assert config.count("approval_mode=") == (1 if want_gate else 0), config
        assert (gate_approval in config) is want_gate


def test_codex_config_args_sends_blank_headers_statically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_USERNAME", "")
    servers = [
        MCPServerDefinition(
            id="docs",
            transport="http",
            url="https://mcp.example/x",
            headers={"Authorization": "Bearer token", "X-Empty": "", "X-Space": " "},
        )
    ]
    args, header_env = codex_config_args("", [], servers)
    config = "\n".join(args)
    assert (
        'mcp_servers.docs.http_headers={ "X-Empty" = "", "X-Space" = " " }'
        in config
    ), args
    assert (
        'mcp_servers.docs.env_http_headers={ "Authorization" = "AGENTFLOW_CODEX_MCP_HEADER_1" }'
        in config
    ), args
    assert header_env == {"AGENTFLOW_CODEX_MCP_HEADER_1": "Bearer token"}


# --- Remote Codex native driver ---


async def test_prepare_remote_codex_native_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify preparation of a remote Codex native driver.

    Python switches native Codex to Seatbelt only on ``sys.platform ==
    "darwin"``; on Windows and other hosts it retains the raw ``--sandbox
    workspace-write`` argv without a Codex SOP app-server wrapper.
    """
    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    executor = ExecutorDefinition(
        kind="codex",
        binary="codex",
        args=["exec", "--json", "--sandbox", "workspace-write"],
    )
    prepared = await ExecutorRunner().prepare_remote(
        str(workspace),
        RemoteInvocation(
            invocation_id="native-codex",
            executor=executor,
            driver="native",
            agent=AgentDefinition(id="agent", name="Agent"),
            prompt="test",
        ),
    )
    assert not prepared.builtin
    assert prepared.command is not None
    argv = list(prepared.command.argv)
    if sys.platform == "darwin":
        assert prepared.command.codex_sop is not None
        assert argv[1] == "app-server"
    else:
        assert prepared.command.codex_sop is None
        pairs = list(itertools.pairwise(argv))
        assert ("--sandbox", "workspace-write") in pairs, argv


# --- Stdio MCP RPC ---


def _write_rpc_script(tmp_path: Path, source: str, name: str = "rpc_server.py") -> Path:
    script = tmp_path / name
    script.write_text(source, encoding="utf-8")
    return script


def _script_rpc_server(
    script: Path,
    *,
    timeout_sec: int = 5,
    environment: dict[str, str] | None = None,
) -> MCPCallServer:
    return MCPCallServer(
        id="fake",
        name="Fake",
        command=sys.executable,
        args=["-u", str(script)],
        transport="stdio",
        timeout_sec=timeout_sec,
        environment=dict(environment or {}),
    )


async def test_read_stdio_rpc_result_skips_unrelated_lines(tmp_path: Path) -> None:
    script = _write_rpc_script(
        tmp_path,
        """
import json
import sys

for line in sys.stdin:
    message = json.loads(line)
    request_id = message.get("id")
    if request_id == 1:
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"protocolVersion": "2024-11-05"},
        }), flush=True)
    elif request_id == 2:
        print("not json", flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {},
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"stale": True},
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"ok": True},
        }), flush=True)
""",
    )
    server = _script_rpc_server(script)
    raw = await run_stdio_mcp(server, "tools/list", {})
    assert raw == b'{"ok":true}'


async def test_read_stdio_rpc_result_returns_rpc_error(tmp_path: Path) -> None:
    script = _write_rpc_script(
        tmp_path,
        """
import json
import sys

for line in sys.stdin:
    message = json.loads(line)
    request_id = message.get("id")
    if request_id == 1:
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"protocolVersion": "2024-11-05"},
        }), flush=True)
    elif request_id == 2:
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "error": {"code": -32601, "message": "method not found"},
        }), flush=True)
""",
    )
    server = _script_rpc_server(script)
    with pytest.raises(ValueError) as excinfo:
        await run_stdio_mcp(server, "tools/list", {})
    assert str(excinfo.value) == "mcp error [-32601]: method not found"


async def test_read_stdio_rpc_result_reports_exit_with_stderr(tmp_path: Path) -> None:
    script = _write_rpc_script(
        tmp_path,
        """
import json
import sys

sys.stdin.readline()
print(json.dumps({
    "jsonrpc": "2.0",
    "id": 1,
    "result": {"protocolVersion": "2024-11-05"},
}), flush=True)
sys.stdin.readline()
sys.stdin.readline()
sys.stderr.write("  boom: missing token \\n")
sys.stderr.flush()
raise SystemExit(1)
""",
    )
    server = _script_rpc_server(script)
    with pytest.raises(ValueError) as excinfo:
        await run_stdio_mcp(server, "tools/list", {})
    assert str(excinfo.value) == "stdio MCP exited before response: boom: missing token"


async def test_read_stdio_rpc_result_prefers_context_error(tmp_path: Path) -> None:
    """Verify that the stdio RPC result prefers a context error.

    Python's public stdio API has no context/cancellation parameter and keeps
    ``read_result`` inline; its deadline path raises
    ``TimeoutError("context deadline exceeded")`` after the configured timeout.
    """
    script = _write_rpc_script(
        tmp_path,
        """
import time

time.sleep(10)
""",
    )
    server = _script_rpc_server(script, timeout_sec=1)
    with pytest.raises(TimeoutError, match="^context deadline exceeded$"):
        await run_stdio_mcp(server, "tools/list", {})


async def test_write_stdio_rpc_writes_one_line(tmp_path: Path) -> None:
    """Verify that stdio RPC writes one line.

    ``write_rpc`` stays inline in ``run_stdio_mcp``, emits dict insertion order,
    and surfaces non-serializable values as ``TypeError``. The test records the
    child's raw stdin lines to verify compact one-line framing and JSON
    semantics; the TypeError assertion is included below.
    """
    log_path = tmp_path / "rpc-lines.log"
    script = _write_rpc_script(
        tmp_path,
        """
import json
import os
import sys

log = os.environ.get("MCP_RPC_LOG", "")
for raw in sys.stdin.buffer:
    if log:
        with open(log, "ab") as handle:
            handle.write(raw)
    message = json.loads(raw)
    request_id = message.get("id")
    if request_id is None:
        continue
    print(json.dumps({
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {},
    }), flush=True)
""",
    )
    server = _script_rpc_server(script, environment={"MCP_RPC_LOG": str(log_path)})
    raw = await run_stdio_mcp(server, "tools/list", {})
    assert raw == b"{}"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3, lines
    for line in lines:
        assert isinstance(json.loads(line), dict)
    assert json.loads(lines[-1]) == {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/list",
        "params": {},
    }
    assert "\n" not in lines[-1]

    with pytest.raises(TypeError):
        await run_stdio_mcp(server, "tools/list", {"bad": object()})