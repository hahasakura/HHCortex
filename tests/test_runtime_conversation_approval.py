"""Conversation native approval hooks, plugins, and CLI setup tests.

Three cases overlap ``tests/test_runtime_conv_hooks.py`` and are recorded as overlaps in the migration gap notes: ZCode official preinstall checking, OpenCode plugin dependency seeding, and preserving existing OpenCode dependency files. The Kimi shell hook case requires POSIX /bin/sh and is skipped on Windows.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.runtime.agent_cli import (
    AGENT_CLI_KINDS,
    AgentCLIHome,
    AgentCLIOptions,
    apply_agent_cli_credential,
    write_agent_cli_mcp_config,
)
from hhcortex.runtime.agent_cli_zcode import ZCODE_CONFIG_PATH
from hhcortex.runtime.conversation_approval import (
    CONVERSATION_APPROVAL_HOOK_WATCHDOG,
    CONVERSATION_APPROVAL_LIMIT_SECONDS,
    CONVERSATION_APPROVAL_PYTHON,
    CONVERSATION_APPROVAL_RETRY_SECONDS,
    CONVERSATION_PI_APPROVAL,
    install_conversation_approval,
)
from hhcortex.runtime.conversation_process import conversation_binary
from hhcortex.runtime.conversation_sandbox import docker_cli_setup
from hhcortex.runtime.core import ProviderCredential

PYTHON3 = shutil.which("python3")
NODE = shutil.which("node")
REQUIRES_PYTHON3 = pytest.mark.skipif(PYTHON3 is None, reason="python3 unavailable")
REQUIRES_NODE = pytest.mark.skipif(NODE is None, reason="node unavailable")
POSIX_PYTHON3 = pytest.mark.skipif(
    sys.platform == "win32" or PYTHON3 is None,
    reason="POSIX shell hook requires /bin/sh and python3",
)


def _json_body(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def _combined(result: subprocess.CompletedProcess[bytes]) -> str:
    return (result.stdout + result.stderr).decode("utf-8", errors="replace")


class _ApprovalHTTPServer:
    """Loopback JSON-RPC approval gateway with recorded request bodies."""

    def __init__(
        self, respond: Callable[[dict[str, Any], int], tuple[int, bytes]]
    ) -> None:
        self._respond = respond
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    request = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    request = {}
                if not isinstance(request, dict):
                    request = {}
                with owner._lock:
                    owner.requests.append(request)
                    count = len(owner.requests)
                status, body = owner._respond(request, count)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> _ApprovalHTTPServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _run_python_hook(
    script: Path,
    url: str,
    stdin: str,
    *args: str,
    timeout: float = 12.0,
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["AGENTFLOW_NATIVE_APPROVAL_URL"] = url
    return subprocess.run(
        [PYTHON3 or "python3", str(script), *args],
        input=stdin.encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def _run_node(
    probe: Path, url: str, timeout: float = 12.0
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["AGENTFLOW_NATIVE_APPROVAL_URL"] = url
    return subprocess.run(
        [NODE or "node", str(probe)],
        capture_output=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def _approval_command() -> SimpleNamespace:
    return SimpleNamespace(
        argv=["opencode", "prompt"],
        provider="opencode",
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )


@REQUIRES_PYTHON3
def test_native_hook_forwards_exact_input_and_fails_closed(tmp_path: Path) -> None:
    script = tmp_path / "hook.py"
    script.write_text(CONVERSATION_APPROVAL_PYTHON, encoding="utf-8")
    cases = [
        (
            '{"tool_name":"Bash","tool_input":{"command":"printf exact"}}',
            "",
            False,
        ),
        (
            '{"toolName":"Bash","toolInput":{"command":"printf exact"}}',
            "",
            False,
        ),
        (
            '{"toolCall":{"name":"Bash","args":{"command":"printf exact"}}}',
            "",
            False,
        ),
        (
            '{"tool_name":"Bash","tool_input":{"command":"printf exact"}}',
            "codex",
            False,
        ),
        (
            '{"tool_name":"Bash","tool_input":{"command":"printf exact"},'
            '"agent_id":"child-thread"}',
            "codex",
            True,
        ),
    ]
    denied = _json_body(
        {"result": {"allow": False, "reason": "denied exact action"}}
    )
    with _ApprovalHTTPServer(lambda request, count: (200, denied)) as server:
        for payload, provider, subagent in cases:
            args = (provider,) if provider else ()
            result = _run_python_hook(script, server.url, payload, *args)
            output = _combined(result)
            assert result.returncode != 0, output
            assert '"permissionDecision": "deny"' in output
            params = server.requests[-1]["params"]
            assert params["name"] == "Bash"
            assert "printf exact" in json.dumps(params["input"])
            assert bool(params.get("subagent", False)) is subagent

    invalid = _run_python_hook(
        script,
        "invalid-url",
        '{"tool_name":"Bash","tool_input":{"command":"unsafe"}}',
    )
    assert invalid.returncode != 0


def test_conversation_supports_every_registered_cli(tmp_path: Path) -> None:
    for kind in ("codebuddy", "codex", "claude-code", *AGENT_CLI_KINDS):
        root = tmp_path / kind
        root.mkdir()
        command = SimpleNamespace(
            argv=[conversation_binary(kind), "--prompt", "task"],
            provider=kind,
            agent_cli=SimpleNamespace(read_only=False, approval_command=""),
            environment={},
        )
        installed = install_conversation_approval(str(root), kind, command)
        assert installed is not None
        assert docker_cli_setup(kind, conversation_binary(kind)) != ""


def test_zcode_conversation_approval_preserves_mcp_and_keeps_provider_available(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    home = AgentCLIHome(str(root), "home")
    write_agent_cli_mcp_config(
        "zcode",
        home,
        {"agentflow_session": {"type": "http", "url": "http://127.0.0.1/mcp"}},
    )
    command = SimpleNamespace(
        argv=["zcode"],
        provider="zcode",
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )
    install_conversation_approval(str(root), "zcode", command)
    config_path = root / "home" / ZCODE_CONFIG_PATH.replace("/", os.sep)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    hooks = config["hooks"]
    events = hooks["events"]
    assert hooks["enabled"] is True
    assert "SessionStart" not in events
    assert events.get("PreToolUse") is not None
    assert config.get("mcp") is not None
    guard = events["PreToolUse"][0]["hooks"][0]
    assert guard["timeout"] == CONVERSATION_APPROVAL_HOOK_WATCHDOG
    assert guard["onError"] == "deny"

    apply_agent_cli_credential(
        "zcode",
        ProviderCredential(api_key="test-key"),
        AgentCLIOptions(model="test-model"),
        home,
        os.path.join(str(root), "home"),
        ["zcode"],
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    hooks = config["hooks"]
    events = hooks["events"]
    assert hooks["enabled"] is True
    assert "PreToolUse" in events
    assert "SessionStart" not in events


@REQUIRES_PYTHON3
def test_native_hook_retries_transport_and_polls_one_invocation(
    tmp_path: Path,
) -> None:
    def respond(request: dict[str, Any], count: int) -> tuple[int, bytes]:
        del request
        if count == 1:
            return 502, b"temporary relay disconnect"
        return 200, _json_body(
            {"result": {"pending": count < 4, "allow": count >= 4}}
        )

    script = tmp_path / "hook.py"
    script.write_text(CONVERSATION_APPROVAL_PYTHON, encoding="utf-8")
    with _ApprovalHTTPServer(respond) as server:
        result = _run_python_hook(
            script,
            server.url,
            '{"tool_name":"Write","tool_input":{"path":"waiting.txt"}}',
        )
        output = _combined(result)
        assert result.returncode == 0, output
        assert '"permissionDecision": "allow"' in output
        assert len(server.requests) == 4
        ids = []
        for request in server.requests:
            params = request["params"]
            assert params["name"] == "Write"
            assert (
                json.dumps(params["input"], separators=(",", ":"))
                == '{"path":"waiting.txt"}'
            )
            ids.append(params["id"])
        assert ids[0] != ""
        assert all(invocation_id == ids[0] for invocation_id in ids)


@REQUIRES_PYTHON3
@pytest.mark.parametrize(
    ("mode", "at_least"),
    [("unreachable", 0.0), ("pending", 2.5)],
)
def test_native_hook_denies_when_gateway_stays_unavailable(
    tmp_path: Path, mode: str, at_least: float
) -> None:
    def respond(request: dict[str, Any], count: int) -> tuple[int, bytes]:
        del request, count
        if mode == "unreachable":
            return 502, b"relay down"
        return 200, _json_body({"result": {"pending": True}})

    short = CONVERSATION_APPROVAL_PYTHON.replace(
        "time.monotonic()+" + CONVERSATION_APPROVAL_RETRY_SECONDS,
        "time.monotonic()+2",
    ).replace(
        "time.monotonic()+" + CONVERSATION_APPROVAL_LIMIT_SECONDS,
        "time.monotonic()+3",
    )
    assert "time.monotonic()+2" in short
    assert "time.monotonic()+3" in short
    script = tmp_path / f"hook-{mode}.py"
    script.write_text(short, encoding="utf-8")
    with _ApprovalHTTPServer(respond) as server:
        began = time.monotonic()
        result = _run_python_hook(
            script,
            server.url,
            '{"tool_name":"Bash","tool_input":{"command":"unsafe"}}',
        )
        elapsed = time.monotonic() - began
        output = _combined(result)
        assert result.returncode == 2, output
        assert '"permissionDecision": "deny"' in output
        assert at_least <= elapsed <= 5.0, elapsed


@REQUIRES_NODE
def test_javascript_approval_denies_when_gateway_stays_unavailable(
    tmp_path: Path,
) -> None:
    short = CONVERSATION_PI_APPROVAL.replace(
        "Date.now()+" + CONVERSATION_APPROVAL_RETRY_SECONDS + "*1000",
        "Date.now()+1000",
        1,
    )
    assert short != CONVERSATION_PI_APPROVAL
    directory = tmp_path / "js"
    directory.mkdir()
    (directory / "approval.mjs").write_text(short, encoding="utf-8")
    probe = """import assert from 'node:assert/strict';
import install from './approval.mjs';
let hook; install({on:(_,handler)=>{hook=handler}});
const denied=await hook({toolName:'write',input:{path:'never.txt'}},{});
assert.equal(denied.block,true);assert.match(denied.reason,/长时间不可用/);
"""
    path = directory / "probe.mjs"
    path.write_text(probe, encoding="utf-8")
    with _ApprovalHTTPServer(lambda request, count: (503, b"relay down")) as server:
        began = time.monotonic()
        result = _run_node(path, server.url, timeout=8.0)
        elapsed = time.monotonic() - began
        assert result.returncode == 0, _combined(result)
        assert elapsed <= 5.0, elapsed


@POSIX_PYTHON3
def test_kimi_hook_command_blocks_on_every_hook_failure(tmp_path: Path) -> None:
    assert PYTHON3 is not None
    allowed = _json_body({"result": {"allow": True}})
    with _ApprovalHTTPServer(lambda request, count: (200, allowed)) as server:
        root = tmp_path / "root"
        root.mkdir()
        command = SimpleNamespace(
            argv=["kimi"],
            provider="kimi",
            agent_cli=SimpleNamespace(read_only=False, approval_command=""),
            environment={},
        )
        installed = install_conversation_approval(str(root), "kimi", command)
        approval_command = installed.agent_cli.approval_command

        def run(path: str) -> int:
            env = {
                "PATH": path,
                "AGENTFLOW_NATIVE_APPROVAL_URL": server.url,
            }
            result = subprocess.run(
                ["/bin/sh", "-c", approval_command],
                input=b'{"tool_name":"Bash","tool_input":{"command":"true"}}',
                capture_output=True,
                env=env,
                timeout=10.0,
                check=False,
            )
            return result.returncode

        python_dir = os.path.dirname(PYTHON3)
        assert run(python_dir) == 0
        missing = tmp_path / "missing-bin"
        missing.mkdir()
        assert run(str(missing)) == 2
        (root / "native-approval.py").write_text(
            "raise RuntimeError('crash')\n", encoding="utf-8"
        )
        assert run(python_dir) == 2


@REQUIRES_NODE
def test_javascript_approval_polls_and_honors_cancellation(
    tmp_path: Path,
) -> None:
    counts: dict[str, int] = {}

    def respond(request: dict[str, Any], count: int) -> tuple[int, bytes]:
        del count
        params = request.get("params", {})
        name = str(params.get("name", ""))
        counts[name] = counts.get(name, 0) + 1
        current = counts[name]
        if current == 1 and name == "write":
            return 503, b"reconnect"
        allow = name == "write" and current >= 3
        return 200, _json_body(
            {"result": {"pending": not allow, "allow": allow}}
        )

    directory = tmp_path / "js"
    directory.mkdir()
    (directory / "approval.mjs").write_text(
        CONVERSATION_PI_APPROVAL, encoding="utf-8"
    )
    probe = """import assert from 'node:assert/strict';
import install from './approval.mjs';
let hook; install({on:(_,handler)=>{hook=handler}});
assert.equal(await hook({toolName:'write',input:{path:'waiting.txt'}},{}),undefined);
const controller=new AbortController();setTimeout(()=>controller.abort(),200);
const cancelled=await hook({toolName:'cancelled-write',input:{path:'never.txt'}},{signal:controller.signal});
assert.equal(cancelled.block,true);assert.match(cancelled.reason,/本轮已停止/);
"""
    path = directory / "probe.mjs"
    path.write_text(probe, encoding="utf-8")
    with _ApprovalHTTPServer(respond) as server:
        result = _run_node(path, server.url, timeout=10.0)
        assert result.returncode == 0, _combined(result)
        write_ids = [
            request["params"]["id"]
            for request in server.requests
            if request["params"]["name"] == "write"
        ]
        assert len(write_ids) == 3
        assert write_ids[0] != ""
        assert all(invocation_id == write_ids[0] for invocation_id in write_ids)


@REQUIRES_NODE
def test_pi_approval_checks_concrete_tools_inside_codemode(
    tmp_path: Path,
) -> None:
    def respond(request: dict[str, Any], count: int) -> tuple[int, bytes]:
        del count
        name = str(request["params"]["name"])
        return 200, _json_body(
            {
                "result": {
                    "allow": name.startswith("mcp__agentflow_session__"),
                    "reason": "native write denied",
                }
            }
        )

    directory = tmp_path / "pi"
    directory.mkdir()
    (directory / "approval.mjs").write_text(
        CONVERSATION_PI_APPROVAL, encoding="utf-8"
    )
    probe = """import assert from 'node:assert/strict';
import install from './approval.mjs';
let hook; install({on:(event,handler)=>{assert.equal(event,'tool_call');hook=handler;}});
assert.equal(await hook({toolName:'codemode',input:{code:'tools.write(...)'}},{}),undefined);
assert.equal(await hook({toolName:'mcp__agentflow_session__workbench_tool_schema',input:{name:'projects_list'}},{}),undefined);
const denied=await hook({toolName:'write',input:{path:'effect.txt',content:'blocked'}},{});
assert.equal(denied.block,true);assert.match(denied.reason,/native write denied/);
"""
    path = directory / "probe.mjs"
    path.write_text(probe, encoding="utf-8")
    with _ApprovalHTTPServer(respond) as server:
        result = _run_node(path, server.url)
        assert result.returncode == 0, _combined(result)
        tools = [request["params"]["name"] for request in server.requests]
        assert tools == [
            "mcp__agentflow_session__workbench_tool_schema",
            "write",
        ]


@REQUIRES_NODE
def test_open_code_approval_supports_both_plugin_contracts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    (root / "home").mkdir(parents=True)
    install_conversation_approval(str(root), "opencode", _approval_command())
    source = (
        root
        / "home"
        / ".config"
        / "opencode"
        / "plugins"
        / "hhcortex-approval.js"
    )
    plugin = root / "approval.mjs"
    plugin.write_bytes(source.read_bytes())
    probe = """import assert from 'node:assert/strict';
const calls=[];
globalThis.fetch=async (_url, options)=>{
  const {name,input}=JSON.parse(options.body).params;
  calls.push({name,input});
  return Response.json({result:{allow:false,reason:'fixture tool denied'}});
};

const args={filePath:'fixture.read'};
process.env.AGENTFLOW_OPENCODE_APPROVAL_VERSION='1';
const {default:legacyPlugin}=await import('./approval.mjs?version=1');
const legacy=await legacyPlugin();
await assert.rejects(legacy['tool.execute.before']({tool:'read'},{args}), /fixture tool denied/);

let current;
process.env.AGENTFLOW_OPENCODE_APPROVAL_VERSION='2';
const {default:currentPlugin}=await import('./approval.mjs?version=2');
await currentPlugin.setup({tool:{hook:(name,callback)=>{assert.equal(name,'execute.before'); current=callback;}}});
await assert.rejects(current({tool:'read',input:args}), /fixture tool denied/);
assert.deepEqual(calls,[{name:'read',input:args},{name:'read',input:args}]);
"""
    path = root / "probe.mjs"
    path.write_text(probe, encoding="utf-8")
    result = _run_node(path, "http://127.0.0.1:1")
    assert result.returncode == 0, _combined(result)
