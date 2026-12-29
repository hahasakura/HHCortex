"""Step 7 runtime boundary tests: OpenCode, terminal, conversation sandbox, git.

- OpenCode variant matrix overlaps ``test_runtime_agentcli_core.py``.
- Terminal PTY cases skip when the platform has no ``pty.fork``; expiry/failed-PTY/identity checks overlap ``test_runtime_workspace_terminal.py``.
- Conversation sandbox proxy setup is adapted to a mocked Docker command runner on Windows.
- ZCode resume model protocol execution is skipped when ``python3`` or a POSIX wrapper cannot run; argument-shape checks stay portable.
- POSIX-only file-descriptor directory symlink cases are skipped.
- Bubblewrap SSH terminal binding is portable; session directories require POSIX ``/tmp``.
- Terminal command, no-credential-binding, unknown-driver and failed-PTY cases overlap existing terminal tests; overlay/sandbox identity cases are portable.
- Seatbelt profile, guard order, native override and host Docker context resolution are portable; macOS ``sandbox-exec`` and Docker daemon cases are skipped.

Platform adaptations:
- Windows has no ``/bin/sh`` or PTY; PTY and shell-driven cases skip. Fake Docker uses a Python dispatcher plus ``docker.cmd`` with a quoting adapter.
- Credential short-argv tests stay in ``test_runtime_agentcli_core.py``; here only the Python-not-covered matrix is added. POSIX process execution of OpenCode pseudo-binaries is limited to the portable ``prepare_*`` matrix; the real binary probe is mocked.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import SandboxProfile
from hhcortex.runtime import conversation_approval as ca
from hhcortex.runtime import conversation_sandbox as cs
from hhcortex.runtime import conversation_zcode as cz
from hhcortex.runtime import git_ssh
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import sandbox_process as sp
from hhcortex.runtime import workspace_terminal as wt
from hhcortex.runtime import workspace_terminal_sandbox as wts
from hhcortex.runtime.agent_cli import (
    AgentCLIOptions,
    apply_agent_cli_credential,
    host_agent_cli_home,
)
from hhcortex.runtime.agent_cli_opencode import (
    OPEN_CODE_APPROVAL_VERSION_ENV,
    prepare_open_code_command,
)
from hhcortex.runtime.cli_version import cli_version_from_output
from hhcortex.runtime.core import (
    CommandSpec,
    GitHTTPExecutionCredential,
    ProviderCredential,
    RunCredentials,
    SandboxRequirements,
)
from hhcortex.runtime.provider_agentcli import AgentCLICommandOptions, agent_cli_command
from hhcortex.runtime.sandbox_local import LocalSandbox
from hhcortex.runtime.sandbox_manager import ManagedSandbox
from hhcortex.runtime.workspace_terminal import TerminalPool
from hhcortex.runtime.workspace_terminal_sandbox import (
    _ensure_control_directory,
    remove_terminal_home,
    sandbox_terminal_command,
)

SH = shutil.which("sh")
POSIX = os.name == "posix"


# --- OpenCode CLI ---


def test_open_code_variant_follows_executing_binary(tmp_path: Path) -> None:
    """V1/V2 variant matrix; overlaps existing core tests."""
    for version, effort, model, variant in (
        ("1.19.6", "high", "agentflow/fixture-model", True),
        ("opencode v2.4.4", "high", "agentflow/fixture-model#high", False),
        ("no version", "high", "agentflow/fixture-model", True),
        ("opencode v2.4.4", "", "agentflow/fixture-model", False),
    ):
        base = [
            "opencode",
            "run",
            "--format",
            "json",
            "--thinking",
            "-m",
            "agentflow/fixture-model",
            "-s",
            "ses_fixture",
        ]
        if effort != "":
            base += ["--variant", effort]
        base += ["--file", "file.png", "--", "--variant"]
        command = CommandSpec(
            argv=base,
            provider="opencode",
            agent_cli=AgentCLIOptions(model="fixture-model", effort=effort),
            environment={},
        )
        prepared = prepare_open_code_command(
            command, lambda version=version: cli_version_from_output("opencode", version)
        )
        want = [
            "opencode",
            "run",
            "--format",
            "json",
            "--thinking",
            "-m",
            model,
            "-s",
            "ses_fixture",
        ]
        if variant:
            want += ["--variant", effort]
        want += ["--file", "file.png", "--", "--variant"]
        assert prepared.argv == want


async def test_docker_open_code_variant_probes_command_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docker probe argument contract (no real daemon)."""
    calls: list[list[str]] = []

    class FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"opencode v2.4.4\n", b""

    class FakeSandbox(sd.DockerSandbox):
        name = "hhcortex-opencode-test"

        def toolchain_exec_env(self) -> list[str]:
            return []

    async def fake_subproc(*args: Any, **kwargs: Any) -> Any:
        calls.append([str(a) for a in args])
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subproc)
    sandbox = FakeSandbox(
        name="hhcortex-opencode-test",
        profile=SandboxProfile(
            environment={"PATH": "/image/bin", "SECRET_FIXTURE": "profile-secret"}
        ),
    )
    command = agent_cli_command(
        "opencode",
        AgentCLICommandOptions(binary="/mounted/opencode", model="fixture", effort="high"),
    )
    command.working_dir = "/conversation/ws"
    command.environment = {"PATH": "/selected/bin", "AGENTFLOW_CLI_API_KEY": "fixture-key"}
    from hhcortex.runtime.agent_cli_opencode import open_code_version

    version = await open_code_version(sandbox, None, command, "/fallback/bin")
    assert version == "2.4.4"
    assert len(calls) == 1
    args = calls[0]
    assert args[0] == "docker" and args[1] == "exec"
    joined = "\n".join(args)
    for wanted in (
        "PATH=/selected/bin",
        "AGENTFLOW_RUNTIME_CLI_PATH=/fallback/bin",
        "hhcortex-opencode-test",
        "/conversation/ws",
        "/mounted/opencode",
    ):
        assert wanted in joined, (wanted, args)
    assert "fixture-key" not in joined
    assert "profile-secret" not in joined
    prepared = prepare_open_code_command(command, lambda: version)
    assert "agentflow/fixture#high" in prepared.argv
    assert "--variant" not in prepared.argv


def test_open_code_v2_conversation_keeps_approval(tmp_path: Path) -> None:
    for version in ("1.19.6", "2.4.4"):
        root = tmp_path / version
        (root / "home").mkdir(parents=True)
        command = agent_cli_command(
            "opencode", AgentCLICommandOptions(model="fixture", prompt="reply", chat=True)
        )
        original = ca.install_conversation_approval(str(root), "opencode", command)
        prepared = prepare_open_code_command(original, lambda version=version: version)
        if version == "2.4.4":
            assert "--standalone" in prepared.argv
            assert prepared.environment[OPEN_CODE_APPROVAL_VERSION_ENV] == "2"
        else:
            assert prepared.argv == original.argv
            assert prepared.environment[OPEN_CODE_APPROVAL_VERSION_ENV] == "1"
        assert "agentflow/fixture" in " ".join(prepared.argv)
        assert "--variant" not in prepared.argv


# --- Workspace terminal ---


@pytest.mark.skipif(wt._pty is None, reason="PTY unavailable on this platform")
async def test_workspace_terminal_real_pty_and_scope(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    import os as _os

    _os.environ["AGENTFLOW_TEST_SECRET"] = "do-not-inherit"
    pool = TerminalPool()
    opened = await pool.handle(
        str(workspace),
        "run:1",
        {"operation": "open", "expires_at": _future_iso()},
    )
    try:
        foreign = None
        try:
            await pool.handle(
                str(workspace),
                "run:2",
                {"operation": "input", "id": opened.id, "data": "pwd\n"},
            )
        except RuntimeError as exc:
            foreign = exc
        assert foreign is not None
        await pool.handle(
            str(workspace),
            "run:1",
            {"operation": "resize", "id": opened.id, "cols": 120, "rows": 40},
        )
        command = (
            "mkdir child; cd child; printf 'persistent-terminal' > note.txt; "
            "printf '%s' \"$AGENTFLOW_TEST_SECRET\" > secret.txt\n"
        )
        await pool.handle(
            str(workspace),
            "run:1",
            {"operation": "input", "id": opened.id, "data": command},
        )
        deadline = time.time() + 3
        note = workspace / "child" / "note.txt"
        while time.time() < deadline:
            if note.exists() and note.read_text(encoding="utf-8", errors="replace") == "persistent-terminal":
                break
            await asyncio.sleep(0.02)
        assert note.read_text(encoding="utf-8", errors="replace") == "persistent-terminal"
        secret = workspace / "child" / "secret.txt"
        assert secret.exists() and secret.read_bytes() == b""
        await pool.handle(
            str(workspace),
            "run:1",
            {"operation": "input", "id": opened.id, "data": "pwd\n"},
        )
        output = b""
        while time.time() < deadline:
            result = await pool.handle(
                str(workspace),
                "run:1",
                {"operation": "read", "id": opened.id},
            )
            output += result.data
            if str(workspace / "child").encode() in output:
                break
            await asyncio.sleep(0.02)
        assert str(workspace / "child").encode() in output
        pool.close_scope("run:1")
        with pytest.raises(RuntimeError):
            await pool.handle(
                str(workspace),
                "run:1",
                {"operation": "read", "id": opened.id},
            )
    finally:
        pool.close_scope("run:1")


@pytest.mark.skipif(wt._pty is None, reason="PTY unavailable on this platform")
async def test_workspace_terminal_expires_even_when_polled(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    pool = TerminalPool()
    released: list[int] = []
    expires = _future_iso(seconds=1.2)
    opened = await pool.handle(
        str(workspace),
        "expiring:1",
        {"operation": "open", "expires_at": expires},
        lambda: released.append(1),
    )
    try:
        deadline = time.time() + 2
        while time.time() < deadline and not released:
            await asyncio.sleep(0.05)
        assert released == [1]
        with pytest.raises(RuntimeError):
            await pool.handle(
                str(workspace / "other"),
                "expiring:1",
                {"operation": "read", "id": opened.id},
            )
    finally:
        pool.close_scope("expiring:1")


def _future_iso(seconds: float = 60.0) -> str:
    import datetime as dt

    return (dt.datetime.now(tz=dt.UTC) + dt.timedelta(seconds=seconds)).isoformat()


# --- Conversation sandbox ---


async def test_conversation_cli_setup_uses_sandbox_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "")
    calls: list[list[str]] = []
    setup_args: list[str] = []

    async def fake_run(ctx: Any, argv: list[str], timeout: float | None = None) -> tuple[int, bytes]:
        calls.append(list(argv))
        joined = "\n".join(argv)
        if "id -u; id -g" in joined:
            return 0, b"1000\n1000\n"
        if any("hhcortex-cli-available" in a for a in argv):
            return 127, b""
        if any("hhcortex-cli-setup" in a for a in argv):
            setup_args.extend(argv)
            return 0, b""
        if any("hhcortex-cli-verify" in a for a in argv):
            return 0, b"/opt/hhcortex/conversation-cli/.local/bin/agy\n"
        return 0, b""

    monkeypatch.setattr(cs, "_run_command", fake_run)
    sandbox = sd.DockerSandbox(
        name="workspace",
        profile=SandboxProfile(
            environment={
                "HTTPS_PROXY": "http://proxy.example.test:3128",
                "no_proxy": "localhost",
                "BASH_ENV": "/workspace/profile.sh",
            }
        ),
    )
    path = await cs.ensure_conversation_cli(None, sandbox, "agy", "/workspace/home")
    assert path == "/opt/hhcortex/conversation-cli/.local/bin/agy"
    assert len(calls) == 4
    for option in ("HTTPS_PROXY=http://proxy.example.test:3128", "no_proxy=localhost"):
        assert option in setup_args, setup_args
    assert not any(item.startswith("BASH_ENV=") for item in setup_args)


@pytest.mark.skipif(os.name != "posix", reason="Go script installer retry uses POSIX sh/curl/bash")
def test_conversation_script_installer_retries_download(tmp_path: Path) -> None:
    """Installer retry; skipped on Windows when no POSIX shell toolchain is available."""
    import subprocess

    script = cs.script_cli_installer("https://example.test/install.sh")
    for fail, want_code, want_installed in (("once", 0, 1), ("always", 35, 0)):
        marker = tmp_path / "first-attempt"
        if marker.exists():
            marker.unlink()
        env = dict(os.environ)
        env["HHCORTEX_TEST_DOWNLOAD_MARKER"] = str(marker)
        env["HHCORTEX_TEST_DOWNLOAD_FAILURE"] = fail
        prefix = """"
curl() {
  set -eu
  while [ "$#" -gt 0 ]; do
    case "$1" in -o) output=$2; shift ;; esac
    shift
  done
  echo "download attempted" >&2
  if [ -e "$HHCORTEX_TEST_DOWNLOAD_MARKER" ] && [ "$HHCORTEX_TEST_DOWNLOAD_FAILURE" = once ]; then
    printf '%s' complete > "$output"
    exit 0
  fi
  touch "$HHCORTEX_TEST_DOWNLOAD_MARKER"
  printf '%s' incomplete > "$output"
  echo "curl: (35) SSL routines::wrong version number" >&2
  exit 35
}
bash() {
  echo "installer invoked"
  for installer do :; done
  test "$(cat "$installer")" = complete
}
"""
        proc = subprocess.run(
            [SH or "sh", "-ec", prefix + "\n" + script],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        output = proc.stdout + proc.stderr
        assert output.count("download attempted") == 2, output
        ran = output.count("installer invoked")
        assert ran == want_installed, (fail, output)
        assert proc.returncode == want_code, (fail, proc.returncode, output)


# --- ZCode conversation ---


def test_zcode_conversation_reselects_model_without_replacing_journal(
    tmp_path: Path,
) -> None:
    """Model reselection; execution requires POSIX python3/sh and is skipped elsewhere."""
    if shutil.which("python3") is None or not POSIX:
        pytest.skip("requires POSIX python3 wrapper execution")
    import subprocess

    for rejected in (False, True):
        root = tmp_path / ("rejected" if rejected else "selected")
        root.mkdir()
        fake = root / "fake-zcode"
        fake.write_text(
            """#!/usr/bin/env python3
import json, os, sys
home = os.environ["HOME"]
assert "ZCODE_BASE_URL" not in os.environ
if sys.argv[1:] == ["app-server", "--stdio"]:
    source = os.environ["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"]
    with open(source) as f:
        assert json.load(f)["config"]["defaultModelSelection"]["modelId"] == "new/model$literal"
    for line in sys.stdin:
        req = json.loads(line)
        assert req["params"]["sessionId"] == "sess_original"
        if req["method"] == "session/resume":
            assert req["params"]["toolDenylist"] == ["Bash", "Write"]
            result = {"settings": {"model": {"current": {"providerId": "agentflow", "modelId": "old-model"}, "available": [{"ref": {"providerId": "agentflow", "modelId": "new/model$literal"}, "reasoning": {"defaultLevel": "none", "levels": [{"value": "none"}]}}]}}}
        elif req["method"] == "session/setModel":
            if os.environ.get("TEST_REJECT"):
                print(json.dumps({"id": req["id"], "error": {"message": "secret-from-protocol-error"}}), flush=True)
                continue
            assert req["params"]["model"] == {"providerId": "agentflow", "modelId": "new/model$literal", "options": {"reasoningLevel": "none"}}
            assert req["params"]["persistAsWorkspaceLastUsed"] is False
            with open(home + "/selected.json", "w") as f:
                json.dump(req["params"]["model"], f)
            result = {"settings": {"model": {"current": req["params"]["model"]}}}
        else:
            raise AssertionError("unexpected protocol method")
        print(json.dumps({"id": req["id"], "result": result}), flush=True)
else:
    assert sys.argv[1:] == ["--resume", "sess_original", "--disallowed-tools", "Bash Write", "--prompt", "literal $HOME `command` prompt"]
    with open(os.environ["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"]) as f:
        assert json.load(f)["config"]["defaultModelSelection"]["modelId"] == "new/model$literal"
    with open(home + "/selected.json") as f:
        assert json.load(f)["modelId"] == "new/model$literal"
    with open(home + "/prompt-ran", "w") as f:
        f.write("resumed original session")
""",
            encoding="utf-8",
        )
        fake.chmod(0o700)
        home = root / "home"
        home.mkdir()
        journal = home / "native-journal"
        journal.write_text("original native history", encoding="utf-8")
        (root / "zcode-resume-model.py").write_bytes(cz.conversation_zcode_resume_script())
        native = [
            str(fake),
            "--resume",
            "sess_original",
            "--disallowed-tools",
            "Bash Write",
            "--prompt",
            "literal $HOME `command` prompt",
        ]
        bound, env = apply_agent_cli_credential(
            "zcode",
            ProviderCredential(api_key="fixture-key"),
            AgentCLIOptions(model="new/model$literal"),
            host_agent_cli_home(str(home)),
            str(home),
            native,
        )
        argv = cz.conversation_zcode_resume_argv(str(root), native, bound)
        proc_env = dict(os.environ)
        proc_env["HOME"] = str(home)
        proc_env["ZCODE_BASE_URL"] = "host-setting"
        proc_env.update(env)
        if rejected:
            proc_env["TEST_REJECT"] = "1"
        proc = subprocess.run(argv, check=False, env=proc_env, capture_output=True, text=True, timeout=20)
        if rejected:
            assert proc.returncode != 0, proc.stdout + proc.stderr
        else:
            assert proc.returncode == 0, proc.stdout + proc.stderr
        prompt_ran = (home / "prompt-ran").exists()
        assert prompt_ran != rejected
        combined = proc.stdout + proc.stderr
        assert "secret-from-protocol-error" not in combined
        assert journal.read_text(encoding="utf-8") == "original native history"
        leftovers = [
            p.name
            for p in (home / ".zcode" / "v2").glob("provider_config.*.json")
        ] if (home / ".zcode" / "v2").exists() else []
        assert not any("preflight-" in name for name in leftovers)
        assert leftovers == []


def test_zcode_conversation_new_session_does_not_run_model_preparation(tmp_path: Path) -> None:
    native = ["zcode", "--prompt", "first turn"]
    bound = ["sh", "-c", "bound command"]
    assert cz.conversation_zcode_resume_argv(str(tmp_path), native, bound) == bound


# --- Git index lock and SSH terminal ---


@pytest.mark.skipif(os.name != "posix", reason="fd directory symlinks require POSIX /proc")
def test_fd_dir_holds_file(tmp_path: Path) -> None:
    from hhcortex.runtime.git_isolation import _fd_dir_holds_file

    root = tmp_path / "root"
    root.mkdir()
    lock_path = root / "index.lock"
    lock_path.write_bytes(b"")
    lock = os.lstat(lock_path)
    other = root / "other"
    other.write_bytes(b"")
    alias = root / "alias.lock"
    os.link(lock_path, alias)

    def fd_dir(*targets: str) -> str:
        directory = tmp_path / f"fd-{len(list(tmp_path.iterdir()))}"
        directory.mkdir()
        for index, target in enumerate(targets):
            os.symlink(target, directory / str(index))
        return str(directory)

    for name, targets, want in (
        ("empty", (), False),
        ("pipes-sockets", ("pipe:[123]", "socket:[456]", "anon_inode:[eventfd]"), False),
        ("other-file", (str(other),), False),
        ("dangling", (str(root / "gone"),), False),
        ("same-path", ("pipe:[1]", str(other), str(lock_path)), True),
        ("same-inode-alt", (str(alias),), True),
    ):
        assert _fd_dir_holds_file(fd_dir(*targets), str(lock_path), lock) is want, name
    missing = tmp_path / "missing" / "fd"
    with pytest.raises(FileNotFoundError):
        _fd_dir_holds_file(str(missing), str(lock_path), lock)


def test_bwrap_private_binds_reach_only_their_process(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    base, err = sp.bwrap_args_command(str(workspace), SandboxRequirements())
    assert err is None
    owner = sp.bwrap_private_binds(base, ["/tmp/lf-term-ssh-1"], "")
    assert owner[-1] == "--"
    assert owner[-4:-1] == ["--bind", "/tmp/lf-term-ssh-1", "/tmp/lf-term-ssh-1"]
    assert owner.index("/tmp/lf-term-ssh-1") > owner.index("/tmp") >= 0
    other = sp.bwrap_private_binds(base, [], "")
    assert "/tmp/lf-term-ssh-1" not in other
    args = ["--tmpfs", "/tmp"]
    assert sp.bwrap_private_binds(args, [], "/tmp/managed") == args


async def test_terminal_git_ssh_without_private_filesystem_offers_no_key(
    tmp_path: Path,
) -> None:
    keys = {"git@git.example.org:team/app.git": "pem"}
    for driver in ("docker", "seatbelt"):
        command = CommandSpec(environment={})
        stop, err = await git_ssh.bind_terminal_git_ssh(
            None, _DriverSandbox(driver, str(tmp_path)), command, keys
        )
        assert err is None and callable(stop)
        stop()
        assert command.environment["GIT_SSH_COMMAND"] == git_ssh.TERMINAL_GIT_SSH_UNAVAILABLE
        assert command.private_binds == []
        assert not any(
            key.startswith("GIT_CONFIG_") or "BEGIN" in value
            for key, value in command.environment.items()
        )


@pytest.mark.skipif(
    not POSIX or not os.path.isdir("/tmp"), reason="terminal SSH sessions require /tmp"
)
async def test_terminal_git_ssh_agent_stays_out_of_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    keys = {"github.com": "ssh-ed25519 AAAA"}
    for driver in ("local", "bwrap"):
        sandbox = LocalSandbox(id="sb", workspace=str(workspace), driver=driver)
        command = CommandSpec(environment={})

        class FakeSession:
            def close(self) -> None:
                return None

        async def fake_start(ctx, env, keys, options):
            root = options.root
            info = os.lstat(root)
            assert stat.S_IMODE(info.st_mode) == 0o700
            assert not root.startswith(str(workspace))
            assert "/tmp/lf-term-ssh-" in root
            return FakeSession()

        from hhcortex import gitwork

        monkeypatch = pytest.MonkeyPatch()
        if not hasattr(gitwork, "ssh") or not hasattr(gitwork.ssh, "start_ssh"):
            monkeypatch.undo()
            pytest.skip("gitwork.ssh.start_ssh unavailable")
        monkeypatch.setattr(gitwork.ssh, "start_ssh", fake_start)
        try:
            stop, err = await git_ssh.bind_terminal_git_ssh(None, sandbox, command, keys)
        finally:
            monkeypatch.undo()
        assert err is None and callable(stop)
        if driver == "bwrap":
            assert len(command.private_binds) == 1
        else:
            assert command.private_binds == []
        stop()
        assert not any(
            path for path in Path("/tmp").glob("lf-term-ssh-*")
            if str(workspace) in str(path)
        )


class _DriverSandbox:
    def __init__(self, driver: str, workspace: str = "") -> None:
        self._driver = driver
        self._workspace = workspace

    def driver(self) -> str:
        return self._driver

    def workspace(self) -> str:
        return self._workspace


# --- Terminal sandbox and conversation Seatbelt ---


async def test_workspace_terminal_without_credentials_does_not_bind_sandbox_git(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    credentials = RunCredentials(
        git_http_credentials={
            "github.com": GitHTTPExecutionCredential(
                host="github.com", username="x", platform="github", token="run-owner-fixture"
            )
        }
    )
    inner = LocalSandbox(workspace=str(workspace))
    sandbox = ManagedSandbox(
        sandbox=inner,
        workspace=str(workspace),
        credentials=credentials,
        slots=asyncio.Semaphore(1),
    )
    cmd, home = await sandbox_terminal_command(None, sandbox)
    try:
        env = cmd.environment if isinstance(cmd.environment, list) else [
            f"{key}={value}" for key, value in cmd.environment.items()
        ]
        for item in env:
            key, _, value = item.partition("=")
            if key in ("AGENTFLOW_SESSION_GATEWAY", "AGENTFLOW_GIT_HOSTS") and value != "":
                raise AssertionError(f"terminal inherited run git binding: {item}")
    finally:
        remove_terminal_home(home)


class _UnsupportedSandbox:
    def __init__(self, workspace: str) -> None:
        self.workspace = workspace

    def id(self) -> str:
        return "unsupported"

    async def exec(self, ctx: Any, command: Any, sink: Any) -> Any:
        raise AssertionError("terminal must not fall back to Exec")

    async def close(self, ctx: Any = None) -> None:
        return None


async def test_workspace_terminal_rejects_unknown_driver_without_releasing_caller(
    tmp_path: Path,
) -> None:
    pool = TerminalPool()
    released: list[int] = []
    with pytest.raises(RuntimeError, match="不能降级为宿主机终端"):
        await pool.handle_sandbox(
            None,
            _UnsupportedSandbox(str(tmp_path)),
            "run:1",
            {"operation": "open"},
            lambda: released.append(1),
        )
    assert released == []
    assert not pool.has_scope("run:1")


def test_configure_process_conversation_sandbox_allows_seatbelt_and_bwrap(
    tmp_path: Path,
) -> None:
    for driver in ("bwrap", "seatbelt"):
        root = tmp_path / f"root-{driver}"
        workspace = tmp_path / f"ws-{driver}"
        workspace.mkdir()
        sandbox = sp.ProcessSandbox(id="conv-" + driver, driver=driver, workspace=str(workspace))
        asyncio.run(cs.configure_conversation_sandbox(None, sandbox, str(root)))
        assert sandbox.requirements.conversation_root == os.path.abspath(str(root))
        for sub in ("ws", "home"):
            assert (root / sub).is_dir()
    with pytest.raises(ValueError):
        asyncio.run(
            cs.configure_conversation_sandbox(
                None,
                sp.ProcessSandbox(driver="other", workspace=str(tmp_path)),
                str(tmp_path / "root-other"),
            )
        )


def test_seatbelt_profile_conversation_home_and_guard_order(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    profile, err = sp.seatbelt_profile_command(
        str(workspace), SandboxRequirements(conversation_root=str(root))
    )
    assert err is None
    from hhcortex.gofmt import go_quote

    home_rule = "(allow file-write* (subpath " + go_quote(os.path.abspath(str(root / "home")))
    home_index = profile.find(home_rule)
    assert home_index >= 0, profile
    parents, files = cs.conversation_guard_paths(str(root))
    for guarded in [*parents, *files]:
        for variant in sp.seatbelt_path_variants(guarded):
            deny = "(deny file-write* (literal " + go_quote(variant) + "))"
            index = profile.find(deny)
            assert index >= 0, deny
            assert index > home_index, (deny, "guard appeared before home allow")


def test_ensure_conversation_cli_resolves_native_binary_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = sys.executable
    monkeypatch.setenv("AGENTFLOW_CODEBUDDY_BIN", fake)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    sandbox = sp.ProcessSandbox(driver="seatbelt", workspace=str(tmp_path))
    got = asyncio.run(cs.ensure_conversation_cli(None, sandbox, "codebuddy", str(tmp_path / "home")))
    assert got == fake


def test_process_sandbox_resolves_host_docker_context_when_home_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    host_home = tmp_path / "hosthome"
    docker_dir = host_home / ".docker"
    summary = hashlib.sha256(b"colima").hexdigest()
    meta = docker_dir / "contexts" / "meta" / summary
    meta.mkdir(parents=True)
    (docker_dir / "config.json").write_text('{"currentContext":"colima"}', encoding="utf-8")
    (meta / "meta.json").write_text(
        '{"Name":"colima","Endpoints":{"docker":{"Host":"unix:///tmp/test-colima.sock"}}}',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("USERPROFILE", str(host_home))
    monkeypatch.setenv("DOCKER_HOST", "")
    monkeypatch.setenv("DOCKER_CONFIG", "")
    monkeypatch.setenv("DOCKER_CONTEXT", "")
    sandbox = sp.ProcessSandbox(id="p", workspace=str(tmp_path), driver="bwrap", binary="/bin/echo")
    base = [f"{k}={v}" for k, v in os.environ.items()]
    isolated = CommandSpec(argv=["echo"]).with_private_home_dir(str(tmp_path / "home"))
    cmd, err = sandbox.command(None, isolated, base)
    assert err is None
    assert sp.lookup_env_slice(cmd["env"], "DOCKER_HOST") == "unix:///tmp/test-colima.sock"
    explicit = CommandSpec(
        argv=["echo"],
        environment={"HOME": str(tmp_path / "home2"), "DOCKER_HOST": "unix:///custom.sock"},
    )
    cmd, err = sandbox.command(None, explicit, base)
    assert err is None and sp.lookup_env_slice(cmd["env"], "DOCKER_HOST") == "unix:///custom.sock"
    same = CommandSpec(argv=["echo"])
    cmd, err = sandbox.command(None, same, base)
    assert err is None and sp.lookup_env_slice(cmd["env"], "DOCKER_HOST") == ""
    with_cfg = CommandSpec(
        argv=["echo"],
        environment={"HOME": str(tmp_path / "home3"), "DOCKER_CONFIG": "/custom/docker"},
    )
    cmd, err = sandbox.command(None, with_cfg, base)
    assert err is None and sp.lookup_env_slice(cmd["env"], "DOCKER_HOST") == ""


async def test_workspace_environment_identity_stable_and_changes_with_environment(
    tmp_path: Path,
) -> None:
    """Changes-with-environment checks; local identity has no POSIX device/inode on Windows."""
    if os.name != "posix":
        pytest.skip("workspace filesystem identity unavailable on win32")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first = await wts.filesystem_environment_identity(str(workspace), "local", {"FLAG": "one"})
    second = await wts.filesystem_environment_identity(str(workspace), "local", {"FLAG": "one"})
    third = await wts.filesystem_environment_identity(str(workspace), "local", {"FLAG": "two"})
    assert first == second
    assert third != first
    assert "two" not in third


def test_terminal_home_cleanup_does_not_follow_workspace_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    home = _ensure_control_directory(str(workspace), "private-home", "terminal-test")
    outside_home = outside / "terminal-test"
    outside_home.mkdir()
    (outside_home / "keep").write_text("keep", encoding="utf-8")
    parent = Path(home).parent
    parent.rename(str(parent) + "-moved")
    try:
        os.symlink(str(outside), str(parent), target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    try:
        remove_terminal_home(str(home))
    except RuntimeError:
        pass
    assert (outside_home / "keep").read_text(encoding="utf-8") == "keep"


async def test_workspace_terminal_sandbox_failed_pty_keeps_caller_release(
    tmp_path: Path,
) -> None:
    if wt._pty is not None and os.name == "posix":
        pytest.skip("real PTY exists on this platform")
    pool = TerminalPool()
    released: list[int] = []
    sandbox = sp.ProcessSandbox(
        workspace=str(tmp_path),
        driver="seatbelt",
        binary=str(tmp_path / "missing-sandbox-launcher"),
    )
    with pytest.raises(RuntimeError):
        await pool.handle_sandbox(
            None,
            sandbox,
            "run:1",
            {"operation": "open"},
            lambda: released.append(1),
        )
    assert released == []
    assert not pool.has_scope("run:1")


def test_workspace_terminal_docker_command_stays_in_same_container(
    tmp_path: Path,
) -> None:
    sandbox = sd.DockerSandbox(
        name="existing-run-container",
        profile=SandboxProfile(environment={"SOP_ENV_MARKER": "container-env"}),
    )
    from hhcortex.runtime.workspace_terminal_sandbox import docker_terminal_command

    command = CommandSpec(
        argv=["/bin/sh", "-i"],
        environment={"HOME": "/workspace/.agentflow/private-home/terminal-test"},
    )
    terminal = docker_terminal_command(sandbox, command)
    joined = "\n".join(terminal.argv)
    for want in (
        "exec\n-it",
        "existing-run-container",
        "cd /workspace",
        "/bin/sh\n-i",
        "SOP_ENV_MARKER=container-env",
        "HOME=/workspace/.agentflow/private-home/terminal-test",
    ):
        assert want in joined, (want, joined)
    for item in terminal.environment:
        assert not item.startswith(("AGENTFLOW_DATABASE_URL=", "OPENAI_API_KEY="))


# ---------------------------------------------------------------------------
# Step 7 remaining coverage: not-ported notes preserved in docstrings
# ---------------------------------------------------------------------------

# End of Step 7 remaining boundary ports.
