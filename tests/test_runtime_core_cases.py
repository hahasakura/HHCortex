"""Core runtime sandbox, materialization, provider and protocol tests.

POSIX-only sandbox
checks are skipped on win32; the nine omitted cases are POSIX shell/git-lock
scenarios: detached pipe holder (``sh``), five live git-index-lock / linked
worktree restore cases, and three host git askpass/HTTP credential-helper
cases (covered by ``test_runtime_git_credentials.py`` and
``test_runtime_git_misc.py`` and recorded in the migration gap notes).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain import constants, models
from hhcortex.runtime import git_isolation as gi
from hhcortex.runtime import materialize as mat
from hhcortex.runtime import process as proc
from hhcortex.runtime import protocol as runtime_protocol
from hhcortex.runtime import protocol_tools as pt
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import sandbox_process as sp
from hhcortex.runtime.core import (
    BindCodeBuddy,
    CodeBuddyCredential,
    CommandSpec,
    InvocationOptions,
    RunCredentials,
    SandboxRequirements,
)
from hhcortex.runtime.managed_files import go_quote
from hhcortex.runtime.materialize import materialize, reserved_agent_id, resolve_map
from hhcortex.runtime.provider import (
    PrepareProviderCommand,
    ProviderRequirements,
    provider_invocation,
)
from hhcortex.runtime.provider_claude import isolate_claude_flags
from hhcortex.runtime.provider_codebuddy import isolate_code_buddy_flags
from hhcortex.runtime.provider_codex import codex_provider, with_codex_isolation_env
from hhcortex.runtime.runner import (
    NewExecutorRunner,
    clip_executor_output,
    clip_on_rune_boundary,
)
from hhcortex.runtime.sandbox_environment import SandboxResources
from hhcortex.runtime.sandbox_image_cache import docker_image_digest
from hhcortex.runtime.sandbox_local import ExecuteLocalCommand, LocalSandbox
from hhcortex.runtime.sandbox_manager import new_manager, new_manager_with_limit

WIN32 = sys.platform == "win32"
NO_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
POSIX = pytest.mark.skipif(WIN32, reason="POSIX sandbox/lock behavior")
DARWIN_ONLY = pytest.mark.skipif(
    sys.platform != "darwin", reason="Seatbelt is only available on macOS"
)


class CapturingSandbox:
    def __init__(
        self,
        workspace: str,
        driver: str = "local",
        environment: dict[str, str] | None = None,
        ceiling: str = "",
    ) -> None:
        self._workspace = workspace
        self.driver_name = driver
        self.environment = dict(environment or {})
        self.ceiling = ceiling
        self.argv: list[str] = []
        self.command: Any = None

    @property
    def workspace(self) -> str:
        return self._workspace

    def driver(self) -> str:
        return self.driver_name

    def isolation_env(self) -> dict[str, str]:
        return self.environment

    def git_discovery_ceiling(self) -> str:
        return self.ceiling

    async def close(self, ctx: Any = None) -> None:
        del ctx

    async def exec(self, ctx: Any, command: Any, sink: Any = None) -> tuple[str, Any]:
        del ctx, sink
        self.argv = list(command.argv or [])
        self.command = command
        return "", None


def _has_arg(argv: list[str], wanted: str) -> bool:
    return wanted in argv


def _has_arg_pair(argv: list[str], key: str, wanted: str) -> bool:
    return any(
        argv[index] == key and index + 1 < len(argv) and argv[index + 1] == wanted
        for index in range(len(argv))
    )


def _run_git(workspace: str, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", workspace, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (args, result.stdout)
    return (result.stdout or "").strip()


def _profile() -> Any:
    return models.SandboxProfile(id="local", driver="local")


# ---------------------------------------------------------------------------
# Workspace / materialization / MCP resolution


@NO_GIT
@pytest.mark.skipif(WIN32, reason="git discovery ceiling relies on POSIX sandbox exec")
async def test_local_workspace_git_discovery_cannot_reach_parent(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    _run_git(str(parent), "init", "-q")
    workspace = parent / "run"
    workspace.mkdir()
    sandbox = LocalSandbox(workspace=str(workspace))
    _, err = await sandbox.exec(
        None, CommandSpec(argv=["git", "rev-parse", "--show-toplevel"]), None
    )
    assert err is not None
    checkout = workspace / "source"
    checkout.mkdir()
    _run_git(str(checkout), "init", "-q")
    out, err = await sandbox.exec(
        None, CommandSpec(argv=["git", "-C", str(checkout), "rev-parse", "--show-toplevel"]), None
    )
    assert err is None
    assert out.strip() == str(checkout)


@POSIX
@NO_GIT
async def test_process_sandbox_workspace_git_discovery_cannot_reach_parent(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    _run_git(str(parent), "init", "-q")
    workspace = parent / "run"
    workspace.mkdir()
    for driver in ("bwrap", "seatbelt"):
        sb = sp.ProcessSandbox(
            workspace=str(workspace), driver=driver, binary="sandbox-exec"
        )
        cmd, err = sb.command(
            None, CommandSpec(argv=["git", "rev-parse", "--show-toplevel"]), None
        )
        assert err is None and cmd is not None
        assert sp.lookup_env_slice(cmd["env"], "GIT_CEILING_DIRECTORIES") == str(parent)
    if not sp.NativeSandboxAvailable("bwrap"):
        pytest.skip("bubblewrap user namespaces unavailable")
    sb = sp.ProcessSandbox(workspace=str(workspace), driver="bwrap", binary="bwrap")
    _, err = await sb.exec(None, CommandSpec(argv=["git", "rev-parse", "--show-toplevel"]), None)
    assert err is not None
    checkout = workspace / "source"
    checkout.mkdir()
    _run_git(str(checkout), "init", "-q")
    out, err = await sb.exec(
        None, CommandSpec(argv=["git", "-C", str(checkout), "rev-parse", "--show-toplevel"]), None
    )
    assert err is None and out.strip() == str(checkout)


@POSIX
@NO_GIT
async def test_process_sandbox_conversation_workspace_git_discovery_cannot_reach_parent(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base"
    base.mkdir()
    _run_git(str(base), "init", "-q")
    workspace = base / "runs" / "owner-1" / "workspace"
    workspace.mkdir(parents=True)
    conversation = base / ".conversations" / "key-1"
    for name in ("home", "ws"):
        (conversation / name).mkdir(parents=True)
    sb = sp.ProcessSandbox(
        workspace=str(workspace),
        driver="bwrap",
        binary="bwrap",
        requirements=SandboxRequirements(conversation_root=str(conversation)),
    )
    cmd, err = sb.command(
        None, CommandSpec(argv=["git", "rev-parse", "--show-toplevel"]), None
    )
    assert err is None and cmd is not None
    want = os.path.dirname(str(workspace)) + os.pathsep + os.path.dirname(str(conversation))
    assert sp.lookup_env_slice(cmd["env"], "GIT_CEILING_DIRECTORIES") == want
    if not sp.NativeSandboxAvailable("bwrap"):
        pytest.skip("bubblewrap user namespaces unavailable")
    _, err = await sb.exec(
        None,
        CommandSpec(
            argv=["git", "-C", str(conversation / "ws"), "rev-parse", "--show-toplevel"]
        ),
        None,
    )
    assert err is not None
    checkout = workspace / "source"
    checkout.mkdir()
    _run_git(str(checkout), "init", "-q")
    out, err = await sb.exec(
        None,
        CommandSpec(argv=["git", "-C", str(checkout), "rev-parse", "--show-toplevel"]),
        None,
    )
    assert err is None and out.strip() == str(checkout)


def test_resolve_map_expands_bearer_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_TOKEN", "tai_test_token")
    got = resolve_map(
        {
            "Authorization": "Bearer ${secret:AGENTFLOW_MCP_TOKEN}",
            "X-Keep": "plain",
        }
    )
    assert got["Authorization"] == "Bearer tai_test_token"
    assert got["X-Keep"] == "plain"


def test_resolve_map_omits_unresolved_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_TOKEN", "")
    got = resolve_map(
        {
            "Authorization": "Bearer ${secret:AGENTFLOW_MCP_TOKEN}",
            "X-Keep": "plain",
        }
    )
    assert "Authorization" not in got
    assert got["X-Keep"] == "plain"


async def test_materialize_expands_mcp_bearer_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_TOKEN", "tai_live")
    await materialize(
        str(tmp_path),
        "secret-ok",
        models.ExecutorDefinition(kind="codebuddy"),
        models.AgentDefinition(id="checker", name="Checker"),
        models.AgentAssetBundle(
            mcp_servers=[
                models.MCPServerDefinition(
                    id="gongfeng-delivery",
                    name="工蜂",
                    transport="http",
                    url="https://mcp-gateway.example.com/gongfeng",
                    headers={"Authorization": "Bearer ${secret:AGENTFLOW_MCP_TOKEN}"},
                )
            ]
        ),
    )
    text = (tmp_path / ".agentflow" / "checker" / "mcp.json").read_text(encoding="utf-8")
    assert "${secret:" not in text
    assert "Bearer tai_live" in text


async def test_materialize_fails_when_mcp_secret_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_TOKEN", "")
    with pytest.raises(Exception) as exc_info:
        await materialize(
            str(tmp_path),
            "secret-missing",
            models.ExecutorDefinition(kind="codebuddy"),
            models.AgentDefinition(id="checker", name="Checker"),
            models.AgentAssetBundle(
                mcp_servers=[
                    models.MCPServerDefinition(
                        id="gongfeng-delivery",
                        name="工蜂",
                        transport="http",
                        url="https://mcp-gateway.example.com/gongfeng",
                        headers={"Authorization": "Bearer ${secret:AGENTFLOW_MCP_TOKEN}"},
                    )
                ]
            ),
        )
    message = str(exc_info.value)
    assert "AGENTFLOW_MCP_TOKEN" in message or "${secret:" in message or "Headers JSON" in message


async def test_materialize_uses_plain_mcp_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_TOKEN", "")
    await materialize(
        str(tmp_path),
        "plain-headers",
        models.ExecutorDefinition(kind="codebuddy"),
        models.AgentDefinition(id="checker", name="Checker"),
        models.AgentAssetBundle(
            mcp_servers=[
                models.MCPServerDefinition(
                    id="gongfeng-delivery",
                    name="工蜂",
                    transport="http",
                    url="https://mcp-gateway.example.com/gongfeng",
                    headers={"Authorization": "Bearer tai_plain_in_mcp"},
                )
            ]
        ),
    )
    text = (tmp_path / ".agentflow" / "checker" / "mcp.json").read_text(encoding="utf-8")
    assert "${secret:" not in text
    assert "Bearer tai_plain_in_mcp" in text


def test_upsert_env_replaces_first_and_drops_duplicates() -> None:
    got = sp.upsert_env(
        ["PATH=/bin", "PWD=/old", "PWD=/stale", "LANG=C"], "PWD", "/workspace"
    )
    assert got == ["PATH=/bin", "PWD=/workspace", "LANG=C"]


async def test_local_sandbox_applies_profile_environment_and_runtime_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_ENV_INHERITED", "host")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = LocalSandbox(
        id="environment-test",
        workspace=str(workspace),
        environment={
            "AGENTFLOW_ENV_PROFILE": "profile",
            "AGENTFLOW_ENV_OVERRIDE": "profile",
        },
    )
    script = (
        "import os;"
        "print('|'.join([os.environ.get('AGENTFLOW_ENV_INHERITED',''),"
        "os.environ.get('AGENTFLOW_ENV_PROFILE',''),"
        "os.environ.get('AGENTFLOW_ENV_OVERRIDE','')]))"
    )
    output, err = await sandbox.exec(
        None,
        CommandSpec(
            argv=[sys.executable, "-c", script],
            environment={"AGENTFLOW_ENV_OVERRIDE": "runtime"},
        ),
        None,
    )
    assert err is None, err
    assert output.strip() == "host|profile|runtime"


def test_docker_sandbox_environment_uses_runtime_precedence() -> None:
    got = sp.append_environment(
        [],
        {"PROFILE_ONLY": "profile", "OVERRIDE": "profile"},
        {"RUNTIME_ONLY": "runtime", "OVERRIDE": "runtime"},
    )
    assert got == ["OVERRIDE=runtime", "PROFILE_ONLY=profile", "RUNTIME_ONLY=runtime"]


def test_docker_bind_matches_workspace(tmp_path: Path) -> None:
    directory = str(tmp_path)
    assert sd.docker_bind_matches_workspace(directory, directory) is True
    assert sd.docker_bind_matches_workspace(directory, os.path.join(directory, "other")) is False
    assert sd.docker_bind_matches_workspace("", directory) is False


def test_is_sandbox_interrupt() -> None:
    assert sd.is_sandbox_interrupt(None) is False
    assert sd.is_sandbox_interrupt(RuntimeError("context canceled")) is True
    assert sd.is_sandbox_interrupt(
        RuntimeError("Error response from daemon: No such exec instance: abc")
    ) is True
    assert sd.is_sandbox_interrupt(RuntimeError("signal: killed")) is True
    assert sd.is_sandbox_interrupt(RuntimeError("verification lint command failed")) is False
    assert sd.is_sandbox_interrupt(RuntimeError("exit status 1")) is False
    wrapped = sd.annotate_docker_exec_error(
        "Error response from daemon: No such exec instance: abc\n",
        RuntimeError("exit status 1"),
    )
    assert wrapped is not None
    assert sd.is_sandbox_interrupt(wrapped) is True


def test_annotate_docker_exec_error_keeps_daemon_line() -> None:
    plain = RuntimeError("exit status 1")
    assert sd.annotate_docker_exec_error("lint failed\n", plain) is plain
    got = sd.annotate_docker_exec_error(
        "Error response from daemon: No such exec instance: deadbeef\n", plain
    )
    assert got is not None
    assert "no such exec instance" in str(got).lower()
    already = RuntimeError("Error response from daemon: No such exec instance: abc")
    assert sd.annotate_docker_exec_error("", already) is already


def test_annotate_docker_exec_error_ignores_agent_output() -> None:
    plain = RuntimeError("exit status 1")
    logged = 'FAIL TestDeploy: expected "No such container: web" but got nil\n'
    assert sd.annotate_docker_exec_error(logged, plain) is plain
    stale = "Error response from daemon: No such container: old\n" + "build step\n" * 20
    assert sd.annotate_docker_exec_error(stale, plain) is plain


def test_prepare_dockerfile_build_context_writes_recipe_and_files(tmp_path: Path) -> None:
    workspace = str(tmp_path)
    directory, err = sd.prepare_dockerfile_build_context(
        workspace,
        models.DockerfileDefinition(
            id="agent-runtime",
            content="FROM debian:bookworm-slim\n",
            files={"packages.txt": "git\n"},
        ),
    )
    assert err is None, err
    assert (Path(directory) / "Dockerfile").read_text(encoding="utf-8").startswith(
        "FROM debian:bookworm-slim"
    )
    assert (Path(directory) / "packages.txt").exists()
    args = sd.docker_build_args("agentflow-tmp-run1", directory)
    assert len(args) == 4 and args[0] == "build" and args[2] == "agentflow-tmp-run1"
    assert sd.temp_docker_image_name("run1").startswith("agentflow-tmp-")


async def test_cached_docker_image_name_ignores_catalog_metadata(tmp_path: Path) -> None:
    a = models.DockerfileDefinition(
        id="demodns-php-backend",
        name="PHP",
        content="FROM node:22-bookworm-slim\n",
        files={
            "conf/php.ini": "memory_limit=1G\n",
            "conf/www.conf": "user=nobody\n",
        },
    )
    b = models.DockerfileDefinition(
        id="other-id",
        name="Other",
        content=a.content,
        files={
            "conf/www.conf": "user=nobody\n",
            "conf/php.ini": "memory_limit=1G\n",
        },
    )
    got = docker_image_digest(a)
    assert len(got) == 16
    assert docker_image_digest(b) == got
    manager = new_manager(str(tmp_path / "root"))
    assert await manager.docker_image_cached(None, models.DockerfileDefinition()) is False
    assert await manager.docker_image_cached(None, a) is False
    b.files["conf/php.ini"] = "memory_limit=2G\n"
    assert docker_image_digest(b) != got
    assert sd.ephemeral_docker_image(manager.image_cache.prefix + got) is False
    assert sd.ephemeral_docker_image(sd.temp_docker_image_name("run-1")) is True


async def test_create_docker_requires_dockerfile(tmp_path: Path) -> None:
    _, err = await sd.create_docker(
        None,
        "id",
        str(tmp_path),
        models.SandboxProfile(driver="docker"),
        SandboxRequirements(),
        models.DockerfileDefinition(),
    )
    assert err is not None
    assert "dockerfile" in str(err).lower()


def test_with_codex_isolation_env_inserts_set_before_prompt() -> None:
    argv = ["codex", "exec", "-c", 'shell_environment_policy.inherit="core"', "do work"]
    got = with_codex_isolation_env(
        argv,
        {
            "ZDOTDIR": "/tmp/zdot",
            "PREFIX": "/tmp/prefix",
            "AGENTFLOW_GIT_TOKEN": "secret",
            "CODEBUDDY_API_KEY": "ck",
            "GIT_CEILING_DIRECTORIES": "/tmp/workspaces",
        },
    )
    assert _has_arg_pair(got, "-c", 'shell_environment_policy.inherit="core"')
    assert _has_arg_pair(got, "-c", 'shell_environment_policy.set.ZDOTDIR="/tmp/zdot"')
    assert _has_arg_pair(got, "-c", 'shell_environment_policy.set.PREFIX="/tmp/prefix"')
    assert _has_arg_pair(
        got, "-c", 'shell_environment_policy.set.GIT_CEILING_DIRECTORIES="/tmp/workspaces"'
    )
    joined = " ".join(got)
    assert "AGENTFLOW_GIT_TOKEN" not in joined
    assert "CODEBUDDY_API_KEY" not in joined
    assert got[-1] == "do work"


async def test_executor_runner_injects_codex_zdotdir(tmp_path: Path) -> None:
    sb = CapturingSandbox(
        str(tmp_path),
        driver="seatbelt",
        environment={"ZDOTDIR": "/tmp/env/zdot", "PREFIX": "/tmp/env"},
    )
    ex = models.ExecutorDefinition(kind="codex", binary="codex")
    _, err = await NewExecutorRunner().run(
        None,
        sb,
        "invoke-1",
        ex,
        models.AgentDefinition(id="probe", name="Probe"),
        models.AgentAssetBundle(),
        "probe",
        InvocationOptions(),
        None,
    )
    assert err is None, err
    assert _has_arg_pair(sb.argv, "-c", 'shell_environment_policy.inherit="core"')
    assert _has_arg_pair(
        sb.argv, "-c", 'shell_environment_policy.set.ZDOTDIR="/tmp/env/zdot"'
    )


async def test_executor_runner_injects_codex_git_ceiling_for_host_sandbox_drivers(
    tmp_path: Path,
) -> None:
    ex = models.ExecutorDefinition(kind="codex", binary="codex")
    for driver in ("local", "bwrap", "seatbelt"):
        ws = tmp_path / driver
        ws.mkdir()
        sb = CapturingSandbox(str(ws), driver=driver)
        _, err = await NewExecutorRunner().run(
            None,
            sb,
            "invoke-1",
            ex,
            models.AgentDefinition(id="probe", name="Probe"),
            models.AgentAssetBundle(),
            "probe",
            InvocationOptions(),
            None,
        )
        assert err is None, (driver, err)
        ceiling = os.path.dirname(str(ws))
        assert _has_arg_pair(
            sb.argv,
            "-c",
            "shell_environment_policy.set.GIT_CEILING_DIRECTORIES=" + go_quote(ceiling),
        ), (driver, sb.argv)
    ws = tmp_path / "conversation"
    ws.mkdir()
    sb = CapturingSandbox(str(ws), driver="bwrap")
    sb.ceiling = str(ws) + os.pathsep + str(ws) + "-conversation"
    _, err = await NewExecutorRunner().run(
        None,
        sb,
        "invoke-1",
        ex,
        models.AgentDefinition(id="probe", name="Probe"),
        models.AgentAssetBundle(),
        "probe",
        InvocationOptions(),
        None,
    )
    assert err is None, err
    assert _has_arg_pair(
        sb.argv,
        "-c",
        "shell_environment_policy.set.GIT_CEILING_DIRECTORIES=" + go_quote(sb.ceiling),
    )


def test_reserved_agent_id_includes_environment_and_docker() -> None:
    assert reserved_agent_id("environment") is True
    assert reserved_agent_id("docker") is True


async def test_manager_rejects_unknown_sandbox_driver(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    _, err = await manager.create(
        None, "run", "node", models.SandboxProfile(driver="typo-driver")
    )
    assert err is not None
    assert "unsupported sandbox driver" in str(err)


@POSIX
def test_seatbelt_profile_denies_host_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / ".claude"
    state_dir.mkdir()
    profile, err = sp.seatbelt_profile_command(
        str(workspace), ProviderRequirements("claude-code")
    )
    assert err is None
    assert str(state_dir) not in profile
    for needle in (
        "(deny file-write*)",
        "(allow file-write*",
        "/private/tmp",
        "/dev/null",
        str(workspace),
    ):
        assert needle in profile


@POSIX
def test_bwrap_provides_writable_runtime_infrastructure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / ".codebuddy"
    state_dir.mkdir()
    bunfs = tmp_path / "tmp" / "$bunfs"
    bunfs.mkdir(parents=True)
    monkeypatch.setenv("AGENTFLOW_BUNFS", str(bunfs))
    args, err = sp.bwrap_args_command(str(workspace), ProviderRequirements("codebuddy"))
    assert err is None
    text = " ".join(args)
    for needle in (
        "--die-with-parent",
        "--tmpfs /tmp",
        "--dev-bind /dev /dev",
        "--proc /proc",
    ):
        assert needle in text
    assert str(state_dir) not in text


@POSIX
def test_docker_mounts_only_selected_cli_state_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name in (".claude", ".codex", ".codebuddy"):
        (home / name).mkdir()
    (home / ".claude.json").write_text("{}\n", encoding="utf-8")
    for kind in ("claude-code", "codex", "codebuddy"):
        args, err = sp.docker_agent_state_mount_requirements(ProviderRequirements(kind))
        assert err is None
        text = " ".join(args)
        assert "src=" + str(home / ".claude.json") not in text
        for other in (".claude", ".codex", ".codebuddy"):
            assert str(home / other) not in text
    args, err = sp.docker_agent_state_mount_requirements(SandboxRequirements())
    assert err is None and args == []


@DARWIN_ONLY
async def test_process_sandbox_keeps_host_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (home / ".claude").mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    fake_claude = workspace / "claude"
    fake_claude.symlink_to("/bin/sh")
    sb = sp.ProcessSandbox(
        driver="seatbelt",
        workspace=str(workspace),
        binary="/usr/bin/sandbox-exec",
        requirements=ProviderRequirements("claude-code"),
    )
    out, err = await sb.exec(
        None, CommandSpec(argv=[str(fake_claude), "-lc", 'printf %s "$HOME"']), None
    )
    assert err is None
    assert out.strip() == str(home)


@pytest.mark.skipif(
    os.environ.get("AGENTFLOW_SANDBOX_SMOKE") != "1" or WIN32,
    reason="set AGENTFLOW_SANDBOX_SMOKE=1 on a host that permits seatbelt/bwrap",
)
async def test_lightweight_sandbox_smoke(tmp_path: Path) -> None:
    pytest.skip("lightweight sandbox smoke requires an opt-in POSIX host")


# ---------------------------------------------------------------------------
# Workspace lifecycle / manager


async def test_ephemeral_sandbox_removes_previous_attempt_files(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    first, err = await manager.create(None, "run-1", "node-1", _profile())
    assert err is None and first is not None
    stale = Path(first.workspace_path) / "stale.md"
    stale.write_text("old attempt", encoding="utf-8")
    await first.close(None)
    second, err = await manager.create(None, "run-1", "node-1", _profile())
    assert err is None and second is not None
    try:
        assert not stale.exists()
    finally:
        await second.close(None)


async def test_parallel_node_workspaces_are_physically_isolated(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    left, err = await manager.create(None, "same-run", "left", _profile())
    right, err2 = await manager.create(None, "same-run", "right", _profile())
    assert err is None and err2 is None and left is not None and right is not None
    try:
        assert left.workspace_path != right.workspace_path
        (Path(left.workspace_path) / "result.md").write_text("left", encoding="utf-8")
        (Path(right.workspace_path) / "result.md").write_text("right", encoding="utf-8")
        assert (Path(left.workspace_path) / "result.md").read_text(encoding="utf-8") == "left"
        assert (Path(right.workspace_path) / "result.md").read_text(encoding="utf-8") == "right"
    finally:
        await left.close(None)
        await right.close(None)


@NO_GIT
async def test_acquire_persistent_keeps_git_checkout(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    first, err = await manager.acquire_persistent(None, "issue-9", _profile())
    assert err is None and first is not None
    workspace = first.workspace_path
    for args in (
        ("init", "-b", "master"),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test"),
    ):
        _run_git(workspace, *args)
    keep = Path(workspace) / "keep.txt"
    keep.write_bytes(b"hello\n")
    _run_git(workspace, "add", ".")
    _run_git(workspace, "commit", "-m", "keep")
    await first.close(None)
    second, err = await manager.acquire_persistent(None, "issue-9", _profile())
    assert err is None and second is not None
    try:
        assert second.workspace_path == workspace
        assert (Path(workspace) / ".git").exists()
        assert keep.read_bytes() == b"hello\n"
    finally:
        await second.close(None)


async def test_run_handles_do_not_hold_execution_slots_while_idle(tmp_path: Path) -> None:
    manager = new_manager_with_limit(str(tmp_path), 1)
    first, err = await manager.acquire_run(
        None,
        "run-first",
        _profile(),
        SandboxRequirements(),
        RunCredentials(),
        SandboxResources(),
    )
    assert err is None and first is not None
    try:
        second, err2 = await asyncio.wait_for(
            manager.acquire_run(
                None,
                "run-second",
                _profile(),
                SandboxRequirements(),
                RunCredentials(),
                SandboxResources(),
            ),
            timeout=1.0,
        )
        assert err2 is None and second is not None
        await second.close(None)
    finally:
        await first.close(None)


async def test_destroy_run_removes_persistent_workspace(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    sb, err = await manager.acquire_persistent(None, "run-abc", _profile())
    assert err is None and sb is not None
    path = Path(sb.workspace_path)
    (path / "repo.txt").write_text("clone", encoding="utf-8")
    await sb.close(None)
    assert path.exists()
    assert await manager.destroy_run("run-abc") is None
    assert not path.exists()


async def test_reclaim_except_keeps_live_run_workspaces(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    live, err = await manager.acquire_persistent(None, "run-live", _profile())
    dead, err2 = await manager.acquire_persistent(None, "run-dead", _profile())
    assert err is None and err2 is None and live is not None and dead is not None
    live_path, dead_path = Path(live.workspace_path), Path(dead.workspace_path)
    await live.close(None)
    await dead.close(None)
    removed, err3 = await manager.reclaim_except(["run-live"])
    assert err3 is None and removed == 1
    assert live_path.exists()
    assert not dead_path.exists()


async def test_reclaim_except_skips_locked_workspace(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    live, err = await manager.acquire_persistent(None, "run-live", _profile())
    assert err is None and live is not None
    try:
        stale = tmp_path / "persist-run-stale"
        stale.mkdir()
        removed, err2 = await manager.reclaim_except([])
        assert err2 is None and removed == 1
        assert Path(live.workspace_path).exists()
        assert not stale.exists()
    finally:
        await live.close(None)


async def test_destroy_run_skips_locked_workspace(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    sb, err = await manager.acquire_persistent(None, "run-abc", _profile())
    assert err is None and sb is not None
    path = Path(sb.workspace_path)
    (path / "repo.txt").write_text("clone", encoding="utf-8")
    assert await manager.destroy_run("run-abc") is None
    assert path.exists()
    await sb.close(None)
    assert await manager.destroy_run("run-abc") is None
    assert not path.exists()


async def test_exec_sets_pwd_and_rejects_missing_workspace(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    sb, err = await manager.acquire_persistent(None, "run-cwd", _profile())
    assert err is None and sb is not None
    try:
        script = "import os;print(os.environ.get('PWD',''))"
        out, run_err = await sb.exec(
            None, CommandSpec(argv=[sys.executable, "-c", script]), None
        )
        assert run_err is None
        abs_workspace = os.path.abspath(sb.workspace_path)
        assert out.strip() == abs_workspace
        shutil.rmtree(sb.workspace_path, ignore_errors=True)
        _, missing_err = await sb.exec(
            None,
            CommandSpec(argv=[sys.executable, "-c", "print('pwd')"]),
            None,
        )
        assert missing_err is not None
        assert "sandbox workspace missing" in str(missing_err)
    finally:
        await sb.close(None)


async def test_run_sandbox_binds_codebuddy_credential_only_to_target_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEBUDDY_API_KEY", "host-key-must-not-leak")
    monkeypatch.setenv("CODEBUDDY_INTERNET_ENVIRONMENT", "host-network-must-not-leak")
    manager = new_manager(str(tmp_path / "root"))
    sb, err = await manager.acquire_run(
        None,
        "run-credential",
        _profile(),
        ProviderRequirements("codebuddy"),
        RunCredentials(
            code_buddy=CodeBuddyCredential(
                api_key="project-key", internet_environment="project-network"
            )
        ),
        SandboxResources(),
    )
    assert err is None and sb is not None
    try:
        script = (
            "import os,pathlib;"
            "print('|'.join([os.environ.get('CODEBUDDY_API_KEY',''),"
            "os.environ.get('CODEBUDDY_INTERNET_ENVIRONMENT',''),"
            "os.environ.get('HOME','')]));"
            "pathlib.Path(os.environ['HOME']).joinpath('used').write_text('ok')"
        )
        output, run_err = await sb.exec(
            None,
            CommandSpec(
                argv=[sys.executable, "-c", script],
                provider="codebuddy",
                credential_bindings=[BindCodeBuddy],
                private_home=True,
            ),
            None,
        )
        assert run_err is None, run_err
        parts = output.strip().split("|")
        assert len(parts) == 3
        assert parts[0] == "project-key"
        assert parts[1] == "project-network"
        private_prefix = os.path.join(sb.workspace_path, ".agentflow", "private-home")
        assert parts[2].startswith(private_prefix), parts[2]
        plain_script = (
            "import os;print('|'.join([os.environ.get('CODEBUDDY_API_KEY',''),"
            "os.environ.get('CODEBUDDY_INTERNET_ENVIRONMENT','')]))"
        )
        plain, plain_err = await sb.exec(
            None,
            CommandSpec(argv=[sys.executable, "-c", plain_script], provider="command"),
            None,
        )
        assert plain_err is None
        assert plain.strip() == "|"
        for path in Path(sb.workspace_path).rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                assert b"project-key" not in raw
                assert b"project-network" not in raw
    finally:
        await sb.close(None)


async def test_ephemeral_create_deletes_workspace_on_close(tmp_path: Path) -> None:
    manager = new_manager(str(tmp_path))
    sb, err = await manager.create(None, "run-1", "node-1", _profile())
    assert err is None and sb is not None
    path = Path(sb.workspace_path)
    (path / "work.txt").write_text("x", encoding="utf-8")
    await sb.close(None)
    assert not path.exists()


# ---------------------------------------------------------------------------
# Commands / protocol / provider isolation


def test_compact_command_keeps_short_commands_and_bounds_prompts() -> None:
    assert proc.compact_command(["sh", "-lc", "test -f result.json"]) == (
        "sh -lc test -f result.json"
    )
    long_prompt = "需求" * 2000
    got = proc.compact_command(["codebuddy", "-p", long_prompt])
    assert len(got) <= 1100 and "arguments truncated" in got
    secret = proc.compact_command(
        [
            "docker",
            "exec",
            "-e",
            "CODEBUDDY_API_KEY=ck_secret",
            "-e",
            "GIT_CONFIG_KEY_0=url.https://private:token@git.example.com/.insteadof",
            "sandbox",
            "codebuddy",
        ]
    )
    assert "ck_secret" not in secret and "private:token" not in secret
    agent_cli = proc.compact_command(
        [
            "docker",
            "exec",
            "-e",
            "DEEPSEEK_API_KEY=sk-deepseek",
            "-e",
            "AGENTFLOW_CLI_API_KEY=sk-gateway",
            "-e",
            "KIMI_API_KEY=sk-kimi",
            "-e",
            "CURSOR_AUTH_TOKEN=cursor-token",
            "-e",
            "DSH_HOME=/home/.dsh",
            "sandbox",
            "dsh",
        ]
    )
    for leaked in ("sk-deepseek", "sk-gateway", "sk-kimi", "cursor-token"):
        assert leaked not in agent_cli
    assert "DSH_HOME=/home/.dsh" in agent_cli


def test_adapters_emit_versioned_portable_observations() -> None:
    events: list[Any] = []
    adapter = runtime_protocol.new_protocol_adapter(
        models.ExecutorDefinition(kind="codex", protocol="jsonl", model="gpt-test"),
        events.append,
    )
    adapter.handle(
        models.TelemetryEvent(
            name="process.stdout",
            message='{"type":"turn.completed","thread_id":"thread-1","usage":{"input_tokens":12,"cached_input_tokens":3,"output_tokens":5,"reasoning_tokens":2}}',
        )
    )
    assert len(events) == 2
    usage = events[0]
    assert usage.spec_version == constants.ObservabilitySpecVersion
    assert usage.source.adapter == "codex-jsonl-v1"
    assert usage.session_id == "thread-1"
    assert usage.usage is not None
    assert usage.usage.input_tokens == 12
    assert usage.usage.cache_read_tokens == 3
    assert usage.usage.output_tokens == 5
    assert usage.usage.reasoning_tokens == 2
    assert len(usage.metrics) >= 4
    spec = runtime_protocol.ObservabilitySpec()
    assert spec.version == constants.ObservabilitySpecVersion
    assert len(spec.adapters) >= 3


async def test_materialize_provider_assets(tmp_path: Path) -> None:
    assets = models.AgentAssetBundle(
        rules=[
            models.RuleDefinition(
                id="safe", name="Safety", content="Never leak secrets.", priority=100
            )
        ],
        skills=[
            models.SkillDefinition(
                id="review",
                name="Review",
                description="Review code",
                content="# Review\nCheck behavior.",
                files={"references/checks.md": "evidence"},
            )
        ],
        mcp_servers=[
            models.MCPServerDefinition(
                id="tools",
                name="Tools",
                transport="stdio",
                command="tool-server",
                args=["serve"],
                timeout_sec=30,
            )
        ],
    )
    agent = models.AgentDefinition(id="reviewer", name="Reviewer", prompt="Review the change.")
    for kind in ("claude-code", "codex", "codebuddy"):
        directory = tmp_path / kind
        directory.mkdir()
        cfg = await materialize(
            str(directory),
            "invoke-1",
            models.ExecutorDefinition(kind=kind),
            agent,
            assets,
        )
        agent_root = directory / ".agentflow" / "reviewer"
        instruction = agent_root / "agent-system.md"
        skill = agent_root / "skills" / "review" / "SKILL.md"
        if kind == "claude-code":
            assert _has_arg_pair(
                cfg.args, "--system-prompt-file", ".agentflow/reviewer/agent-system.md"
            )
            assert _has_arg_pair(cfg.args, "--setting-sources", "user")
            assert not _has_arg(cfg.args, "--strict-mcp-config")
            assert _has_arg_pair(cfg.args, "--plugin-dir", ".agentflow/reviewer")
        elif kind == "codebuddy":
            assert _has_arg_pair(
                cfg.args, "--system-prompt-file", ".agentflow/reviewer/agent-system.md"
            )
            assert not _has_arg(cfg.args, "--strict-mcp-config")
            assert not _has_arg(cfg.args, "-y")
            assert not _has_arg(cfg.args, "--setting-sources")
            assert not _has_arg(cfg.args, "--permission-mode")
            assert _has_arg_pair(
                cfg.args, "--settings", ".agentflow/reviewer/codebuddy-settings.json"
            )
            assert not _has_arg(cfg.args, "--plugin-dir")
            assert (directory / ".agentflow" / "hooks" / "codebuddy" / "hook.py").exists()
            assert (
                cfg.hook_output
                == ".agentflow/runtime/invoke-1/observability/hooks.ndjson"
            )
            for name in ("hooks", "codebuddy-settings.json"):
                assert os.path.islink(agent_root / name), name
        else:
            assert not _has_arg(cfg.args, "--ignore-user-config")
            assert not _has_arg(cfg.args, "--ignore-rules")
            assert _has_arg_pair(
                cfg.args,
                "-c",
                'skills.config=[{ path = ".agentflow/reviewer/skills/review", enabled = true }]',
            )
            assert _has_arg_pair(
                cfg.args, "-c", 'shell_environment_policy.inherit="core"'
            )
        for path in (instruction, skill, agent_root / "mcp.json"):
            assert path.exists(), path
        for name in ("skills", "rules", "mcp", "agent-system.md", "mcp.json"):
            assert os.path.islink(agent_root / name), (kind, name)
        assert os.path.islink(
            directory / ".agentflow" / "bindings" / "reviewer" / "skills" / "review"
        )
        assert "Never leak secrets" in instruction.read_text(encoding="utf-8")
        for repo_file in ("AGENTS.md", "CLAUDE.md", "CODEBUDDY.md"):
            assert not (directory / repo_file).exists()


async def test_materialize_keeps_assets_agent_scoped_and_runtime_invocation_scoped(
    tmp_path: Path,
) -> None:
    agent = models.AgentDefinition(id="reviewer", name="Reviewer")
    assets = models.AgentAssetBundle(
        skills=[
            models.SkillDefinition(
                id="review", description="Review", content="# Review"
            )
        ]
    )
    for invocation_id in ("invoke-1", "invoke-2"):
        await materialize(
            str(tmp_path),
            invocation_id,
            models.ExecutorDefinition(kind="codex"),
            agent,
            assets,
        )
        assert (
            tmp_path / ".agentflow" / "runtime" / invocation_id / "run-context.json"
        ).exists()
        assert not (
            tmp_path / ".agentflow" / "runtime" / invocation_id / "skills"
        ).exists()
    link = tmp_path / ".agentflow" / "reviewer" / "skills"
    assert os.path.islink(link)
    assert (link / "review" / "SKILL.md").exists()


@pytest.mark.skipif(WIN32, reason="POSIX directory symlink semantics")
async def test_materialize_rejects_repository_agentflow_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), str(workspace / ".agentflow"), target_is_directory=True)
    with pytest.raises(Exception) as exc_info:
        await materialize(
            str(workspace),
            "invoke-1",
            models.ExecutorDefinition(kind="codex"),
            models.AgentDefinition(id="probe", name="Probe"),
            models.AgentAssetBundle(),
        )
    assert "not a real directory" in str(exc_info.value)
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(
    os.environ.get("AGENTFLOW_CLI_INTEGRATION") != "1",
    reason="set AGENTFLOW_CLI_INTEGRATION=1 to validate against installed CLIs",
)
async def test_materialized_codex_arguments_are_accepted_by_installed_cli(
    tmp_path: Path,
) -> None:
    binary = shutil.which("codex")
    if binary is None:
        pytest.skip("codex CLI is not installed")
    cfg = await materialize(
        str(tmp_path),
        "config-probe",
        models.ExecutorDefinition(kind="codex"),
        models.AgentDefinition(id="probe", name="Probe", prompt="Stay scoped."),
        models.AgentAssetBundle(
            skills=[
                models.SkillDefinition(
                    id="probe", description="Config parsing probe", content="# Probe\n"
                )
            ]
        ),
    )
    result = await asyncio.to_thread(
        subprocess.run,
        [binary, "exec", *cfg.args, "--help"],
        cwd=str(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert result.returncode == 0 and "Run Codex non-interactively" in result.stdout


async def test_materialize_codebuddy_does_not_overwrite_repository_instructions(
    tmp_path: Path,
) -> None:
    agents = tmp_path / "AGENTS.md"
    codebuddy = tmp_path / "CODEBUDDY.md"
    agents.write_text("repository policy\n", encoding="utf-8")
    os.symlink("AGENTS.md", codebuddy)
    await materialize(
        str(tmp_path),
        "invoke-1",
        models.ExecutorDefinition(kind="codebuddy"),
        models.AgentDefinition(id="fixer", name="Fixer", prompt="agent policy"),
        models.AgentAssetBundle(),
    )
    assert agents.read_text(encoding="utf-8") == "repository policy\n"
    assert os.path.islink(codebuddy)


async def test_materialize_ignores_workspace_local_mcp(tmp_path: Path) -> None:
    server = tmp_path / ".codebuddy" / "runtime" / "replace_batch_mcp"
    server.mkdir(parents=True)
    (server / "server.py").write_text("print('ok')\n", encoding="utf-8")
    mcp = {
        "mcpServers": {
            "gongfeng": {"url": "https://example.invalid/gongfeng"},
            "playwright": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
            "replace-batch": {
                "command": "python3",
                "args": [".codebuddy/runtime/replace_batch_mcp/server.py"],
            },
        }
    }
    (tmp_path / ".mcp.json").write_text(json.dumps(mcp), encoding="utf-8")
    cfg = await materialize(
        str(tmp_path),
        "invoke-1",
        models.ExecutorDefinition(kind="codebuddy"),
        models.AgentDefinition(id="fixer", name="Fixer"),
        models.AgentAssetBundle(),
    )
    text = (tmp_path / ".agentflow" / "fixer" / "mcp.json").read_text(encoding="utf-8")
    for name in ("replace-batch", "gongfeng", "playwright"):
        assert name not in text
    assert not _has_arg(cfg.args, "--strict-mcp-config")
    assert not _has_arg(cfg.args, "--setting-sources")


async def test_materialize_injects_http_mcp_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_MCP_USERNAME", "example-admin")
    assets = models.AgentAssetBundle(
        mcp_servers=[
            models.MCPServerDefinition(
                id="ci-pipeline",
                name="CI",
                transport="http",
                url="https://mcp.example.com/ci",
                headers={"Authorization": "Bearer test-token"},
            ),
            models.MCPServerDefinition(
                id="gongfeng-delivery",
                name="工蜂",
                transport="http",
                url="https://mcp.example.com/gongfeng",
                headers={"Authorization": "Bearer test-token"},
            ),
        ]
    )
    await materialize(
        str(tmp_path),
        "invoke-1",
        models.ExecutorDefinition(kind="codebuddy"),
        models.AgentDefinition(id="checker", name="Checker"),
        assets,
    )
    text = (tmp_path / ".agentflow" / "checker" / "mcp.json").read_text(encoding="utf-8")
    for needle in (
        '"ci-pipeline"',
        '"gongfeng-delivery"',
        '"gongfeng"',
        '"X-Username": "example-admin"',
        "mcp.example.com/ci",
    ):
        assert needle in text, (needle, text)
    assert '"coding-mcp"' not in text
    hint = (tmp_path / ".agentflow" / "checker" / "agent-system.md").read_text(
        encoding="utf-8"
    )
    for want in (
        "ci-pipeline",
        "get_commit_combined_status",
        "SKIP_INFRA",
        "别名：gongfeng-delivery=gongfeng",
    ):
        assert want in hint, (want, hint)


def test_isolate_codebuddy_flags_skips_project_settings() -> None:
    got = isolate_code_buddy_flags(
        [
            "codebuddy",
            "-p",
            "--setting-sources",
            "user,project,local",
            "--permission-mode",
            "dontAsk",
            "--output-format",
            "stream-json",
        ]
    )
    assert _has_arg(got, "-y")
    assert _has_arg_pair(got, "--setting-sources", "user")
    assert _has_arg_pair(got, "--permission-mode", "bypassPermissions")
    assert not _has_arg(got, "user,project,local")
    assert not _has_arg(got, "dontAsk")
    again = isolate_code_buddy_flags(got)
    assert again.count("-y") == 1
    assert sum(
        1
        for i in range(len(again) - 1)
        if again[i] == "--setting-sources" and again[i + 1] == "user"
    ) == 1
    assert sum(
        1
        for i in range(len(again) - 1)
        if again[i] == "--permission-mode" and again[i + 1] == "bypassPermissions"
    ) == 1


def test_isolate_claude_flags_uses_host_user_settings() -> None:
    got = isolate_claude_flags(
        [
            "claude",
            "-p",
            "--setting-sources",
            "user,project,local",
            "--system-prompt-file",
            "/repo/untrusted.md",
        ],
        ".agentflow/tester/agent-system.md",
    )
    assert _has_arg_pair(got, "--setting-sources", "user")
    assert _has_arg_pair(
        got, "--system-prompt-file", ".agentflow/tester/agent-system.md"
    )
    assert not _has_arg(got, "user,project,local")
    assert not _has_arg(got, "/repo/untrusted.md")
    assert not _has_arg(got, "none")
    again = isolate_claude_flags(got, ".agentflow/tester/agent-system.md")
    assert sum(
        1
        for i in range(len(again) - 1)
        if again[i] == "--setting-sources" and again[i + 1] == "user"
    ) == 1
    assert sum(
        1
        for i in range(len(again) - 1)
        if again[i] == "--system-prompt-file"
        and again[i + 1] == ".agentflow/tester/agent-system.md"
    ) == 1


def test_codex_in_docker_uses_the_container_as_its_sandbox() -> None:
    for driver, want in {
        "docker": "danger-full-access",
        "bwrap": "danger-full-access",
        "seatbelt": "danger-full-access",
        "local": "workspace-write",
    }.items():
        ex = models.ExecutorDefinition(
            kind="codex",
            binary="codex",
            args=[
                "exec",
                "--json",
                "--sandbox",
                "workspace-write",
                "--skip-git-repo-check",
            ],
        )
        command = PrepareProviderCommand(
            ex, "probe", driver, InvocationOptions(resume_session_id="thread-1")
        )
        sandboxes = command.argv.count("--sandbox")
        assert sandboxes == 1
        assert _has_arg_pair(command.argv, "--sandbox", want)
        assert len(command.argv) >= 3
        assert command.argv[-3:] == ["resume", "thread-1", "probe"]


def test_codex_seatbelt_replaces_every_sandbox_flag_form() -> None:
    for flag in (
        ["--sandbox", "workspace-write"],
        ["--sandbox=workspace-write"],
        ["-s", "workspace-write"],
        ["-s=danger-full-access"],
        ["-sread-only"],
        ["-sworkspace-write"],
        ["-sdanger-full-access"],
    ):
        ex = models.ExecutorDefinition(
            kind="codex",
            binary="codex",
            args=["exec", "--json", *flag, "--skip-git-repo-check"],
        )
        command = PrepareProviderCommand(ex, "probe", "seatbelt", InvocationOptions())
        for arg in command.argv:
            assert not arg.startswith("-s") and not arg.startswith("--sandbox=")
        assert command.argv.count("--sandbox") == 1
        assert _has_arg_pair(command.argv, "--sandbox", "danger-full-access")


def test_codex_seatbelt_approval_policy_is_scoped_to_workflow_nodes() -> None:
    cases = [
        ("seatbelt", True, True),
        ("seatbelt", False, False),
        ("docker", True, False),
        ("bwrap", True, False),
        ("local", True, False),
    ]
    for driver, sop, want in cases:
        ex = models.ExecutorDefinition(
            kind="codex",
            binary="codex",
            args=[
                "exec",
                "--json",
                "--disable=hooks",
                "--disable",
                "plugins",
                "--yolo",
                "-c",
                'hooks.state={"example"={enabled=false}}',
            ],
        )
        command = codex_provider().prepare(
            provider_invocation(
                executor=ex,
                driver=driver,
                sop=sop,
                prompt="probe",
                options=InvocationOptions(resume_session_id="thread-1"),
            )
        )
        argv = command.argv
        hooks_disabled = _has_arg(argv, "--disable=hooks") or _has_arg_pair(
            argv, "--disable", "hooks"
        )
        assert (getattr(command, "codex_sop", None) is not None) is want
        assert hooks_disabled
        assert _has_arg_pair(argv, "-c", 'hooks.state={"example"={enabled=false}}')
        assert _has_arg_pair(argv, "--disable", "plugins")
        assert _has_arg(argv, "--yolo") is (not want)
        if want:
            assert argv[1] == "app-server"
            assert command.codex_sop.resume == "thread-1"
            assert command.codex_sop.prompt == "probe"
        else:
            assert argv[-3:] == ["resume", "thread-1", "probe"]


def test_claude_nodes_can_use_tools_unattended() -> None:
    euid = os.geteuid() if hasattr(os, "geteuid") else 0
    for driver in ("docker", "bwrap", "local"):
        ex = models.ExecutorDefinition(
            kind="claude-code",
            binary="claude",
            args=["-p", "--output-format", "stream-json", "--permission-mode", "dontAsk"],
        )
        command = PrepareProviderCommand(ex, "probe", driver, InvocationOptions())
        assert not _has_arg(command.argv, "dontAsk")
        assert _has_arg_pair(command.argv, "--permission-mode", "bypassPermissions")
        expected = "1" if (driver != "local" or euid == 0) else ""
        got = (command.environment or {}).get("IS_SANDBOX", "")
        if WIN32 and driver == "local":
            assert got in ("", "1")
        else:
            assert got == expected, (driver, got, expected)


async def test_executor_runner_applies_driver_specific_user_config_policy(
    tmp_path: Path,
) -> None:
    cases = [
        ("local", "claude-code", "claude"),
        ("bwrap", "claude-code", "claude"),
        ("local", "codebuddy", "codebuddy"),
        ("bwrap", "codebuddy", "codebuddy"),
        ("local", "codex", "codex"),
        ("bwrap", "codex", "codex"),
    ]
    for driver, kind, binary in cases:
        sb = CapturingSandbox(str(tmp_path), driver=driver)
        ex = models.ExecutorDefinition(kind=kind, binary=binary)
        _, err = await NewExecutorRunner().run(
            None,
            sb,
            "invoke-1",
            ex,
            models.AgentDefinition(id="probe", name="Probe"),
            models.AgentAssetBundle(),
            "probe",
            InvocationOptions(),
            None,
        )
        assert err is None, (driver, kind, err)
        if kind == "claude-code":
            assert _has_arg_pair(sb.argv, "--setting-sources", "user")
            assert _has_arg(sb.argv, "--strict-mcp-config") is (driver == "local")
        elif kind == "codebuddy":
            assert _has_arg_pair(sb.argv, "--setting-sources", "none")
            assert _has_arg(sb.argv, "--strict-mcp-config")
        else:
            assert not _has_arg(sb.argv, "--ignore-user-config")
            assert not _has_arg(sb.argv, "--ignore-rules")


async def test_codebuddy_drops_tools_allowlist_when_http_mcp_present(tmp_path: Path) -> None:
    sb = CapturingSandbox(str(tmp_path), driver="local")
    ex = models.ExecutorDefinition(
        kind="codebuddy",
        binary="codebuddy",
        args=[
            "-p",
            "--tools",
            "Read,Write,Edit,Bash,Glob,Grep",
            "--max-turns",
            "180",
        ],
    )
    assets = models.AgentAssetBundle(
        mcp_servers=[
            models.MCPServerDefinition(
                id="gongfeng-delivery",
                name="工蜂",
                transport="http",
                url="https://mcp-gateway.example.com/gongfeng",
                headers={"Authorization": "Bearer test-token"},
            )
        ]
    )
    _, err = await NewExecutorRunner().run(
        None,
        sb,
        "invoke-mcp",
        ex,
        models.AgentDefinition(id="closer", name="Closer"),
        assets,
        "probe",
        InvocationOptions(),
        None,
    )
    assert err is None, err
    assert not _has_arg(sb.argv, "--tools")
    assert not _has_arg(sb.argv, "Read,Write,Edit,Bash,Glob,Grep")
    assert _has_arg_pair(sb.argv, "--mcp-config", ".agentflow/config/closer/mcp.json")
    assert _has_arg_pair(sb.argv, "--input-format", "stream-json")
    assert not _has_arg(sb.argv, "probe")


def test_clip_executor_output_bounds_raw_cli_streams() -> None:
    assert clip_executor_output("ok") == "ok"
    raw = "x" * (32 * 1024 + 4096)
    got = clip_executor_output(raw)
    assert len(got.encode("utf-8")) > 32 * 1024
    assert "output truncated" in got


def test_clip_executor_output_keeps_multibyte_runes_whole() -> None:
    raw = "x" + "失" * (32 * 1024 // 3 + 10)
    got = clip_executor_output(raw)
    assert got.encode("utf-8").decode("utf-8") == got
    assert "output truncated" in got


def test_clip_tool_message_keeps_multibyte_runes_whole() -> None:
    got = pt.clip_tool_msg("x" + "失败" * 100)
    assert got.encode("utf-8").decode("utf-8") == got
    assert got.endswith("…")
    assert len(got.encode("utf-8")) <= 180 + len("…".encode())


def test_clip_on_rune_boundary_bounds_backoff_on_malformed_input() -> None:
    got = clip_on_rune_boundary("x" + "\x80" * 50, 20)
    assert got
    assert len(got.encode("utf-8")) <= 20


async def test_oversized_prompt_moves_off_argv_into_system_file(tmp_path: Path) -> None:
    sb = CapturingSandbox(str(tmp_path), driver="local")
    ex = models.ExecutorDefinition(kind="codebuddy", binary="codebuddy", args=["-p"])
    prompt = "产物正文" * (mat_max_argv_prompt_bytes() // 12 + 100)
    _, err = await NewExecutorRunner().run(
        None,
        sb,
        "invoke-big",
        ex,
        models.AgentDefinition(id="closer", name="Closer"),
        models.AgentAssetBundle(),
        prompt,
        InvocationOptions(),
        None,
    )
    assert err is None, err
    assert "产物正文" not in sb.argv[-1]
    sys_text = (tmp_path / ".agentflow" / "closer" / "agent-system.md").read_text(
        encoding="utf-8"
    )
    assert "本次节点任务书" in sys_text
    assert "产物正文" in sys_text


def mat_max_argv_prompt_bytes() -> int:
    from hhcortex.runtime.provider import MAX_ARGV_PROMPT_BYTES

    return int(MAX_ARGV_PROMPT_BYTES)


def test_provider_isolation_keeps_only_invocation_plugin_directory() -> None:
    for kind in ("claude-code", "codebuddy"):
        argv = [kind, "--plugin-dir", "/repo/.claude/plugins/untrusted"]
        runtime_root = ".agentflow/invoke-1"
        if kind == "claude-code":
            argv = isolate_claude_flags(argv, runtime_root + "/agent-system.md")
        else:
            argv = isolate_code_buddy_flags(argv)
        argv = [*argv, "--plugin-dir", runtime_root]
        plugins = 0
        for index, arg in enumerate(argv):
            if arg == "--plugin-dir" and index + 1 < len(argv):
                plugins += 1
                assert argv[index + 1] == runtime_root
        assert plugins == 1, (kind, argv)


def test_docker_workspace_exec_avoids_runc_workdir_flag() -> None:
    got = sd.docker_workspace_exec_argv(["codebuddy", "--print"])
    text = " ".join(got)
    assert "-w" not in text
    assert got[0] == "sh"
    assert "cd /workspace" in got[2]
    assert "/workspace/.agentflow/runtime/bin" in got[2]
    assert got[-2:] == ["codebuddy", "--print"]


def test_docker_workspace_exec_drops_inner_login_shell() -> None:
    got = sd.docker_workspace_exec_argv(["sh", "-lc", "agentflow mcp list"])
    assert len(got) >= 6
    assert got[3:6] == ["sh", "-c", "agentflow mcp list"]


def test_adapter_requires_terminal_result() -> None:
    adapter = runtime_protocol.new_protocol_adapter(
        models.ExecutorDefinition(kind="codebuddy", protocol="stream-json"), None
    )
    assert not adapter.finished() and not adapter.failed
    adapter.handle(
        models.TelemetryEvent(
            name="process.stdout",
            message='{"type":"result","is_error":true,"result":"boom"}',
        )
    )
    assert adapter.finished() and adapter.failed
    assert adapter.result == "boom"


def test_codebuddy_telemetry_adapter() -> None:
    events: list[Any] = []
    adapter = runtime_protocol.new_protocol_adapter(
        models.ExecutorDefinition(
            kind="codebuddy", protocol="stream-json", model="deepseek-v4-pro-ioa"
        ),
        events.append,
    )
    lines = [
        '{"type":"system","subtype":"init","session_id":"session-1","model":"deepseek-v4-pro-ioa","permissionMode":"dontAsk"}',
        '{"type":"stream_event","session_id":"session-1","event":{"type":"content_block_start","content_block":{"type":"tool_use","id":"tool-1","name":"Write","input":{"file_path":"result.txt"}}}}',
        '{"type":"stream_event","session_id":"session-1","event":{"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"checking"}}}',
        '{"type":"stream_event","session_id":"session-1","event":{"type":"message_stop"}}',
        '{"type":"result","subtype":"success","session_id":"session-1","result":"done","duration_ms":100,"num_turns":1,"usage":{"input_tokens":120,"output_tokens":30,"cache_read_input_tokens":10,"cache_creation_input_tokens":20}}',
    ]
    for line in lines:
        adapter.handle(models.TelemetryEvent(name="process.stdout", message=line))
    assert adapter.result == "done"
    initialized = tool = reasoning = usage = False
    for event in events:
        if event.name == "agent.initialized":
            initialized = event.model == "deepseek-v4-pro-ioa" and event.session_id == "session-1"
        elif event.name == "tool.call":
            tool = (
                event.tool_call_id == "tool-1"
                and "Write" in event.message
                and "result.txt" in event.message
            )
        elif event.name == "agent.reasoning":
            reasoning = event.message == "checking"
        elif event.name == "usage.final":
            usage = event.usage is not None and event.usage.total_tokens == 150
    assert initialized and tool and reasoning and usage


async def test_materialize_never_writes_process_environment_to_run_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEBUDDY_API_KEY", "ck_secret")
    await materialize(
        str(tmp_path),
        "context-probe",
        models.ExecutorDefinition(kind="codebuddy"),
        models.AgentDefinition(id="fixer", name="Fixer"),
        models.AgentAssetBundle(),
    )
    raw = (
        tmp_path / ".agentflow" / "runtime" / "context-probe" / "run-context.json"
    ).read_text(encoding="utf-8")
    assert "ck_secret" not in raw
    assert '"env"' not in raw


def test_summarize_tool_call_includes_command_and_path() -> None:
    assert "git push" in pt.summarize_tool_call("Bash", {"command": "git push origin HEAD"})
    assert pt.summarize_tool_call("Write", {"path": "fix-report.md"}) == "Write fix-report.md"


def test_tool_call_waits_for_input_json_delta() -> None:
    events: list[Any] = []
    adapter = runtime_protocol.new_protocol_adapter(
        models.ExecutorDefinition(
            kind="codebuddy", protocol="stream-json", model="deepseek-v4-pro-ioa"
        ),
        events.append,
    )
    lines = [
        '{"type":"stream_event","session_id":"s1","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"Bash","input":{}}}}',
        '{"type":"stream_event","session_id":"s1","event":{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"command\\":\\"git status\\"}"}}}',
        '{"type":"stream_event","session_id":"s1","event":{"type":"content_block_stop","index":0}}',
        '{"type":"user","session_id":"s1","message":{"content":[{"type":"tool_result","tool_use_id":"t1","content":[{"type":"text","text":"On branch main\\nnothing to commit"}]}]}}',
    ]
    for line in lines:
        adapter.handle(models.TelemetryEvent(name="process.stdout", message=line))
    start = finish = ""
    starts = 0
    for event in events:
        if event.name != "tool.call":
            continue
        if event.phase == "start":
            starts += 1
            start = event.message
        if event.phase == "finish":
            finish = event.message
    assert starts == 1
    assert start != "Bash" and "git status" in start
    assert "tool result" not in finish
    assert "nothing to commit" not in finish
    assert "\n" not in finish
    assert finish != ""


async def test_mcp_startup_wait_reaches_codebuddy_process(tmp_path: Path) -> None:
    probe_script = (
        "import os;print('|'.join(["
        "os.environ.get('CODEBUDDY_FIRST_RUN_MCP_PREWAIT_TIMEOUT_MS',''),"
        "os.environ.get('HOME','')]))"
    )
    ephemeral = CommandSpec(
        argv=[sys.executable, "-c", probe_script],
        provider="codebuddy",
        private_home=True,
    ).with_mcp_startup_wait(30000)
    durable = CommandSpec(
        argv=[sys.executable, "-c", probe_script], provider="codebuddy"
    ).with_mcp_startup_wait(30000).with_private_home_dir(str(tmp_path / "home"))
    for name, command in (("ephemeral", ephemeral), ("durable", durable)):
        output, err = await ExecuteLocalCommand(
            None, str(tmp_path), command, RunCredentials(), None
        )
        assert err is None, (name, err)
        wait, home = (output.strip().split("|", 1) + [""])[:2]
        assert wait == "30000", (name, output)
        assert home != "", (name, output)
    for command in (
        CommandSpec(provider="codex").with_mcp_startup_wait(1000),
        CommandSpec(provider="codebuddy").with_mcp_startup_wait(0),
    ):
        assert "CODEBUDDY_FIRST_RUN_MCP_PREWAIT_TIMEOUT_MS" not in (
            command.environment or {}
        )


# ---------------------------------------------------------------------------
# Git-derived workspace restore / lock cases (POSIX-gated in this suite)


@POSIX
@NO_GIT
async def test_restore_legacy_workspace_agent_config(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    repository = workspace / "repo"
    repository.mkdir(parents=True)
    _run_git(str(repository), "init", "-b", "main")
    _run_git(str(repository), "config", "user.email", "agentflow@test.local")
    _run_git(str(repository), "config", "user.name", "AgentFlow Test")
    paths = ["AGENTS.md", "subdir/CLAUDE.md", ".codex/config.toml", "app.txt"]
    for name in paths:
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original\n", encoding="utf-8")
    _run_git(str(repository), "add", "-A")
    _run_git(str(repository), "commit", "-m", "baseline")
    _run_git(str(repository), "update-index", "--skip-worktree", *paths)
    exclude = repository / ".git" / "info" / "exclude"
    kept = "*.generated\n" + gi.AGENT_FLOW_GIT_EXCLUDE_BLOCK + "/tmp/\n"
    exclude.write_text(
        "*.generated\n"
        + gi.LEGACY_PROJECT_AGENT_GIT_EXCLUDE_BLOCK
        + gi.AGENT_FLOW_GIT_EXCLUDE_BLOCK
        + "/tmp/\n",
        encoding="utf-8",
    )
    repos = [type("Repo", (), {"workspace_dir": "repo"})()]
    await gi.restore_legacy_workspace_agent_config(None, str(workspace), repos)
    for name in paths[:-1]:
        assert _run_git(str(repository), "ls-files", "-v", "--", name).startswith("H ")
    assert _run_git(str(repository), "ls-files", "-v", "--", "app.txt").startswith("S ")
    assert exclude.read_text(encoding="utf-8") == kept


@POSIX
@NO_GIT
async def test_agent_flow_git_exclude_survives_stash_untracked(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _run_git(str(workspace), "init", "-b", "main")
    _run_git(str(workspace), "config", "user.email", "agentflow@test.local")
    _run_git(str(workspace), "config", "user.name", "AgentFlow Test")
    mat.ensure_control_root(str(workspace))
    hook = workspace / ".agentflow" / "hooks" / "codebuddy" / "hook.py"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (workspace / "tracked.txt").write_text("change\n", encoding="utf-8")
    _run_git(str(workspace), "add", "tracked.txt")
    _run_git(str(workspace), "commit", "-m", "baseline")
    (workspace / "tracked.txt").write_text("dirty\n", encoding="utf-8")
    _run_git(str(workspace), "stash", "push", "-u", "-m", "agentflow-test")
    assert hook.exists()
