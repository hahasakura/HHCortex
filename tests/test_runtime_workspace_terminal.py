"""Interactive terminal pool and sandbox terminal command tests."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex.runtime import workspace_terminal as wt
from hhcortex.runtime.core import CommandSpec
from hhcortex.runtime.workspace_terminal import (
    TerminalGitCredentials,
    TerminalPool,
    TerminalResult,
    terminal_size,
    terminal_ttl,
)
from hhcortex.runtime.workspace_terminal_sandbox import (
    TerminalCommand,
    docker_terminal_command,
    docker_workspace_exec_argv,
    drop_shell_login_flag,
    filesystem_environment_identity,
    remove_terminal_home,
    sandbox_terminal_command_with_binding,
    terminal_base_environment,
)


def _symlink(target: str | Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


class FakeLocalSandbox:
    def __init__(self, workspace: str) -> None:
        self.workspace = workspace
        self.commands: list[tuple[CommandSpec, list[str]]] = []

    def driver(self) -> str:
        return "local"

    def id(self) -> str:
        return "fake-local"

    def command(self, ctx, command: CommandSpec, base: list[str]):
        self.commands.append((command, list(base)))
        env = list(base)
        for key, value in (command.environment or {}).items():
            env.append(f"{key}={value}")
        return {"argv": list(command.argv), "env": env, "cwd": self.workspace}


class FakeDockerSandbox:
    def __init__(self, workspace: str, name: str = "existing-run-container") -> None:
        self.workspace = workspace
        self.name = name
        self.profile = SimpleNamespace(environment={"SOP_ENV_MARKER": "container-env"})
        self.reserved = 0
        self.released = 0

    def driver(self) -> str:
        return "docker"

    def id(self) -> str:
        return "docker-id"

    def reserve_terminal(self):
        self.reserved += 1

        def release() -> None:
            self.released += 1

        return release


class UnsupportedSandbox:
    def __init__(self, workspace: str) -> None:
        self.workspace = workspace

    def id(self) -> str:
        return "unsupported"

    def exec(self, ctx, spec, sink):
        raise RuntimeError("must not execute")


def test_terminal_ttl_and_size() -> None:
    assert terminal_ttl({"operation": "open"}) == wt.TERMINAL_DEFAULT_TTL
    assert terminal_ttl({"operation": "open", "expires_at": None}) == wt.TERMINAL_DEFAULT_TTL
    assert terminal_ttl({"operation": "open", "expires_at": "0001-01-01T00:00:00Z"}) == wt.TERMINAL_DEFAULT_TTL
    future = dt.datetime.now(tz=dt.UTC) + dt.timedelta(seconds=5)
    ttl = terminal_ttl({"operation": "open", "expires_at": future.isoformat()})
    assert 0 < ttl <= wt.TERMINAL_DEFAULT_TTL
    past = dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=5)
    with pytest.raises(RuntimeError):
        terminal_ttl({"operation": "open", "expires_at": past})
    assert terminal_size({"cols": 120, "rows": 40}) == {"Cols": 120, "Rows": 40, "X": 0, "Y": 0}


def test_terminal_result_wire_round_trip() -> None:
    result = TerminalResult(id="abc", data=b"hello", exited=True)
    wire = result.to_wire()
    assert wire == {"id": "abc", "data": "aGVsbG8=", "exited": True}
    restored = TerminalResult.from_wire(wire)
    assert restored == result
    empty = TerminalResult(id="x")
    assert empty.to_wire() == {"id": "x", "exited": False}
    assert TerminalResult.from_wire({"id": "r", "data": "", "exited": False}) == TerminalResult(id="r")
    creds = TerminalGitCredentials(https={"github.com": object()}, ssh_keys={"github.com": "key"})
    assert creds.HTTPS is creds.https
    assert creds.SSHKeys is creds.ssh_keys


async def test_terminal_pool_rejects_expired_open_before_sandbox(tmp_path: Path) -> None:
    pool = TerminalPool()
    past = dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=1)
    with pytest.raises(RuntimeError):
        await pool.handle_sandbox(
            None,
            UnsupportedSandbox(str(tmp_path)),
            "scope",
            {"operation": "open", "expires_at": past},
        )
    assert not pool.has_scope("scope")


async def test_terminal_pool_unknown_driver_does_not_release_or_retain(tmp_path: Path) -> None:
    pool = TerminalPool()
    releases: list[int] = []
    with pytest.raises(RuntimeError, match="不能降级为宿主机终端"):
        await pool.handle_sandbox(
            None,
            UnsupportedSandbox(str(tmp_path)),
            "run:1",
            {"operation": "open"},
            lambda: releases.append(1),
        )
    assert releases == []
    assert not pool.has_scope("run:1")
    private_home = tmp_path / ".agentflow" / "private-home"
    assert not private_home.exists() or not any(private_home.iterdir())


async def test_terminal_pool_non_open_missing_session_and_close_scope() -> None:
    pool = TerminalPool()
    with pytest.raises(RuntimeError):
        await pool.handle_sandbox(
            None,
            None,
            "scope",
            {"operation": "read", "id": "missing"},
        )
    pool.close_scope("nothing")
    assert not pool.has_scope("nothing")


async def test_handle_sandbox_with_git_releases_reservation_on_open_failure(tmp_path: Path) -> None:
    pool = TerminalPool()
    sb = FakeDockerSandbox(str(tmp_path / "missing"))
    releases: list[int] = []
    with pytest.raises(RuntimeError, match="工作区不可用"):
        await pool.handle_sandbox_with_git(
            None,
            sb,
            "scope",
            {"operation": "open"},
            lambda: releases.append(1),
        )
    assert sb.reserved == 1
    assert sb.released == 1
    assert releases == []
    assert not pool.has_scope("scope")


def test_docker_terminal_command_args_and_host_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/docker.sock")
    monkeypatch.setenv("LEAK_SECRET", "do-not-pass")
    sandbox = FakeDockerSandbox(str(tmp_path))
    command = CommandSpec(
        argv=["/bin/sh", "-lc", "echo hi"],
        environment={"HOME": "/workspace/.agentflow/private-home/terminal-test"},
    )
    terminal = docker_terminal_command(sandbox, command)
    assert isinstance(terminal, TerminalCommand)
    assert terminal.argv[0] == "docker"
    assert terminal.argv[1] == "exec"
    assert terminal.argv[2] == "-it"
    pairs = [terminal.argv[i + 1] for i, item in enumerate(terminal.argv) if item == "-e"]
    assert "SOP_ENV_MARKER=container-env" in pairs
    assert "HOME=/workspace/.agentflow/private-home/terminal-test" in pairs
    name_index = terminal.argv.index("existing-run-container")
    assert terminal.argv[name_index + 1] == "sh"
    assert terminal.argv[name_index + 2] == "-lc"
    launch = terminal.argv[name_index + 3]
    assert "exec \"$0\" \"$@\"" in launch
    assert "cd /workspace" in launch
    assert terminal.argv[name_index + 4 :] == ["/bin/sh", "-c", "echo hi"]
    host_keys = {item.split("=", 1)[0] for item in terminal.environment}
    assert "DOCKER_HOST" in host_keys
    assert "LEAK_SECRET" not in host_keys
    assert not any("LEAK_SECRET" in item for item in terminal.environment)
    assert "SOP_ENV_MARKER=container-env" not in terminal.environment


def test_drop_shell_login_flag_and_docker_target_argv() -> None:
    assert drop_shell_login_flag([]) == []
    assert drop_shell_login_flag(["git", "-lc", "status"]) == ["git", "-lc", "status"]
    assert drop_shell_login_flag(["sh", "-lc", "echo"]) == ["sh", "-c", "echo"]
    assert drop_shell_login_flag(["/bin/bash", "-cl", "echo"]) == ["/bin/bash", "-c", "echo"]
    assert drop_shell_login_flag(["zsh", "-l", "--login", "-c", "echo"]) == ["zsh", "-c", "echo"]
    target = docker_workspace_exec_argv([])
    assert target[:2] == ["sh", "-lc"]
    assert target[-1].endswith("pwd")
    argv = docker_workspace_exec_argv(["bash", "-lc", "echo ok"])
    assert argv[0] == "sh" and argv[1] == "-lc"
    assert "exec \"$0\" \"$@\"" in argv[2]
    assert argv[3:] == ["bash", "-c", "echo ok"]


def test_terminal_base_environment() -> None:
    env = terminal_base_environment("/tmp/home")
    assert any(item == "HOME=/tmp/home" for item in env)
    assert any(item == "TERM=xterm-256color" for item in env)
    assert any(item == "LANG=C.UTF-8" for item in env)
    assert any(item.startswith("PATH=") for item in env)


async def test_sandbox_terminal_command_with_binding_local(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sandbox = FakeLocalSandbox(str(workspace))
    cmd, home = await sandbox_terminal_command_with_binding(None, sandbox)
    try:
        assert isinstance(cmd, TerminalCommand)
        assert cmd.argv[:2] == ["/bin/sh", "-c"]
        assert home.startswith(str(workspace / ".agentflow" / "private-home" / "terminal-"))
        assert os.path.isdir(home)
        command, base = sandbox.commands[-1]
        assert any(item == f"HOME={home}" for item in base)
        assert command.environment["HOME"] == home
        assert command.environment["TERM"] == "xterm-256color"
        assert command.environment["LANG"] == "C.UTF-8"
        assert command.environment["AGENTFLOW_TERMINAL_ID"] == os.path.basename(home)
        assert command.environment["AGENTFLOW_TERMINAL_HOST"] == "fake-local"
        assert any(item == f"HOME={home}" for item in cmd.environment)
    finally:
        remove_terminal_home(home)
    assert not os.path.exists(home)

    missing = FakeLocalSandbox(str(tmp_path / "nope"))
    with pytest.raises(RuntimeError, match="工作区不可用"):
        await sandbox_terminal_command_with_binding(None, missing)
    with pytest.raises(RuntimeError, match="工作区执行环境不可用"):
        await sandbox_terminal_command_with_binding(None, None)


async def test_sandbox_terminal_command_with_binding_docker_home_layout(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sandbox = FakeDockerSandbox(str(workspace))
    cmd, home = await sandbox_terminal_command_with_binding(None, sandbox)
    try:
        assert os.path.isdir(home)
        rel = Path(home).relative_to(workspace).as_posix()
        expected_home = "/workspace/" + rel
        pairs = [item for item in cmd.argv if item.startswith("HOME=")]
        assert f"HOME={expected_home}" in pairs
        assert any("umask 077" in item for item in cmd.argv)
        assert any(item.startswith("AGENTFLOW_TERMINAL_HOST=docker-id") for item in cmd.argv)
    finally:
        remove_terminal_home(home)
    assert not os.path.exists(home)


async def test_filesystem_environment_identity(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    with pytest.raises(RuntimeError):
        await filesystem_environment_identity(str(missing), "local", None)
    if os.name != "posix":
        with pytest.raises(RuntimeError, match="workspace filesystem identity unavailable"):
            await filesystem_environment_identity(str(tmp_path), "local", None)
        return
    first = await filesystem_environment_identity(str(tmp_path), "local", {"B": "2", "A": "1"})
    second = await filesystem_environment_identity(str(tmp_path), "local", {"A": "1", "B": "2"})
    other = await filesystem_environment_identity(str(tmp_path), "bwrap", {"A": "1", "B": "2"})
    assert first.startswith("local:")
    assert first == second
    assert other.startswith("bwrap:")
    assert other != first


def test_remove_terminal_home_legacy_and_rejects_arbitrary_paths(tmp_path: Path) -> None:
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "file.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(RuntimeError, match="invalid terminal home"):
        remove_terminal_home(str(keep))
    assert (keep / "file.txt").read_text(encoding="utf-8") == "keep"

    legacy = Path(tempfile.gettempdir()) / f"agentflow-terminal-home-{uuid.uuid4().hex}"
    legacy.mkdir()
    (legacy / "data").write_text("x", encoding="utf-8")
    try:
        remove_terminal_home(str(legacy))
        assert not legacy.exists()
    finally:
        if legacy.exists():
            remove_terminal_home(str(legacy))


def test_remove_terminal_home_workspace_scoped_and_symlink_safety(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    home = workspace / ".agentflow" / "private-home" / "terminal-abc"
    home.mkdir(parents=True)
    (home / "file").write_text("x", encoding="utf-8")
    remove_terminal_home(str(home))
    assert not home.exists()

    outside = tmp_path / "outside"
    outside.mkdir()
    link_ws = tmp_path / "linked-ws"
    link_ws.mkdir()
    _symlink(outside, link_ws / ".agentflow")
    linked_home = outside / "private-home" / "terminal-abc"
    linked_home.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="symlink"):
        remove_terminal_home(str(link_ws / ".agentflow" / "private-home" / "terminal-abc"))
    assert linked_home.exists()


@pytest.mark.skipif(wt._pty is None, reason="PTY unavailable on this platform")
async def test_terminal_pool_pty_open_read_input_close(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    pool = TerminalPool()
    releases: list[int] = []
    result = await pool.handle(
        str(workspace),
        "scope",
        {"operation": "open", "cols": 100, "rows": 30},
        lambda: releases.append(1),
    )
    try:
        assert result.id
        deadline = time.time() + 5
        data = b""
        while time.time() < deadline and not data:
            read = await pool.handle(
                str(workspace),
                "scope",
                {"operation": "read", "id": result.id},
            )
            data += read.data
            await asyncio.sleep(0.05)
        await pool.handle(
            str(workspace),
            "scope",
            {"operation": "input", "id": result.id, "data": "exit\n"},
        )
        deadline = time.time() + 5
        while time.time() < deadline:
            read = await pool.handle(
                str(workspace),
                "scope",
                {"operation": "read", "id": result.id},
            )
            if read.exited:
                break
            await asyncio.sleep(0.05)
        await pool.handle(str(workspace), "scope", {"operation": "close", "id": result.id})
    finally:
        pool.close_scope("scope")