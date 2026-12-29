"""Git credential helper, CLI shims, terminal Git SSH binding, and SOP relay tests.

The SOP ephemeral relay case uses a Python shebang helper shim so real Git
credential fill commands work on POSIX and win32 without copying the Python
executable.
"""

from __future__ import annotations

import io
import json
import os
import socket
import stat
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Self

import pytest

from hhcortex import gitwork
from hhcortex.domain.models import GitHTTPExecutionCredential
from hhcortex.runtime import git_credential_helper as helper
from hhcortex.runtime import git_ssh, mcp_call
from hhcortex.runtime import git_workspace_http as workspace_http
from hhcortex.runtime.core import BIND_GIT, CommandSpec, RunCredentials
from hhcortex.runtime.sandbox_local import execute_local_command


class LocalGateway:
    def __init__(self, status: int = 200, body: bytes | None = None) -> None:
        self.status = status
        self.body = body if body is not None else b"{}"
        self.requests: list[dict] = []
        self.paths: list[str] = []
        self.request_headers: list[dict[str, str]] = []
        self.server = None
        self.thread = None
        self.url = ""

    def __enter__(self) -> Self:
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length)
                gateway.requests.append(json.loads(raw.decode("utf-8")))
                gateway.paths.append(self.path)
                gateway.request_headers.append({key.lower(): value for key, value in self.headers.items()})
                self.send_response(gateway.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(gateway.body)

            def log_message(self, format: str, *args) -> None:
                return None

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/rpc"
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _envelope(result: dict | None = None, error: object = None) -> bytes:
    body: dict[str, object] = {"jsonrpc": "2.0", "id": 1}
    if error is not None:
        body["error"] = error
    else:
        body["result"] = result or {}
    return json.dumps(body).encode("utf-8")


def _credential_stdin(protocol: str = "https", host: str = "github.com") -> io.StringIO:
    return io.StringIO(f"protocol={protocol}\nhost={host}\n\n")


def test_cli_shim_host_resolution_table() -> None:
    def host(name: str, args: list[str], env: dict[str, str], origin: str = "") -> str:
        return helper.cli_shim_host(name, args, lambda key: env.get(key, ""), lambda: origin)

    assert host("gh", [], {}) == "github.com"
    assert host("glab", [], {}) == "gitlab.com"
    assert host("gh", [], {"GH_HOST": "https://enterprise.example.com"}) == "enterprise.example.com"
    assert host("gh", ["--hostname", "flag.example.com"], {"GH_HOST": "env.example.com"}) == "env.example.com"
    assert host("gh", ["--hostname", "ghe.example.com"], {}) == "ghe.example.com"
    assert host("gh", ["--hostname=ghe.example.com"], {}) == "ghe.example.com"
    assert host("gh", ["--repo", "github.com/o/r"], {}) == "github.com"
    assert host("gh", ["-R", "github.com/o/r"], {}) == "github.com"
    assert host("gh", ["--repo", "owner/repo"], {}) == "github.com"
    assert host("glab", [], {"GITLAB_HOST": "https://gitlab.example.com/x"}) == "gitlab.example.com"
    assert host("glab", [], {"GL_HOST": "gitlab.example.com"}) == "gitlab.example.com"
    assert host("glab", ["-R", "gitlab.example.com/g/r"], {}) == "gitlab.example.com"
    assert host("gh", [], {}, "https://github.com/o/r.git") == "github.com"
    assert host("gh", [], {}, "git@github.com:o/r.git") == "github.com"
    assert host("gh", [], {}, "https://[2001:DB8::1]:8443/o/r.git") == "[2001:db8::1]:8443"
    assert host("gh", ["--", "--hostname", "ignored.example.com"], {}) == "github.com"
    assert helper.cli_host_scope("2001:DB8::1") == "[2001:db8::1]"
    assert helper.cli_host_scope("gitlab.example.com:8443/path") == "gitlab.example.com"
    assert helper.cli_host_scope("https://[2001:DB8::1]:8443/x") == "[2001:db8::1]:8443"
    assert helper.cli_host_scope("user@github.com") == ""


def test_cli_shim_env_and_look_path_skipping(tmp_path: Path) -> None:
    env = ["GH_TOKEN=old", "KEEP=1"]
    updated = helper.cli_shim_env("gh", "github.com", "new-token", env)
    assert updated == ["KEEP=1", "GH_TOKEN=new-token"]
    assert env == ["GH_TOKEN=old", "KEEP=1"]

    enterprise = helper.cli_shim_env("gh", "ghe.example.com", "ent-token", ["GH_HOST=old", "KEEP=1"])
    assert enterprise == [
        "KEEP=1",
        "GH_ENTERPRISE_TOKEN=ent-token",
        "GH_HOST=ghe.example.com",
    ]
    glab = helper.cli_shim_env("glab", "gitlab.com", "gl-token", ["GITLAB_TOKEN=old", "X=1"])
    assert glab == ["X=1", "GITLAB_HOST=https://gitlab.com", "GITLAB_TOKEN=gl-token"]
    mapping = helper.cli_shim_env("gh", "ghe.example.com", "t", {"GH_HOST": "old", "X": "1"})
    assert mapping == {"X": "1", "GH_ENTERPRISE_TOKEN": "t", "GH_HOST": "ghe.example.com"}
    assert helper.cli_shim_env("glab", "gitlab.com", "t", {"GITLAB_HOST": "old"}) == {
        "GITLAB_HOST": "https://gitlab.com",
        "GITLAB_TOKEN": "t",
    }

    with pytest.raises(FileNotFoundError):
        helper.look_path_skipping("agentflow-missing-tool", str(tmp_path), str(tmp_path))
    if os.name != "posix":
        return
    skip = tmp_path / "skip"
    runtime = tmp_path / "rt" / ".agentflow" / "runtime" / "bin"
    good = tmp_path / "good"
    for directory in (skip, runtime, good):
        directory.mkdir(parents=True)
        candidate = directory / "toolx"
        candidate.write_text("#!/bin/sh\n", encoding="utf-8")
        candidate.chmod(0o755)
    path = os.pathsep.join([str(skip), str(runtime), str(good)])
    assert helper.look_path_skipping("toolx", str(skip), path) == str(good / "toolx")
    (good / "toolx").unlink()
    with pytest.raises(FileNotFoundError):
        helper.look_path_skipping("toolx", str(skip), path)


def test_git_credential_main_usage_and_noop_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(helper.SESSION_GATEWAY_ENV, raising=False)
    stdout, stderr = io.StringIO(), io.StringIO()
    assert helper.git_credential_main([], io.StringIO(), stdout, stderr) == 2
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == "usage: agentflow git-credential <get|store|erase>\n"

    for command in ("store", "erase"):
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main([command], _credential_stdin(), out, err) == 0
        assert out.getvalue() == ""
        assert err.getvalue() == ""

    for protocol, host in (("ssh", "github.com"), ("https", ""), ("ftp", "github.com")):
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin(protocol, host), out, err) == 0
        assert out.getvalue() == ""
        assert err.getvalue() == ""

    out, err = io.StringIO(), io.StringIO()
    assert helper.git_credential_main(["get"], _credential_stdin(), out, err) == 0
    assert out.getvalue() == ""
    assert err.getvalue() == "agentflow: not running in a HHCortex workspace turn\n"


def test_git_credential_main_gateway_success_and_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    with LocalGateway(
        body=_envelope(
            {"username": "bot", "password": "secret", "password_expiry_utc": 123, "platform": "github"}
        )
    ) as gateway:
        monkeypatch.setenv(helper.SESSION_GATEWAY_ENV, gateway.url)
        out, err = io.StringIO(), io.StringIO()
        code = helper.git_credential_main(["get"], _credential_stdin(), out, err)
        assert code == 0
        assert out.getvalue() == "username=bot\npassword=secret\npassword_expiry_utc=123\n"
        assert err.getvalue() == ""
        assert gateway.paths == ["/rpc"]
        request = gateway.requests[0]
        assert request == {
            "id": 1,
            "jsonrpc": "2.0",
            "method": helper.GIT_CREDENTIAL_METHOD,
            "params": {"caller": "git", "host": "github.com", "protocol": "https"},
        }
        assert gateway.request_headers[0]["content-type"] == "application/json"

        gateway.body = _envelope({"username": "bot", "password": "byte-secret"})
        out_bytes, err_bytes = io.BytesIO(), io.BytesIO()
        code = helper.git_credential_main(
            ["get"], io.BytesIO(b"protocol=https\nhost=github.com\n\n"), out_bytes, err_bytes
        )
        assert code == 0
        assert out_bytes.getvalue() == b"username=bot\npassword=byte-secret\n"
        assert err_bytes.getvalue() == b""

        gateway.body = _envelope({"username": "bot", "password": ""})
        out, err = io.StringIO(), io.StringIO()
        helper.git_credential_main(["get"], _credential_stdin(), out, err)
        assert out.getvalue() == ""

        gateway.body = _envelope({"username": "bot", "password": "bad\npass"})
        out, err = io.StringIO(), io.StringIO()
        helper.git_credential_main(["get"], _credential_stdin(), out, err)
        assert out.getvalue() == ""


def test_git_credential_main_gateway_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    with LocalGateway(body=_envelope(error={"message": "denied"})) as gateway:
        monkeypatch.setenv(helper.SESSION_GATEWAY_ENV, gateway.url)
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin(), out, err) == 0
        assert out.getvalue() == ""
        assert err.getvalue() == "agentflow: denied\n"

        gateway.status = 500
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin(), out, err) == 0
        assert "session gateway answered HTTP 500; the turn may have ended" in err.getvalue()

        gateway.status = 200
        gateway.body = b"not-json"
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin(), out, err) == 0
        assert err.getvalue().startswith("agentflow: invalid session gateway reply:")

        gateway.body = b"[]"
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin(), out, err) == 0
        assert "malformed envelope" in err.getvalue()


def test_git_credential_main_plain_http_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    scope = "http://127.0.0.1:8080"
    monkeypatch.setenv(helper.GIT_HOSTS_ENV, f",{scope}=other,")
    monkeypatch.delenv(workspace_http.WORKSPACE_GIT_HTTP_ORIGIN_ENV, raising=False)
    monkeypatch.delenv(workspace_http.WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV, raising=False)
    with LocalGateway(body=_envelope({"username": "u", "password": "plain-token"})) as gateway:
        monkeypatch.setenv(helper.SESSION_GATEWAY_ENV, gateway.url)
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin("http", "127.0.0.1:8080"), out, err) == 0
        assert out.getvalue() == ""
        assert err.getvalue() == ""
        assert gateway.requests == []

        monkeypatch.setenv(workspace_http.WORKSPACE_GIT_HTTP_ORIGIN_ENV, scope)
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin("http", "127.0.0.1:8080"), out, err) == 0
        assert out.getvalue() == "username=u\npassword=plain-token\n"
        assert gateway.requests[0]["params"] == {
            "caller": "git",
            "host": "127.0.0.1:8080",
            "protocol": "http",
        }

        monkeypatch.setenv(workspace_http.WORKSPACE_GIT_HTTP_ORIGIN_ENV, "http://127.0.0.1:9999")
        calls = len(gateway.requests)
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin("http", "127.0.0.1:8080"), out, err) == 0
        assert out.getvalue() == ""
        assert len(gateway.requests) == calls

        monkeypatch.setenv(workspace_http.WORKSPACE_GIT_HTTP_SYSTEM_GIT_ENV, "1")
        out, err = io.StringIO(), io.StringIO()
        assert helper.git_credential_main(["get"], _credential_stdin("http", "127.0.0.1:8080"), out, err) == 0
        assert out.getvalue() == "username=u\npassword=plain-token\n"
        assert len(gateway.requests) == calls + 1


def test_request_git_credential_direct_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(helper.SESSION_GATEWAY_ENV, raising=False)
    with pytest.raises(RuntimeError, match="not running in a HHCortex workspace turn"):
        helper.request_git_credential(None, "https", "github.com", "git")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    monkeypatch.setenv(helper.SESSION_GATEWAY_ENV, f"http://127.0.0.1:{port}/rpc")
    with pytest.raises(RuntimeError, match="session gateway unreachable:"):
        helper.request_git_credential(None, "https", "github.com", "git")

    with LocalGateway(status=500) as gateway:
        monkeypatch.setenv(helper.SESSION_GATEWAY_ENV, gateway.url)
        with pytest.raises(RuntimeError, match="session gateway answered HTTP 500; the turn may have ended"):
            helper.request_git_credential(None, "https", "github.com", "git")

    with LocalGateway(body=_envelope(error="plain error")) as gateway:
        monkeypatch.setenv(helper.SESSION_GATEWAY_ENV, gateway.url)
        with pytest.raises(RuntimeError, match="plain error"):
            helper.request_git_credential(None, "https", "github.com", "git")

    with LocalGateway(
        body=_envelope({"username": "u", "password": "p", "password_expiry_utc": 456, "platform": "gitea"})
    ) as gateway:
        monkeypatch.setenv(helper.SESSION_GATEWAY_ENV, gateway.url)
        reply = helper.request_git_credential(None, "https", "gitea.example.com", "gh")
        assert reply.username == "u"
        assert reply.password == "p"
        assert reply.password_expiry_utc == 456
        assert reply.platform == "gitea"
        assert gateway.requests[0]["params"] == {
            "caller": "gh",
            "host": "gitea.example.com",
            "protocol": "https",
        }


def test_run_git_helper_cli_dispatch() -> None:
    assert helper.run_git_helper_cli([]) is None
    assert helper.run_git_helper_cli(["unknown-command"]) is None
    out, err = io.StringIO(), io.StringIO()
    assert helper.run_git_helper_cli(["git-credential"], io.StringIO(), out, err) == 2
    assert "usage: agentflow git-credential" in err.getvalue()
    out, err = io.StringIO(), io.StringIO()
    assert (
        helper.run_git_helper_cli([helper.GIT_SSH_AGENT_RELAY_COMMAND], io.StringIO(), out, err)
        == 2
    )
    assert "usage: agentflow --git-ssh-agent-relay" in err.getvalue()


class _DriverSandbox:
    def __init__(self, driver: str) -> None:
        self._driver = driver

    def driver(self) -> str:
        return self._driver


async def test_bind_terminal_git_ssh_non_local_drivers_are_env_only() -> None:
    for driver in ("docker", "seatbelt"):
        command = CommandSpec(environment={})
        stop, err = await git_ssh.bind_terminal_git_ssh(
            None, _DriverSandbox(driver), command, {"github.com": "ssh-ed25519 AAAA"}
        )
        assert err is None
        assert callable(stop)
        assert command.environment["GIT_ALLOW_PROTOCOL"] == git_ssh.ALLOWED_PROTOCOLS
        assert command.environment["GIT_SSH_VARIANT"] == "ssh"
        assert command.environment["GIT_SSH_COMMAND"] == git_ssh.TERMINAL_GIT_SSH_UNAVAILABLE
        assert "只开放给这个终端" in git_ssh.TERMINAL_GIT_SSH_UNAVAILABLE
        assert command.private_binds == []
        stop()

    empty = CommandSpec(environment={"KEEP": "1"})
    stop, err = await git_ssh.bind_terminal_git_ssh(None, _DriverSandbox("docker"), empty, None)
    assert err is None and callable(stop)
    assert empty.environment == {"KEEP": "1"}
    stop, err = await git_ssh.bind_terminal_git_ssh(None, _DriverSandbox("docker"), empty, {})
    assert err is None
    assert empty.environment == {"KEEP": "1"}


@pytest.mark.skipif(os.name != "posix" or not os.path.isdir("/tmp"), reason="requires /tmp on posix")
async def test_bind_terminal_git_ssh_local_and_bwrap_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

    class FakeSession:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    async def fake_start_ssh(ctx, env, keys, options):
        root = options.root
        info = os.lstat(root)
        calls.append(
            {
                "ctx": ctx,
                "env": dict(env),
                "keys": dict(keys),
                "root": root,
                "mode": stat.S_IMODE(info.st_mode),
            }
        )
        return FakeSession()

    if not hasattr(gitwork, "ssh") or not hasattr(gitwork.ssh, "start_ssh"):
        pytest.skip("gitwork.ssh.start_ssh unavailable")
    monkeypatch.setattr(gitwork.ssh, "start_ssh", fake_start_ssh)

    for driver in ("local", "bwrap"):
        command = CommandSpec(environment={})
        stop, err = await git_ssh.bind_terminal_git_ssh(
            None, _DriverSandbox(driver), command, {"github.com": "ssh-ed25519 AAAA"}
        )
        assert err is None
        assert callable(stop)
        entry = calls[-1]
        assert entry["root"].startswith("/tmp/lf-term-ssh-")
        assert entry["mode"] == 0o700
        assert os.path.isdir(entry["root"])
        assert entry["keys"] == {"github.com": "ssh-ed25519 AAAA"}
        assert entry["env"]["GIT_ALLOW_PROTOCOL"] == git_ssh.ALLOWED_PROTOCOLS
        if driver == "bwrap":
            assert command.private_binds == [entry["root"]]
        else:
            assert command.private_binds == []
        stop()
        assert not os.path.exists(entry["root"])
        assert entry["root"] not in command.private_binds or driver == "bwrap"

    async def failing_start_ssh(ctx, env, keys, options):
        calls.append({"root": options.root, "failed": True})
        raise RuntimeError("bad key")

    monkeypatch.setattr(gitwork.ssh, "start_ssh", failing_start_ssh)
    command = CommandSpec(environment={})
    stop, err = await git_ssh.bind_terminal_git_ssh(
        None, _DriverSandbox("local"), command, {"github.com": "ssh-ed25519 BAD"}
    )
    assert err is not None
    assert str(err) == "bad key"
    assert callable(stop)
    assert not os.path.exists(calls[-1]["root"])

async def test_sop_git_credentials_use_an_ephemeral_host_scoped_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise host-scoped relay behaviour for SOP Git credentials.

    The helper executable is a Python shebang shim so the real Git credential
    flow works on both POSIX and Windows without copying the Python binary.
    """
    for key in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITLAB_TOKEN",
        "GLAB_TOKEN",
        "CNB_TOKEN",
    ):
        monkeypatch.setenv(key, "inherited-must-not-leak")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    src = Path(__file__).resolve().parents[1] / "src"
    shim = tmp_path / "agentflow-helper-shim.py"
    shim_text = (
        "#!" + sys.executable.replace(os.sep, "/") + "\n"
        "import sys\n"
        f"sys.path.insert(0, {str(src).replace(os.sep, '/')!r})\n"
        "from hhcortex.runtime.git_credential_helper import run_git_helper_cli\n"
        "code = run_git_helper_cli(sys.argv[1:])\n"
        "sys.exit(0 if code is None else code)\n"
    )
    shim.write_text(shim_text, encoding="utf-8")
    if os.name == "posix":
        shim.chmod(0o755)
    monkeypatch.setattr(mcp_call, "_os_executable", lambda: str(shim))

    credentials = RunCredentials(
        git_http_credentials={
            "cnb.cool": GitHTTPExecutionCredential(
                host="cnb.cool",
                username="cnb",
                platform="other",
                token="fake-cnb-sop-secret",
            ),
            "hidden.example.org": GitHTTPExecutionCredential(
                host="hidden.example.org",
                token="hidden-sop-secret",
            ),
        }
    )
    script = (
        "import os, subprocess\n"
        "def fill(protocol, host):\n"
        "    p = subprocess.run(['git', 'credential', 'fill'], input='protocol=' + protocol + '\\nhost=' + host + '\\n\\n', text=True, capture_output=True)\n"
        "    return dict(line.split('=', 1) for line in p.stdout.splitlines() if '=' in line)\n"
        "for key in ['GH_TOKEN','GITHUB_TOKEN','GH_ENTERPRISE_TOKEN','GITLAB_TOKEN','GLAB_TOKEN','CNB_TOKEN','AGENTFLOW_GIT_TOKEN']:\n"
        "    assert not os.getenv(key), key\n"
        "c = fill('https', 'cnb.cool')\n"
        "assert c['username'] == 'cnb' and c['password'] == 'fake-cnb-sop-secret'\n"
        "assert fill('https', 'hidden.example.org')['password'] == 'hidden-sop-secret'\n"
        "for protocol, host in [('http', 'cnb.cool'), ('https', 'cnb.cool:444'), ('https', 'other.invalid')]:\n"
        "    assert not fill(protocol, host).get('password')\n"
        "print('BOUND_OK')\n"
        "print(c['password'])\n"
        "print('GATEWAY=' + os.environ['AGENTFLOW_SESSION_GATEWAY'])\n"
    )
    command = CommandSpec(
        argv=[sys.executable, "-c", script],
        provider="script",
        credential_bindings=[BIND_GIT],
    )
    out, err = await execute_local_command(None, str(workspace), command, credentials, None)
    assert err is None, err
    assert "BOUND_OK" in out
    assert "[redacted]" in out
    assert "fake-cnb-sop-secret" not in out
    gateway = ""
    for line in out.splitlines():
        if line.startswith("GATEWAY="):
            gateway = line[len("GATEWAY="):]
    assert gateway != ""
    assert not _relay_still_alive(gateway)
    for path in workspace.rglob("*"):
        if path.is_file() and path.name != "agentflow-helper":
            data = path.read_bytes()
            assert b"fake-cnb-sop-secret" not in data, str(path)

def _relay_still_alive(gateway: str) -> bool:
    request = urllib.request.Request(
        gateway,
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=1).close()
    except OSError:
        return False
    return True
