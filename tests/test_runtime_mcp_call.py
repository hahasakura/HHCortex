"""Covers MCP call alias matching, CLI invocation of a bound loopback HTTP MCP
server, call-time personal credential enforcement, workspace MCP helper/PATH
binding for local and Docker sandboxes, Docker helper artifact waiting for Git
and MCP bindings, process-sandbox managed launcher config, hook scripts calling
``agentflow mcp list``, and shell preamble non-rewriting.

Overlaps / gaps:
- ``test_mcp_call_aliases_match_url_and_install_id`` extends alias/matching
  checks in ``test_runtime_conv_conversation.py::test_mcp_call_resolution_and_matching``
  with URL-basename and market-id aliases.
- ``test_bind_mcp_writes_workspace_bin_without_path`` and
  ``test_docker_mcp_call_points_at_workspace_bin`` extend
  ``test_runtime_conv_mcp.py::test_prepare_mcp_call_writes_config_and_wrapper``
  with local command binding, Docker guest paths and wrapper assertions.
- ``test_mcp_call_preamble_does_not_rewrite_provider_or_python_config``
  overlaps preamble injection coverage in ``test_runtime_conv_mcp.py`` and
  ``test_runtime_agent_cli_zcode.py``, adding non-shell argument preservation.
- ``test_run_mcp_call_cli_dispatches_mcp_commands`` covers the helper-dispatch
  path by exercising the real ``run_mcp_call_cli`` entry point (existing CLI
  tests monkeypatch it); ``test_docker_runner_helper_path_rejects_host_alias``
  covers the path alias guard used by the Docker runner helper.
- ``test_hook_script_can_call_mcp`` executes a POSIX ``sh`` hook wrapper and is
  skipped on win32; hook materialization is otherwise covered by
  ``test_runtime_conv_hooks.py``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentHook,
    MCPFileRef,
    MCPServerDefinition,
)
from hhcortex.runtime import mcp_call
from hhcortex.runtime.command_binding import (
    BIND_MCP,
    SESSION_GATEWAY_ENV,
    bind_command,
    bind_workspace_git_environment,
)
from hhcortex.runtime.core import CommandSpec, RunCredentials
from hhcortex.runtime.git_workspace_tools import docker_git_tools_directory
from hhcortex.runtime.github_mcp import bind_github_mcp_headers
from hhcortex.runtime.hooks import materialize_agent_hooks
from hhcortex.runtime.mcp_call import (
    LOCAL_MCP_CALL_PREAMBLE,
    MCP_CALL_BIN_ENV,
    MCP_CALL_CONFIG_ENV,
    MCPCallConfigFile,
    MCPCallServer,
    _inject_shell_preamble,
    bind_mcp_call_argv,
    match_mcp_call_server,
    mcp_call_aliases,
    mcp_call_main,
    prepare_mcp_call,
    run_mcp_call_cli,
    script_mcp_environment,
    with_docker_runner_helper_wait,
)
from hhcortex.runtime.sandbox_local import LocalSandbox


@pytest.fixture(autouse=True)
def _stable_mcp_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_call, "_os_executable", lambda: sys.executable)


@contextlib.contextmanager
def _mcp_gateway() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            if self.headers.get("Authorization") != "Bearer mcp-token":
                self.send_response(401)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            requests.append(payload)
            method = payload.get("method")
            if method == "initialize":
                self._send_json({"jsonrpc": "2.0", "id": payload.get("id", 1), "result": {}})
            elif method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
            elif method == "tools/call":
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": payload.get("id", 2),
                        "result": {"content": [{"type": "text", "text": "env-ok"}]},
                    }
                )
            else:
                self.send_response(500)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[0], server.server_address[1]
        yield f"http://{host}:{port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_mcp_call_aliases_match_url_and_install_id() -> None:
    definition = MCPServerDefinition(
        id="mcp-2214-project-dns",
        name="Config Center MCP",
        market_id="2214",
        url="https://mcp-gateway.example.com/configcenter",
    )
    server = MCPCallServer(
        id=definition.id,
        name=definition.name,
        market_id=definition.market_id,
        url=definition.url,
        aliases=mcp_call_aliases(definition),
    )
    got = match_mcp_call_server([server], "configcenter")
    assert got.id == server.id
    got = match_mcp_call_server([server], "2214")
    assert got.id == server.id


async def test_mcp_call_cli_invokes_bound_http_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _mcp_gateway() as (url, requests):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        sandbox = LocalSandbox(workspace=str(workspace))
        servers = [
            MCPServerDefinition(
                id="mcp-2214-project-dns",
                name="Config Center MCP",
                market_id="2214",
                transport="http",
                url=url,
                headers={"Authorization": "Bearer mcp-token"},
            )
        ]
        env = await script_mcp_environment(None, sandbox, str(workspace), servers)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        stdout, stderr = io.StringIO(), io.StringIO()
        code = await mcp_call_main(
            ["call", "2214", "get_config", '{"group":"demodns_intl.demodns_api"}'],
            stdout=stdout,
            stderr=stderr,
        )
        assert code == 0
        assert stderr.getvalue() == ""
        assert stdout.getvalue().strip() == "env-ok"
        methods = [item.get("method") for item in requests]
        assert "initialize" in methods
        assert "notifications/initialized" in methods
        assert methods[-1] == "tools/call"
        assert requests[-1]["params"] == {
            "name": "get_config",
            "arguments": {"group": "demodns_intl.demodns_api"},
        }


async def test_mcp_call_requires_personal_credential_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = LocalSandbox(workspace=str(workspace))
    assets, err = bind_github_mcp_headers(
        AgentAssetBundle(
            mcp_servers=[
                MCPServerDefinition(
                    id="github",
                    name="GitHub",
                    transport="http",
                    url="https://api.githubcopilot.com/mcp/",
                    auth_type="github-token",
                )
            ]
        ),
        "",
        False,
    )
    assert err is None
    env = await script_mcp_environment(None, sandbox, str(workspace), assets.mcp_servers)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    stdout, stderr = io.StringIO(), io.StringIO()
    code = await mcp_call_main(["call", "github", "search"], stdout=stdout, stderr=stderr)
    assert code == 1
    assert "需要 GitHub Git Token" in stderr.getvalue()


async def test_bind_mcp_writes_workspace_bin_without_path(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = LocalSandbox(workspace=str(workspace), environment={"PATH": "/usr/bin"})
    command = CommandSpec(
        argv=["sh", "-lc", "agentflow mcp list"],
        credential_bindings=[BIND_MCP],
    )
    bound = await bind_command(
        None,
        sandbox,
        str(workspace),
        command,
        RunCredentials(
            mcp_servers=[
                MCPServerDefinition(
                    id="tapd",
                    name="TAPD",
                    transport="http",
                    url="https://example.com/tapd",
                )
            ]
        ),
    )
    assert "PATH" not in bound.environment
    helper = workspace / ".agentflow" / "runtime" / "bin" / "agentflow"
    assert helper.is_file()
    assert Path(bound.environment[MCP_CALL_BIN_ENV]) == helper
    assert bound.environment[MCP_CALL_CONFIG_ENV] != ""
    assert len(bound.argv) >= 3
    assert "agentflow()" in bound.argv[2]
    raw = Path(bound.environment[MCP_CALL_CONFIG_ENV]).read_text(encoding="utf-8")
    assert not ("Authorization" in raw and "Bearer" in raw)


async def test_docker_mcp_call_points_at_workspace_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not sys.platform.startswith("linux"):
        fixture_dir = tmp_path / "helper-fixture"
        fixture_dir.mkdir()
        pattern = str(fixture_dir / "helper-{os}-{arch}")
        arch = mcp_call._go_arch()
        fixture = Path(pattern.replace("{os}", "linux").replace("{arch}", arch))
        fixture.write_bytes(b"#!/bin/sh\nexit 0\n")
        monkeypatch.setenv("AGENTFLOW_RUNNER_BINARY", pattern)
    else:
        monkeypatch.delenv("AGENTFLOW_RUNNER_BINARY", raising=False)
    host_binary = tmp_path / "skillhub-agent"
    host_binary.write_bytes(b"host-platform-binary")
    monkeypatch.setattr(mcp_call, "_os_executable", lambda: str(host_binary))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = LocalSandbox(workspace=str(workspace), driver="docker")
    env = await script_mcp_environment(
        None,
        sandbox,
        str(workspace),
        [
            MCPServerDefinition(
                id="tapd",
                name="TAPD",
                transport="http",
                url="https://example.com/tapd",
            )
        ],
    )
    assert "PATH" not in env
    assert env[MCP_CALL_BIN_ENV] == "/workspace/.agentflow/runtime/bin/agentflow"
    assert env[MCP_CALL_CONFIG_ENV] == "/workspace/.agentflow/runtime/mcp-servers.json"
    wrapper = (workspace / ".agentflow" / "runtime" / "bin" / "agentflow").read_text(encoding="utf-8")
    assert "/workspace/.agentflow/runtime/bin/agentflow-helper" in wrapper
    assert str(host_binary) not in wrapper
    argv = bind_mcp_call_argv(sandbox, ["sh", "-lc", "agentflow mcp list"])
    assert argv[1] == "-lc"
    assert "agentflow()" not in argv[2]


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="a Linux Runner uses its own executable")
@pytest.mark.parametrize("use", ["git", "mcp"])
async def test_docker_helper_binding_waits_for_runner_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use: str
) -> None:
    pattern = str(tmp_path / "runner-{os}-{arch}")
    monkeypatch.setenv("AGENTFLOW_RUNNER_BINARY", pattern)
    expected = mcp_call.docker_runner_helper_path()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = SimpleNamespace(
        driver=lambda: "docker",
        name="agentflow-run-1",
        workspace=str(workspace),
    )
    payload = b"#!/bin/sh\nexit 0\n"
    calls: list[str] = []

    def wait(ctx: Any, path: str) -> None:
        calls.append(path)
        assert path == expected, f"waited for {path!r}, want {expected!r}"
        Path(path).write_bytes(payload)

    ctx = with_docker_runner_helper_wait({}, wait)
    helper_dir = Path(mcp_call.mcp_call_host_dir(str(workspace)))
    if use == "git":
        env = {SESSION_GATEWAY_ENV: "http://fixture.invalid"}
        await bind_workspace_git_environment(
            ctx,
            sandbox,
            str(workspace),
            env,
            RunCredentials(git_http_hosts={"git.fixture.invalid": "other"}),
        )
        helper_dir = Path(docker_git_tools_directory(str(workspace), str(sandbox.name)))
    else:
        await prepare_mcp_call(ctx, sandbox, str(workspace), [])
    assert calls == [expected]
    assert (helper_dir / "bin" / "agentflow-helper").read_bytes() == payload


async def test_process_sandbox_mcp_call_uses_absolute_managed_launcher(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = LocalSandbox(workspace=str(workspace), driver="bwrap")
    env = await prepare_mcp_call(
        None,
        sandbox,
        str(workspace),
        [
            MCPServerDefinition(
                id="replace-batch",
                name="Replace Batch",
                transport="stdio",
                command="python3",
                args=["server.py"],
                file_refs=[MCPFileRef(path="server.py")],
            )
        ],
    )
    raw = Path(env[MCP_CALL_CONFIG_ENV]).read_bytes()
    cfg = MCPCallConfigFile.from_wire(json.loads(raw.decode("utf-8")))
    want = os.path.join(
        str(workspace), ".agentflow", "mcp-runtime", "replace-batch", "launch"
    )
    assert len(cfg.servers) == 1
    server = cfg.servers[0]
    assert server.command == want
    assert server.cwd == ""
    assert server.args == []


@pytest.mark.skipif(sys.platform == "win32", reason="hook execution requires POSIX sh")
async def test_hook_script_can_call_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_root = Path(__file__).resolve().parents[1] / "src"
    cli_entry = tmp_path / "agentflow-cli-entry.py"
    cli_entry.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(source_root)!r})\n"
        "from hhcortex.cli.agentflow import main\n"
        "raise SystemExit(main(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    host_script = tmp_path / "agentflow-cli"
    host_script.write_text(
        "#!/bin/sh\n"
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(cli_entry))} \"$@\"\n",
        encoding="utf-8",
    )
    host_script.chmod(0o755)
    monkeypatch.setattr(mcp_call, "_os_executable", lambda: str(host_script))
    workspace = tmp_path / "workspace"
    config_root = workspace / ".agentflow" / "config" / "reviewer"
    config_root.mkdir(parents=True, mode=0o700)
    hook = AgentHook(
        id="audit",
        event="Stop",
        language="shell",
        script="agentflow mcp list > hook-mcp.json\n",
    )
    compiled = materialize_agent_hooks(
        str(workspace), str(config_root), ".agentflow/reviewer", "codebuddy", [hook]
    )
    assert len(compiled) == 1
    sandbox = LocalSandbox(workspace=str(workspace))
    command = CommandSpec(
        argv=["sh", "-lc", compiled[0].command],
        credential_bindings=[BIND_MCP],
    )
    bound = await bind_command(
        None,
        sandbox,
        str(workspace),
        command,
        RunCredentials(
            mcp_servers=[
                MCPServerDefinition(
                    id="tapd",
                    name="TAPD",
                    market_id="70",
                    transport="http",
                    url="https://example.com/tapd",
                )
            ]
        ),
    )
    _stdout, err = await sandbox.exec(None, bound, None)
    assert err is None
    raw = (workspace / "hook-mcp.json").read_text(encoding="utf-8")
    assert "tapd" in raw


def test_mcp_call_preamble_does_not_rewrite_provider_or_python_config() -> None:
    for argv in (
        ["codex", "exec", "-c", 'model_provider="actor_gateway"', "prompt"],
        ["/usr/bin/python3", "-c", "print('ok')"],
    ):
        got, injected = _inject_shell_preamble(argv, LOCAL_MCP_CALL_PREAMBLE)
        assert not injected
        assert got == argv
    got, injected = _inject_shell_preamble(
        ["/bin/bash", "-lc", "agentflow mcp list"], LOCAL_MCP_CALL_PREAMBLE
    )
    assert injected
    assert "agentflow()" in got[2]


async def test_run_mcp_call_cli_dispatches_mcp_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await run_mcp_call_cli([]) is False
    assert await run_mcp_call_cli(["git-credential", "get"]) is False

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = LocalSandbox(workspace=str(workspace))
    env = await script_mcp_environment(
        None,
        sandbox,
        str(workspace),
        [
            MCPServerDefinition(
                id="tapd",
                name="TAPD",
                market_id="70",
                transport="http",
                url="https://example.com/tapd",
            )
        ],
    )
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    stdout, stderr = io.StringIO(), io.StringIO()
    with pytest.raises(SystemExit) as excinfo:
        await run_mcp_call_cli(["mcp", "list"], stdout=stdout, stderr=stderr)
    assert excinfo.value.code == 0
    assert stderr.getvalue() == ""
    rows = json.loads(stdout.getvalue())
    assert rows[0]["id"] == "tapd" and rows[0]["marketId"] == "70"
    with pytest.raises(SystemExit) as excinfo:
        await run_mcp_call_cli(["mcp", "unknown"], stdout=io.StringIO(), stderr=io.StringIO())
    assert excinfo.value.code == 2


def test_docker_runner_helper_path_rejects_host_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pattern = str(tmp_path / "helper-{os}-{arch}")
    helper = Path(pattern.replace("{os}", "linux").replace("{arch}", mcp_call._go_arch()))
    helper.write_bytes(b"#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("AGENTFLOW_RUNNER_BINARY", pattern)
    monkeypatch.setattr(mcp_call, "_os_executable", lambda: str(helper))
    with pytest.raises(ValueError, match="aliases the host Runner"):
        mcp_call.docker_runner_helper_path()
