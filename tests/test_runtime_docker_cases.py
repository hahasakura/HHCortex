"""These cases exercise the Docker sandbox with fake Docker CLIs: lifecycle and
credential masking, privileged sandbox machine settings, cgroup setup, relay
networks, discovery/build helpers, image cache reclamation, unsafe cwd
recovery, missing container invalidation and container identity recovery.

The fake CLIs are Python dispatchers with argument matching rather than POSIX shell scripts. On Windows a ``docker.cmd`` launcher is put on PATH, and executable resolution uses ``shutil.which``. cmd.exe truncates arguments at newlines, so the cgroup setup fake on Windows only observes the first line of the multiline setup script; the test verifies the call prefix and the production script constant separately. The Linux-only subreaper interactive input test is skipped outside Linux. Some classifier and inspection helpers also overlap ``tests/test_runtime_sandbox_docker.py``; this file keeps the full scenarios intact.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import DockerfileDefinition, SandboxProfile
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import workspace_terminal_sandbox as wts
from hhcortex.runtime.command_binding import BIND_EXTRA, bind_command
from hhcortex.runtime.conversation_docker_process import (
    docker_conversation_process_argv,
)
from hhcortex.runtime.core import CommandSpec, RunCredentials, SandboxRequirements
from hhcortex.runtime.privileged_sandbox import with_privileged_sandbox_setting
from hhcortex.runtime.remote_sandbox import open_remote_sandbox
from hhcortex.runtime.sandbox_environment import SandboxResources
from hhcortex.runtime.sandbox_image_cache import (
    LEGACY_DOCKER_IMAGE_PREFIX,
    RUNNER_DOCKER_IMAGE_PREFIX,
    DockerImageCache,
    docker_image_digest,
    new_docker_image_cache,
)
from hhcortex.runtime.sandbox_manager import Manager

_ENV_KEYS = (
    "AGENTFLOW_ALLOW_PRIVILEGED_SANDBOX",
    "AGENTFLOW_CONVERSATION_DOCKER_NETWORK",
    "AGENTFLOW_CONVERSATION_RELAY_HOST",
    "AGENTFLOW_DOCKER_NETWORK",
    "AGENTFLOW_DOCKER_SANDBOX_CPU_MILLICORES",
    "AGENTFLOW_DOCKER_SANDBOX_MEMORY_MIB",
    "AGENTFLOW_DOCKER_SANDBOX_PIDS",
    "AGENTFLOW_DOCKER_SANDBOX_STORAGE_MIB",
    "AGENTFLOW_ISOLATED_IMAGE",
    "AGENTFLOW_RUNTIME_CLI_DIR",
    "AGENTFLOW_SKIP_CODEBUDDY_INSTALL",
    "CVR_DOCKER_CACHE_TAGS",
    "CVR_DOCKER_CGROUPNS",
    "CVR_DOCKER_CREATE_ARGS",
    "CVR_DOCKER_EXISTING_PRIVILEGED",
    "CVR_DOCKER_IMAGE_LOG",
    "CVR_DOCKER_LOG",
    "CVR_DOCKER_MARKER",
    "CVR_DOCKER_REFERENCED_IMAGE",
    "CVR_DOCKER_REUSE",
    "CVR_DOCKER_STATE",
    "CVR_DOCKER_UNREMOVABLE_IMAGE",
    "CVR_DOCKER_WORKSPACE",
)


@pytest.fixture(autouse=True)
def _isolate_docker_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    from hhcortex.runtime import git_workspace_tools

    monkeypatch.setattr(
        git_workspace_tools,
        "ensure_docker_git_tools_directory",
        lambda root: None,
    )
    if os.name == "nt":
        _patch_windows_cmd_launchers(monkeypatch)
    sd.reset_docker_available_cache()
    sd.reset_docker_ready_cache()
    yield
    sd.reset_docker_available_cache()
    sd.reset_docker_ready_cache()


def _quote_windows_arg(arg: str) -> str:
    if arg == "":
        return '""'
    parts = ['"']
    backslashes = 0
    for ch in arg:
        if ch == "\\":
            backslashes += 1
            continue
        if ch == '"':
            parts.append("\\" * (backslashes * 2 + 1))
            parts.append('"')
            backslashes = 0
            continue
        if backslashes:
            parts.append("\\" * backslashes)
            backslashes = 0
        parts.append(ch)
    if backslashes:
        parts.append("\\" * (backslashes * 2))
    parts.append('"')
    return "".join(parts)


def _windows_cmd_line(args: tuple[Any, ...]) -> str | None:
    if not args:
        return None
    first = args[0]
    if not isinstance(first, (str, os.PathLike)):
        return None
    executable = os.fspath(first)
    if not executable.lower().endswith((".cmd", ".bat")):
        return None
    return " ".join(
        _quote_windows_arg(
            os.fspath(arg) if isinstance(arg, os.PathLike) else str(arg)
        )
        for arg in args
    )


def _patch_windows_cmd_launchers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quote arguments passed to ``.cmd`` fakes on Windows.

    Python's ``list2cmdline`` only quotes arguments with spaces/quotes, so
    cmd.exe would interpret characters such as ``|`` in arguments as command
    operators before the fake launcher runs. Real Docker is an ``.exe`` and is
    unaffected; this adapter only applies to the test fake launchers.
    """
    real_run = subprocess.run

    def run_wrapper(args: Any, *pargs: Any, **kwargs: Any) -> Any:
        if isinstance(args, (list, tuple)):
            cmdline = _windows_cmd_line(tuple(args))
            if cmdline is not None:
                args = cmdline
        return real_run(args, *pargs, **kwargs)

    real_exec = asyncio.create_subprocess_exec
    real_shell = asyncio.create_subprocess_shell

    async def exec_wrapper(*args: Any, **kwargs: Any) -> Any:
        cmdline = _windows_cmd_line(args)
        if cmdline is not None:
            return await real_shell(cmdline, **kwargs)
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_wrapper)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_wrapper)


def _install_fake_docker(tmp_path: Path, body: str) -> Path:
    """Install a fake ``docker`` executable under ``tmp_path/fakebin``."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    source = (
        "import json\n"
        "import os\n"
        "import pathlib\n"
        "import sys\n"
        "\n"
        "args = sys.argv[1:]\n"
        'joined = " ".join(args)\n'
        "\n"
        + textwrap.dedent(body)
        + "\n"
    )
    if os.name == "nt":
        script = bin_dir / "docker_fake.py"
        script.write_text(source, encoding="utf-8")
        launcher = bin_dir / "docker.cmd"
        launcher.write_bytes(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n'.encode()
        )
    else:
        launcher = bin_dir / "docker"
        launcher.write_bytes((f"#!{sys.executable}\n" + source).encode("utf-8"))
        launcher.chmod(0o755)
    return bin_dir


def _install_fake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path | None = None,
    body: str | None = None,
) -> Path:
    bin_dir = _install_fake_docker(tmp_path, body if body is not None else _SHARED_FAKE)
    old_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + old_path)
    if workspace is not None:
        monkeypatch.setenv("CVR_DOCKER_WORKSPACE", str(workspace))
    sd.reset_docker_available_cache()
    sd.reset_docker_ready_cache()
    return bin_dir


_SHARED_FAKE = """\
workspace = os.environ.get("CVR_DOCKER_WORKSPACE", "")
log_path = os.environ.get("CVR_DOCKER_IMAGE_LOG", "")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(joined + "\\n")
if len(args) >= 2 and args[0] == "inspect" and args[1] == "-f":
    sys.stdout.write("/agentflow-cvr\\t" + workspace + "\\n")
    sys.exit(0)
if joined.startswith("inspect --type container --format ") and joined.endswith(" box"):
    existing_privileged = (
        os.environ.get("CVR_DOCKER_EXISTING_PRIVILEGED", "false") == "true"
    )
    payload = {
        "mounts": [{"Destination": "/workspace", "Source": workspace}],
        "privileged": existing_privileged,
    }
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.exit(0)
if joined.startswith("inspect --type container "):
    sys.stderr.write("Error: No such container\\n")
    sys.exit(1)
if joined.startswith("inspect --format {{.State.Running}}|{{.Id}}|{{.State.StartedAt}} "):
    sys.stdout.write("true|container-id|now\\n")
    sys.exit(0)
if joined.startswith("image inspect --format {{.Config.User}} "):
    sys.exit(0)
if joined.startswith("image inspect "):
    sys.exit(1)
if joined.startswith("images "):
    sys.stdout.write(os.environ.get("CVR_DOCKER_CACHE_TAGS", "") + "\\n")
    sys.exit(0)
if joined.startswith("ps -aq --filter ancestor="):
    if joined == "ps -aq --filter ancestor=" + os.environ.get(
        "CVR_DOCKER_REFERENCED_IMAGE", ""
    ):
        sys.stdout.write("id1\\n")
    sys.exit(0)
if joined.startswith("rmi "):
    if joined == "rmi " + os.environ.get("CVR_DOCKER_UNREMOVABLE_IMAGE", ""):
        sys.stderr.write("Error response from daemon: conflict\\n")
        sys.exit(1)
    sys.exit(0)
if joined.startswith("ps -aq --filter "):
    sys.stdout.write("id1\\n")
    sys.exit(0)
if joined.startswith("inspect "):
    sys.exit(1)
if joined.startswith("exec "):
    sys.stdout.write("/workspace\\n")
    sys.exit(0)
if joined.startswith("create "):
    args_path = os.environ.get("CVR_DOCKER_CREATE_ARGS", "")
    if args_path:
        with open(args_path, "w", encoding="utf-8") as handle:
            for arg in args:
                handle.write(arg + "\\n")
    sys.exit(0)
sys.exit(0)
"""


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Docker child subreaper runs on Linux (skipped on win32)",
)
def test_docker_conversation_process_preserves_interactive_input(tmp_path: Path) -> None:
    if shutil.which("python3") is None:
        pytest.skip("Python3 is required by the Docker conversation supervisor")
    pid = tmp_path / "owned-process.pid"
    argv = docker_conversation_process_argv(
        str(pid),
        ["sh", "-c", "read first; read second; printf '%s/%s' \"$first\" \"$second\""],
    )
    result = subprocess.run(
        argv,
        input=b"initialize\nthread/resume\n",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stdout
    assert result.stdout == b"initialize/thread/resume"
    assert pid.read_text(encoding="utf-8").strip() != ""


async def test_docker_sandbox_lifecycle_with_fake_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _install_fake(tmp_path, monkeypatch, workspace)
    dockerfile = DockerfileDefinition(
        id="cvR",
        content="FROM scratch\n",
        files={"asset.txt": "asset"},
    )
    profile = SandboxProfile(
        driver="docker",
        read_only_root_fs=True,
        environment={"A": "1"},
    )
    sb, err = await sd.create_docker(
        None,
        "cvR-run",
        str(workspace),
        profile,
        SandboxRequirements(bun_fs=True),
        dockerfile,
    )
    assert err is None and sb is not None
    assert sb.id() == "cvR-run"
    assert sb.workspace == str(workspace)
    assert sb.driver() == "docker"
    extra_value = "test-extra-credential"
    command = CommandSpec(
        argv=["sh", "-lc", "echo ok"],
        credential_bindings=[BIND_EXTRA],
        extra_credential_env={"DEPLOYMENT_VALUE": "registry"},
        environment={"B": "2"},
    )
    bound = await bind_command(
        None,
        sb,
        str(workspace),
        command,
        RunCredentials(extra={"registry": extra_value}),
    )
    started = ""
    events: list[Any] = []

    def sink(event: Any) -> None:
        nonlocal started
        events.append(event)
        if getattr(event, "name", "") == "process.started":
            started = getattr(event, "message", "")

    out, err = await sb.exec(None, bound, sink)
    assert err is None and "/workspace" in out
    assert extra_value not in started
    assert "-e DEPLOYMENT_VALUE " in started
    assert "B=2" in started
    assert sb.started is True and sb.built_image != ""
    assert await sb.bind_workspace(None) is None
    sb.invalidate()
    assert sb.started is False
    assert await sb.recreate(None) is None
    assert await sb.close(None) is None


async def test_docker_sandbox_privileged_requires_execution_machine_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_variable = "AGENTFLOW_ALLOW_PRIVILEGED_SANDBOX"
    monkeypatch.setenv(legacy_variable, "true")
    profile = SandboxProfile(
        driver="docker",
        privileged=True,
        environment={legacy_variable: "true"},
    )
    resources = SandboxResources(
        dockerfile=DockerfileDefinition(content="FROM scratch")
    )
    manager = Manager(str(tmp_path / "manager"))
    _sandbox, err = await manager.acquire_run(
        None,
        "privileged",
        profile,
        SandboxRequirements(),
        RunCredentials(),
        resources,
    )
    assert err is not None and "已关闭" in str(err)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _sandbox, err = await open_remote_sandbox(
        None,
        "privileged",
        str(workspace),
        profile,
        SandboxRequirements(),
        resources,
    )
    assert err is not None and "已关闭" in str(err)
    monkeypatch.setenv(legacy_variable, "false")
    ctx = with_privileged_sandbox_setting(None, lambda ctx: True)
    sandbox, err = await open_remote_sandbox(
        ctx,
        "privileged",
        str(workspace),
        profile,
        SandboxRequirements(),
        resources,
    )
    assert err is None and sandbox is not None


async def test_docker_sandbox_honors_privileged_sandbox_setting_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _install_fake(tmp_path, monkeypatch, workspace)
    profile = SandboxProfile(driver="docker", privileged=True)
    resources = SandboxResources(
        dockerfile=DockerfileDefinition(content="FROM scratch")
    )
    enabled = False
    ctx = with_privileged_sandbox_setting(None, lambda ctx: enabled)

    async def open_sandbox() -> tuple[Any, Any]:
        return await open_remote_sandbox(
            ctx,
            "privileged",
            str(workspace),
            profile,
            SandboxRequirements(),
            resources,
        )

    sandbox, err = await open_sandbox()
    assert err is not None and "已关闭" in str(err)
    enabled = True
    sandbox, err = await open_sandbox()
    assert err is None and sandbox is not None
    try:
        enabled = False
        err = await sandbox.ensure_started(ctx)
        assert err is not None and "已关闭" in str(err)
        enabled = True
        assert await sandbox.ensure_started(ctx) is None
        enabled = False
        err = await sandbox.recreate(ctx)
        assert err is not None and "已关闭" in str(err)
    finally:
        await sandbox.close(ctx)


@pytest.mark.parametrize("privileged", [True, False], ids=["enable", "disable"])
async def test_docker_sandbox_replaces_container_when_privilege_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, privileged: bool
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _install_fake(tmp_path, monkeypatch, workspace)
    args_file = tmp_path / "create-args"
    monkeypatch.setenv("CVR_DOCKER_CREATE_ARGS", str(args_file))
    monkeypatch.setenv(
        "CVR_DOCKER_EXISTING_PRIVILEGED",
        "true" if not privileged else "false",
    )
    monkeypatch.setattr(sd, "_geteuid", lambda: 1234)
    monkeypatch.setattr(sd, "_getegid", lambda: 5678)
    sandbox = sd.DockerSandbox(
        name="box",
        workspace=str(workspace),
        profile=SandboxProfile(
            driver="docker",
            privileged=privileged,
            read_only_root_fs=True,
        ),
        dockerfile=DockerfileDefinition(content="FROM scratch"),
        privileged_setting=lambda ctx: True,
    )
    assert await sandbox.bind_workspace(None) is None
    data = args_file.read_text(encoding="utf-8")
    args = data.strip().split("\n")
    assert ("--privileged" in args) == privileged
    assert ("--cgroupns=private" in args) == privileged
    assert ("--cap-drop=ALL" in args) != privileged
    assert ("no-new-privileges" in args) == (not privileged)
    assert "--read-only" in args
    assert "\n--user\n1234:5678\n" in data


_CGROUP_CREATE_FAKE = """\
log_path = os.environ.get("CVR_DOCKER_LOG", "")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(joined + "\\n")
workspace = os.environ.get("CVR_DOCKER_WORKSPACE", "")
if joined.startswith("inspect --type container --format ") and joined.endswith(" box"):
    if os.environ.get("CVR_DOCKER_REUSE", "0") == "1":
        payload = {
            "mounts": [{"Destination": "/workspace", "Source": workspace}],
            "privileged": True,
            "cgroupnsMode": os.environ.get("CVR_DOCKER_CGROUPNS", ""),
        }
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.exit(0)
    sys.stderr.write("Error: No such container\\n")
    sys.exit(1)
if joined.startswith("image inspect "):
    sys.exit(0)
if joined.startswith("exec box "):
    sys.stdout.write("/workspace\\n")
    sys.exit(0)
sys.exit(0)
"""

_CGROUP_FAILURE_FAKE = """\
log_path = os.environ.get("CVR_DOCKER_LOG", "")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(joined + "\\n")
if joined.startswith("inspect --type container --format ") and joined.endswith(" box"):
    sys.stderr.write("Error: No such container\\n")
    sys.exit(1)
if joined.startswith("image inspect "):
    sys.exit(0)
if joined.startswith("exec --user 0:0 box "):
    sys.stderr.write("write error: device or resource busy\\n")
    sys.exit(1)
if joined.startswith("exec box "):
    sys.stdout.write("/workspace\\n")
    sys.exit(0)
sys.exit(0)
"""


@pytest.mark.parametrize(
    ("privileged", "reuse", "cgroupns", "want_create"),
    [
        pytest.param(True, False, "", True, id="privileged create"),
        pytest.param(True, True, "private", False, id="privileged reuse"),
        pytest.param(True, True, "host", True, id="privileged host cgroupns recreated"),
        pytest.param(False, False, "", True, id="unprivileged create"),
    ],
)
async def test_docker_sandbox_prepares_privileged_cgroup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    privileged: bool,
    reuse: bool,
    cgroupns: str,
    want_create: bool,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log_file = tmp_path / "docker.log"
    _install_fake(tmp_path, monkeypatch, workspace, _CGROUP_CREATE_FAKE)
    monkeypatch.setenv("CVR_DOCKER_LOG", str(log_file))
    if reuse:
        monkeypatch.setenv("CVR_DOCKER_REUSE", "1")
        monkeypatch.setenv("CVR_DOCKER_CGROUPNS", cgroupns)
    sandbox = sd.DockerSandbox(
        name="box",
        workspace=str(workspace),
        profile=SandboxProfile(
            driver="docker",
            privileged=privileged,
            read_only_root_fs=True,
        ),
        dockerfile=DockerfileDefinition(content="FROM scratch"),
        privileged_setting=lambda ctx: True,
    )
    assert await sandbox.bind_workspace(None) is None
    calls = log_file.read_text(encoding="utf-8")
    has_create = "create --name box " in calls
    assert has_create == want_create, calls
    if want_create and privileged:
        assert " --privileged --cgroupns=private " in calls
    has_cgroup_setup = "exec --user 0:0 box sh -c " in calls
    if sys.platform == "win32":
        # cmd.exe truncates arguments at newlines, so the fake CLI only sees
        # the first line of the setup script on Windows. Verify the call
        # prefix here and the production script constant separately.
        has_cgroup_setup = (
            has_cgroup_setup
            and "exec --user 0:0 box sh -c set -eu" in calls
            and "/sys/fs/cgroup/init" in sd.PRIVILEGED_DOCKER_CGROUP_SETUP_SCRIPT
            and "cgroup.subtree_control"
            in sd.PRIVILEGED_DOCKER_CGROUP_SETUP_SCRIPT
        )
    else:
        has_cgroup_setup = (
            has_cgroup_setup
            and "/sys/fs/cgroup/init" in calls
            and "cgroup.subtree_control" in calls
        )
    assert has_cgroup_setup == privileged, calls


async def test_docker_sandbox_prepares_privileged_cgroup_failure_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log_file = tmp_path / "docker.log"
    _install_fake(tmp_path, monkeypatch, workspace, _CGROUP_FAILURE_FAKE)
    monkeypatch.setenv("CVR_DOCKER_LOG", str(log_file))
    sandbox = sd.DockerSandbox(
        name="box",
        workspace=str(workspace),
        profile=SandboxProfile(driver="docker", privileged=True),
        dockerfile=DockerfileDefinition(content="FROM scratch"),
        privileged_setting=lambda ctx: True,
    )
    err = await sandbox.bind_workspace(None)
    assert err is not None
    assert "prepare privileged sandbox cgroup" in str(err)
    assert sandbox.started is False
    calls = log_file.read_text(encoding="utf-8")
    assert "rm -f box" in calls


@pytest.mark.parametrize(
    ("private_home", "conversation", "runner_login_relay", "invalid_relay_config", "want_network"),
    [
        pytest.param(True, False, False, False, "sop-network", id="LOOP with private home"),
        pytest.param(True, False, False, True, "sop-network", id="LOOP ignores invalid conversation settings"),
        pytest.param(False, True, False, False, "chat-network", id="conversation"),
        pytest.param(False, False, True, False, "chat-network", id="Codex login relay"),
    ],
)
async def test_docker_sandbox_uses_relay_network_only_when_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    private_home: bool,
    conversation: bool,
    runner_login_relay: bool,
    invalid_relay_config: bool,
    want_network: str,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    args_file = tmp_path / "create-args"
    _install_fake(tmp_path, monkeypatch, workspace)
    monkeypatch.setenv("CVR_DOCKER_CREATE_ARGS", str(args_file))
    monkeypatch.setenv("AGENTFLOW_DOCKER_NETWORK", "sop-network")
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_DOCKER_NETWORK", "chat-network")
    monkeypatch.setenv(
        "AGENTFLOW_CONVERSATION_RELAY_HOST",
        "invalid/relay" if invalid_relay_config else "host.docker.internal",
    )
    requirements = SandboxRequirements(
        private_home=private_home,
        runner_login_relay=runner_login_relay,
    )
    if conversation:
        conversation_root = tmp_path / "conversation"
        conversation_root.mkdir()
        requirements.conversation_root = str(conversation_root)
    sandbox, err = await sd.create_docker(
        None,
        "network-policy",
        str(workspace),
        SandboxProfile(driver="docker"),
        requirements,
        DockerfileDefinition(content="FROM scratch"),
    )
    assert err is None and sandbox is not None
    try:
        err = await sandbox.bind_workspace(None)
        assert err is None
        args_text = args_file.read_text(encoding="utf-8")
        assert args_text.count("\n--network\n") == 1
        assert f"\n--network\n{want_network}\n" in args_text
        uses_gateway = "\n--add-host\nhost.docker.internal:host-gateway\n" in args_text
        assert uses_gateway == (conversation or runner_login_relay)
    finally:
        await sandbox.close(None)


async def test_docker_discovery_images_and_build_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _install_fake(tmp_path, monkeypatch, workspace)
    info, err = await sd.inspect_docker_workspace(None, "box")
    assert err is None and info is not None
    assert info.source == str(workspace)
    assert info.legacy_masks is False
    found, err = await sd.docker_sandboxes_under(None, str(tmp_path))
    assert err is None and found == {"agentflow-cvr": workspace.name}
    mounts, err = await sd.collect_docker_sandbox_mounts(None, ["id1"])
    assert err is None and "agentflow-cvr" in mounts
    assert sd.docker_object_gone("No such container", OSError()) is True
    assert sd.docker_object_gone("", None) is False
    dockerfile = DockerfileDefinition(
        id="../bad",
        content="FROM scratch",
        files={"Dockerfile": "ignored", "sub/a": "a"},
    )
    build_dir, err = sd.prepare_dockerfile_build_context(str(workspace), dockerfile)
    assert err is None
    assert os.path.isfile(os.path.join(build_dir, "sub", "a"))
    image, release, err = await DockerImageCache().acquire(
        None, str(workspace), dockerfile
    )
    assert err is None and image.startswith(RUNNER_DOCKER_IMAGE_PREFIX)
    assert callable(release)
    release()
    sandbox, err = await sd.create_docker(
        None,
        "x",
        str(workspace),
        SandboxProfile(),
        SandboxRequirements(),
        DockerfileDefinition(),
    )
    assert sandbox is None and err is not None


def test_docker_argument_and_error_branches() -> None:
    got = sd.docker_workspace_exec_argv(None)  # type: ignore[arg-type]
    assert "pwd" in " ".join(got)
    got = sd.docker_workspace_exec_argv(["bash", "-lc", "echo x"])
    assert len(got) >= 3 and got[-2] == "-c" and "-c" in got
    assert sd.drop_shell_login_flag(["tool", "-lc"])[1] == "-lc"
    for text in (
        "No such exec instance",
        "No such container",
        "container not found",
        "Error response from daemon: box is not running",
    ):
        base = OSError("no such file or directory")
        joined = RuntimeError(f"{text}: {base}")
        assert sd.looks_like_docker_exec_gone(text)
        assert sd.is_missing_docker_exec(joined)
        assert sd.is_sandbox_interrupt(joined)
    assert sd.is_sandbox_interrupt(asyncio.CancelledError())
    assert not sd.is_sandbox_interrupt(None)
    assert sd.is_cwd_mount_failure(
        RuntimeError("exit status 126: invalid argument")
    )
    assert not sd.is_docker_cwd_unsafe("", None)
    line = "Error response from daemon: No such container: box"
    assert sd.docker_interrupt_excerpt("noise\n" + line + "\n") == line
    base_err = RuntimeError("invalid argument")
    annotated = sd.annotate_docker_exec_error(line, base_err)
    assert annotated is not None and annotated is not base_err
    assert sd.ephemeral_docker_image(sd.temp_docker_image_name("x"))
    assert not sd.ephemeral_docker_image(RUNNER_DOCKER_IMAGE_PREFIX + "x")


async def test_docker_manager_reclaims_cached_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log_file = tmp_path / "docker.log"
    _install_fake(tmp_path, monkeypatch, workspace)
    manager = Manager(str(workspace))
    manager.configure_docker_image_cache("owner")
    peer = Manager(str(workspace))
    peer.configure_docker_image_cache("peer")
    owner_replica = Manager(str(workspace))
    owner_replica.configure_docker_image_cache("owner")
    digest = "0123456789abcdef"
    stale = manager.image_cache.prefix + digest
    pending = manager.image_cache.prefix + "1123456789abcdef"
    referenced = manager.image_cache.prefix + "2123456789abcdef"
    recipe = DockerfileDefinition(content="FROM scratch")
    keep = manager.image_cache.prefix + docker_image_digest(recipe)
    monkeypatch.setenv(
        "CVR_DOCKER_CACHE_TAGS",
        "\n".join(
            [
                keep,
                pending,
                referenced,
                stale,
                stale,
                peer.image_cache.prefix + digest,
                RUNNER_DOCKER_IMAGE_PREFIX + digest,
                LEGACY_DOCKER_IMAGE_PREFIX + digest,
            ]
        ),
    )
    monkeypatch.setenv("CVR_DOCKER_REFERENCED_IMAGE", referenced)
    monkeypatch.setenv("CVR_DOCKER_IMAGE_LOG", str(log_file))
    release, err = owner_replica.image_cache.retain(None, pending)
    assert err is None
    try:
        count, err = await manager.reclaim_cached_docker_images(None, [recipe])
        assert err is None and count == 1
    finally:
        release()
    logged = log_file.read_text(encoding="utf-8")
    assert f"--filter reference={manager.image_cache.prefix}*:latest" in logged
    assert f"rmi {stale}\n" in logged
    assert logged.count("\nrmi ") == 1


async def test_docker_image_cache_reclaim_continues_after_removal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _install_fake(tmp_path, monkeypatch, workspace)
    cache = new_docker_image_cache(str(workspace), "owner")
    blocked = cache.prefix + "0123456789abcdef"
    stale = cache.prefix + "1123456789abcdef"
    monkeypatch.setenv("CVR_DOCKER_CACHE_TAGS", blocked + "\n" + stale)
    monkeypatch.setenv("CVR_DOCKER_UNREMOVABLE_IMAGE", blocked)
    count, err = await cache.reclaim(None, None)
    assert count == 1
    assert err is not None and blocked in str(err)


_EXEC_RECOVERY_FAKE = """\
workspace = os.environ.get("CVR_DOCKER_WORKSPACE", "")
marker = os.environ.get("CVR_DOCKER_MARKER", "")
if args and args[0] == "inspect":
    payload = {
        "mounts": [{"Destination": "/workspace", "Source": workspace}],
        "privileged": False,
    }
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.exit(0)
if args and args[0] == "exec":
    if "cd /workspace && pwd" in joined:
        sys.stdout.write("/workspace\\n")
        sys.exit(0)
    if not os.path.exists(marker):
        open(marker, "w", encoding="utf-8").close()
        sys.stdout.write(
            "OCI runtime exec failed: cwd is outside of container mount namespace\\n"
        )
        sys.exit(126)
    sys.stdout.write("recovered\\n")
    sys.exit(0)
sys.exit(0)
"""


async def test_docker_exec_recovers_from_unsafe_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = tmp_path / "failed-once"
    _install_fake(tmp_path, monkeypatch, workspace, _EXEC_RECOVERY_FAKE)
    monkeypatch.setenv("CVR_DOCKER_MARKER", str(marker))
    sandbox = sd.DockerSandbox(
        id="recover",
        name="box",
        workspace=str(workspace),
    )
    sandbox.started = True
    out, err = await sandbox.exec(
        None, CommandSpec(argv=["sh", "-c", "echo x"]), None
    )
    assert err is None and "recovered" in out
    assert sandbox.started is True


_MISSING_CONTAINER_FAKE = """\
sys.stdout.write("Error: No such container: box\\n")
sys.exit(1)
"""


async def test_docker_exec_invalidates_missing_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _install_fake(tmp_path, monkeypatch, workspace, _MISSING_CONTAINER_FAKE)
    sandbox = sd.DockerSandbox(
        name="box",
        workspace=str(workspace),
    )
    sandbox.started = True
    _out, err = await sandbox.exec(None, CommandSpec(argv=["true"]), None)
    assert err is not None
    assert sandbox.started is False


_STATEFUL_IDENTITY_FAKE = """\
state = os.environ.get("CVR_DOCKER_STATE", "")


def status():
    try:
        return pathlib.Path(state, "status").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def count(name):
    path = pathlib.Path(state, name)
    try:
        value = int(path.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        value = 0
    path.write_text(str(value + 1) + "\\n", encoding="utf-8")


def read_count(name):
    return pathlib.Path(state, name).read_text(encoding="utf-8").strip()


if joined == "inspect --format {{.State.Running}}|{{.Id}}|{{.State.StartedAt}} box":
    current = status()
    if current == "running":
        sys.stdout.write(
            "true|id-" + read_count("generation") + "|start-" + read_count("starts") + "\\n"
        )
        sys.exit(0)
    if current == "exited":
        sys.stdout.write(
            "false|id-" + read_count("generation") + "|start-" + read_count("starts") + "\\n"
        )
        sys.exit(0)
    sys.stderr.write("Error: No such object: box\\n")
    sys.exit(1)
if joined.startswith("inspect --type container --format ") and joined.endswith(" box"):
    if status() == "":
        sys.stderr.write("Error: No such container: box\\n")
        sys.exit(1)
    payload = {
        "mounts": [
            {
                "Destination": "/workspace",
                "Source": os.environ.get("CVR_DOCKER_WORKSPACE", ""),
            }
        ],
        "privileged": False,
    }
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.exit(0)
if joined == "start box":
    if status() == "":
        sys.exit(1)
    pathlib.Path(state, "status").write_text("running\\n", encoding="utf-8")
    count("starts")
    sys.exit(0)
if joined.startswith("create --name box "):
    pathlib.Path(state, "status").write_text("exited\\n", encoding="utf-8")
    count("generation")
    sys.exit(0)
if joined == "rm -f box":
    try:
        pathlib.Path(state, "status").unlink()
    except OSError:
        pass
    sys.exit(0)
if joined.startswith("exec box "):
    if status() != "running":
        sys.stderr.write(
            "Error response from daemon: container box is not running\\n"
        )
        sys.exit(1)
    if "cd /workspace && pwd" in joined:
        sys.stdout.write("/workspace\\n")
    sys.exit(0)
if joined.startswith("image inspect --format {{.Config.User}} "):
    sys.exit(0)
if joined.startswith("image inspect "):
    sys.exit(0)
sys.exit(0)
"""


async def test_sandbox_environment_identity_recovers_externally_stopped_or_removed_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    _install_fake(tmp_path, monkeypatch, workspace, _STATEFUL_IDENTITY_FAKE)
    monkeypatch.setenv("CVR_DOCKER_STATE", str(state))
    for name, value in {
        "status": "running",
        "generation": "1",
        "starts": "1",
    }.items():
        (state / name).write_text(value + "\n", encoding="utf-8")
    sandbox = sd.DockerSandbox(
        id="box",
        name="box",
        workspace=str(workspace),
        dockerfile=DockerfileDefinition(content="FROM alpine:3.20\n"),
    )
    sandbox.started = True
    identity = await wts.sandbox_environment_identity(None, sandbox)
    for external in ("stopped", "removed"):
        if external == "stopped":
            (state / "status").write_text("exited\n", encoding="utf-8")
        else:
            (state / "status").unlink()
        next_identity = await wts.sandbox_environment_identity(None, sandbox)
        assert next_identity != identity
        assert sandbox.started is True
        again = await wts.sandbox_environment_identity(None, sandbox)
        assert again == next_identity
        identity = next_identity
    generation = (state / "generation").read_text(encoding="utf-8").strip()
    assert generation == "2"
