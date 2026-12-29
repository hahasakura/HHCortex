"""Covers npm install argument construction and stage activation, Docker sandbox
SOP exec installing a missing CLI exactly once, Cursor container fallback when
the shared package cannot be prepared, failed on-demand installs surfacing as
errors, skipping npm for commands that never need on-demand installation,
the bundled-CLI catalog flags and DeepSeek pin, and sensitive process
environment key matching.

Overlap notes:
- NPM install argument and activation cases overlap ``test_runtime_agentcli_install.py`` catalog/stage checks; this file keeps the extra scenarios alongside them.
- Docker sandbox on-demand path error/skip cases overlap the success/custom-image scenarios in ``test_runtime_cli_ondemand.py`` and ``test_runtime_claude_install.py``; this file keeps the failure-return and skip-without-npm branches.
- On-demand catalog checks extend catalog coverage with bundled flags for every engine.
- Docker SOP tests cover ``prepare_sop_cli``/``ensure_docker_cli`` behavior.

Platform adaptations:
- Fake docker/npm CLIs are Python dispatchers. On Windows they are ``.cmd`` launchers and a test-local adapter passes the full argv through a temporary JSON file, because cmd.exe truncates arguments at newlines and interprets shell metacharacters in multi-line scripts and snippets.
- Windows extensionless fixture files cannot carry POSIX executable mode bits; the CLI install modules get a test-local regular-file executable check, and a Python copy fallback is installed when ``cp`` is unavailable.
- The Docker Cursor shared-package fallback test skips outside Linux; the real-Docker task-user test skips unless ``AGENTFLOW_TEST_DOCKER=1``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat as stat_module
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import DockerfileDefinition
from hhcortex.runtime import (
    claude_install,
    cli_ondemand,
    cli_version,
    conversation_sandbox,
    cursor_install,
    process,
    toolchain,
)
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime.core import CommandSpec

_FAKE_ARGS_ENV = "HHCORTEX_TEST_ARGS_FILE"

_ENV_KEYS = (
    "AGENTFLOW_ISOLATED_IMAGE",
    "AGENTFLOW_MANAGED_CLI_ROOT",
    "AGENTFLOW_RUNTIME_CLI_DIR",
    "HHCORTEX_TEST_CLI_PROBES",
    "HHCORTEX_TEST_CLI_SETUP",
    "HHCORTEX_TEST_CURSOR_INSTALL",
    "NPM_TEST_BIN",
    "NPM_TEST_CLAUDE",
    "NPM_TEST_FAIL",
    "NPM_TEST_LOG",
    "NPM_TEST_VERSION",
)


def _regular_file_is_executable(path: str) -> bool:
    if path == "":
        return False
    try:
        info = os.stat(path)
    except OSError:
        if not os.path.islink(path):
            return False
        target = os.readlink(path)
        if not os.path.isabs(target):
            target = os.path.join(os.path.dirname(path), target)
        try:
            info = os.stat(target)
        except OSError:
            return False
    return stat_module.S_ISREG(info.st_mode)


async def _python_copy_preserving(dst: str, *sources: str) -> None:
    dest_dir = Path(dst)
    dest_dir.mkdir(parents=True, exist_ok=True)
    for source in sources:
        src = Path(source)
        target = dest_dir / src.name
        if os.path.lexists(target):
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
        if src.is_symlink():
            os.symlink(os.readlink(src), target)
        elif src.is_dir():
            shutil.copytree(src, target, symlinks=True)
        else:
            shutil.copy2(src, target)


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


def _patch_windows_cmd_launchers(
    monkeypatch: pytest.MonkeyPatch, args_dir: Path
) -> None:
    def write_args_file(args: tuple[Any, ...]) -> str:
        fd, path = tempfile.mkstemp(prefix="args-", suffix=".json", dir=str(args_dir))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump([str(arg) for arg in args], handle)
        return path

    def with_args_env(kwargs: dict[str, Any], path: str) -> dict[str, Any]:
        env = kwargs.get("env")
        if env is None:
            env = dict(os.environ)
        else:
            env = dict(env)
        env[_FAKE_ARGS_ENV] = path
        kwargs["env"] = env
        return kwargs

    real_run = subprocess.run

    def run_wrapper(args: Any, *pargs: Any, **kwargs: Any) -> Any:
        if isinstance(args, (list, tuple)):
            cmdline = _windows_cmd_line(tuple(args))
            if cmdline is not None:
                path = write_args_file(tuple(args))
                with_args_env(kwargs, path)
                args = cmdline
        return real_run(args, *pargs, **kwargs)

    real_exec = asyncio.create_subprocess_exec
    real_shell = asyncio.create_subprocess_shell

    async def exec_wrapper(*args: Any, **kwargs: Any) -> Any:
        cmdline = _windows_cmd_line(args)
        if cmdline is not None:
            path = write_args_file(args)
            with_args_env(kwargs, path)
            return await real_shell(cmdline, **kwargs)
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_wrapper)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_wrapper)


@pytest.fixture(autouse=True)
def _platform_adapters(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Any:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    if os.name == "nt":
        for module in (claude_install, cli_ondemand, cursor_install, toolchain):
            monkeypatch.setattr(module, "file_is_executable", _regular_file_is_executable)
        _patch_windows_cmd_launchers(
            monkeypatch, tmp_path_factory.mktemp("fake-args")
        )
    if shutil.which("cp") is None:
        monkeypatch.setattr(toolchain, "copy_preserving", _python_copy_preserving)
    yield


def _fake_source(body: str) -> str:
    return (
        "import json\n"
        "import os\n"
        "import pathlib\n"
        "import sys\n"
        "\n"
        "args_path = os.environ.get('" + _FAKE_ARGS_ENV + "', '')\n"
        "if args_path:\n"
        "    try:\n"
        "        with open(args_path, encoding='utf-8') as handle:\n"
        "            args = json.load(handle)\n"
        "    finally:\n"
        "        try:\n"
        "            os.unlink(args_path)\n"
        "        except OSError:\n"
        "            pass\n"
        "else:\n"
        "    args = sys.argv[1:]\n"
        "joined = ' '.join(args)\n"
        + textwrap.dedent(body)
    )


def _install_fake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    body: str,
    subdir: str | None = None,
) -> Path:
    bin_dir = tmp_path / (subdir or f"fake-{name}")
    bin_dir.mkdir(parents=True, exist_ok=True)
    source = _fake_source(body)
    if os.name == "nt":
        script = bin_dir / f"{name}_fake.py"
        script.write_text(source, encoding="utf-8")
        launcher = bin_dir / f"{name}.cmd"
        launcher.write_bytes(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n'.encode()
        )
    else:
        launcher = bin_dir / name
        launcher.write_bytes((f"#!{sys.executable}\n" + source).encode("utf-8"))
        launcher.chmod(0o755)
    old_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + old_path)
    return launcher


def _generic_fake_npm_body() -> str:
    return r'''
log_path = pathlib.Path(os.environ["NPM_TEST_LOG"])
log_path.parent.mkdir(parents=True, exist_ok=True)
with log_path.open("a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\n")
if os.environ.get("NPM_TEST_FAIL") == "1":
    print("npm ERR! registry unreachable")
    sys.exit(1)
prefix = ""
prev = ""
for arg in args:
    if prev == "--prefix":
        prefix = arg
    prev = arg
if not prefix:
    print("npm ERR! missing prefix")
    sys.exit(1)
root = pathlib.Path(prefix) / "node_modules"
if os.environ.get("NPM_TEST_CLAUDE") == "1":
    package = root / "@anthropic-ai" / "claude-code" / "bin"
    package.mkdir(parents=True, exist_ok=True)
    binary = package / "claude.exe"
    version = os.environ.get("NPM_TEST_VERSION", "")
    binary.write_bytes(("#!/bin/sh\necho " + version + "\n").encode("utf-8"))
    os.chmod(binary, 0o755)
    bin_dir = root / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / "claude"
    if link.is_symlink() or link.exists():
        link.unlink()
    target = "../@anthropic-ai/claude-code/bin/claude.exe"
    try:
        os.symlink(target, link)
    except OSError:
        pass
else:
    bin_dir = root / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    binary = bin_dir / os.environ["NPM_TEST_BIN"]
    binary.write_bytes(b"#!/bin/sh\necho ok\n")
    os.chmod(binary, 0o755)
'''


def _sop_fake_docker_body() -> str:
    return r'''
setup_path = pathlib.Path(os.environ["HHCORTEX_TEST_CLI_SETUP"])
probes_path = pathlib.Path(os.environ["HHCORTEX_TEST_CLI_PROBES"])

def is_setup() -> bool:
    return setup_path.exists() and setup_path.stat().st_size > 0

if "hhcortex-cli-probe" in joined:
    with probes_path.open("ab") as handle:
        handle.write(b"probe\n")
    sys.exit(0 if is_setup() else 127)
if "id -u; id -g" in joined:
    sys.stdout.write("1000\n1000\n")
    sys.exit(0)
if "hhcortex-cli-available" in joined:
    sys.exit(0 if is_setup() else 127)
if "hhcortex-cli-setup" in joined:
    mode = args[-1] if args else ""
    if mode != "install":
        sys.exit(1)
    with setup_path.open("ab") as handle:
        handle.write(b"install\n")
    sys.exit(0)
if "hhcortex-cli-verify" in joined:
    sys.stdout.write("/opt/hhcortex/conversation-cli/.local/bin/agy\n")
    sys.exit(0)
last = args[-1] if args else ""
sys.stdout.write(last + "\n")
sys.exit(0)
'''


def _cursor_fake_docker_body() -> str:
    return r'''
marker_path = pathlib.Path(os.environ["HHCORTEX_TEST_CURSOR_INSTALL"])
if "id -u; id -g" in joined:
    sys.stdout.write("1000\n1000\n")
    sys.exit(0)
if "hhcortex-cli-available" in joined:
    sys.exit(127)
if "hhcortex-cli-setup" in joined:
    mode = args[-1] if args else ""
    if mode != "install":
        sys.exit(1)
    marker_path.write_bytes(b"")
    sys.exit(0)
if "hhcortex-cli-verify" in joined:
    if not marker_path.exists():
        sys.exit(1)
    sys.stdout.write("/opt/hhcortex/conversation-cli/.local/bin/cursor-agent\n")
    sys.exit(0)
sys.exit(1)
'''


def test_npm_cli_install_args() -> None:
    base = [
        "install",
        "--prefix",
        "/stage",
        "--no-audit",
        "--no-fund",
        "--omit=dev",
        "--save-exact",
    ]
    strict = cli_ondemand.npm_cli_install_args(
        "/stage", cli_ondemand.OnDemandCLI(package="opencode-ai@1.0.0")
    )
    assert strict == [*base, "--engine-strict", "opencode-ai@1.0.0"]
    relaxed = cli_ondemand.npm_cli_install_args(
        "/stage", cli_ondemand.OnDemandCLI(package="dsh@2", relax_engines=True)
    )
    assert relaxed == [*base, "--engine-strict=false", "dsh@2"]


def test_activate_npm_stage_replaces_current(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    old = parent / "current" / "stale.txt"
    old.parent.mkdir(parents=True)
    old.write_text("old", encoding="utf-8")
    stage = parent / ".install-x"
    binary = "tool.exe" if os.name == "nt" else "tool"
    bin_dir = stage / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    tool = bin_dir / binary
    tool.write_bytes(b"#!/bin/sh\n")
    if os.name != "nt":
        os.chmod(tool, 0o755)
    path = cli_ondemand.activate_npm_stage(str(parent), str(stage), binary)
    want = parent / "current" / "node_modules" / ".bin" / binary
    assert path == str(want)
    assert cli_ondemand.file_is_executable(path)
    assert not old.exists()
    assert not stage.exists()


def test_activate_npm_stage_missing_binary(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    stage = parent / ".install-y"
    stage.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="安装后没有找到可执行文件 tool"):
        cli_ondemand.activate_npm_stage(str(parent), str(stage), "tool")
    assert not (parent / "current").exists()


async def test_docker_sop_exec_installs_missing_cli_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "")
    setup_marker = tmp_path / "installed"
    monkeypatch.setenv("HHCORTEX_TEST_CLI_SETUP", str(setup_marker))
    probes = tmp_path / "probes"
    monkeypatch.setenv("HHCORTEX_TEST_CLI_PROBES", str(probes))
    _install_fake(
        tmp_path, monkeypatch, "docker", _sop_fake_docker_body(), subdir="fakedocker"
    )
    sandbox = sd.DockerSandbox(name="workspace")
    sandbox.started = True
    commands = [
        CommandSpec(provider="agy", argv=["agy", "first"]),
        CommandSpec(provider="agy", argv=["agy", "second"]),
        CommandSpec(provider="agy", argv=["/custom/agy", "explicit"]),
        CommandSpec(provider="script", argv=["sh", "-c", "script"]),
    ]
    for command in commands:
        want = command.argv[-1]
        out, err = await sandbox.exec(None, command)
        assert err is None and out.strip() == want, command.argv
    assert setup_marker.read_bytes() == b"install\n"
    assert probes.read_bytes() == b"probe\nprobe\n"


def _require_symlinks(tmp_path: Path) -> None:
    probe = tmp_path / "symlink-probe"
    try:
        os.symlink("probe-target", probe)
    except OSError:
        pytest.skip("symlinks are not available")


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="sharing a host Cursor package only applies on Linux",
)
async def test_docker_cursor_installs_when_shared_package_cannot_be_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_symlinks(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    launcher = home / ".local" / "bin" / cursor_install.CURSOR_CLI_BINARY
    package_dir = (
        home
        / ".local"
        / "share"
        / cursor_install.CURSOR_CLI_BINARY
        / "versions"
        / "fixture"
    )
    launcher.parent.mkdir(parents=True)
    package_dir.mkdir(parents=True)
    binary = package_dir / cursor_install.CURSOR_CLI_BINARY
    binary.write_bytes(b"#!/bin/sh\n")
    os.chmod(binary, 0o755)
    os.symlink(str(binary), launcher)

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(shared_dir))
    (shared_dir / "cursor").write_bytes(b"")

    install_marker = tmp_path / "installed"
    monkeypatch.setenv("HHCORTEX_TEST_CURSOR_INSTALL", str(install_marker))
    _install_fake(
        tmp_path,
        monkeypatch,
        "docker",
        _cursor_fake_docker_body(),
        subdir="fakedocker-cursor",
    )
    sandbox = sd.DockerSandbox(name="workspace")
    sandbox.started = True
    path = await conversation_sandbox.ensure_conversation_cli(
        None, sandbox, "cursor", "/workspace/home"
    )
    assert path == "/opt/hhcortex/conversation-cli/.local/bin/cursor-agent"
    assert install_marker.exists()


async def test_docker_sop_uses_cli_executable_by_task_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.environ.get("AGENTFLOW_TEST_DOCKER") != "1":
        pytest.skip("set AGENTFLOW_TEST_DOCKER=1 with the python:3.13-alpine image")
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "")

    def docker(input_text: str, *args: str) -> str:
        completed = subprocess.run(
            ["docker", *args],
            input=input_text.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=120,
        )
        if completed.returncode != 0:
            pytest.fail(
                f"docker {args[0] if args else ''}: {completed.stdout.decode('utf-8', errors='replace')}"
            )
        return completed.stdout.decode("utf-8", errors="replace").strip()

    container = docker(
        "",
        "run",
        "--pull=never",
        "-d",
        "--network",
        "none",
        "--user",
        "1000:1000",
        "--workdir",
        "/",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "python:3.13-alpine",
        "sleep",
        "120",
    )
    try:
        docker(
            """set -eu
mkdir -p /workspace /root/private/bin /opt/probe-interpreter
chmod 700 /root
printf '#!/bin/sh\\necho root-only\\n' > /root/private/bin/agy
printf '[ "$(id -u)" != 0 ] || export PATH=/root/private/bin:$PATH\\n' > /etc/profile.d/root-cli.sh
printf '#!/bin/sh\\nexec /bin/sh "$@"\\n' > /opt/probe-interpreter/probe-interpreter
cat > /etc/profile.d/probe-path.sh <<'PROFILE'
export PATH=/opt/probe-interpreter:$PATH
case "$PWD" in /tmp/hhcortex-cli-version.*) echo 9.9.9 ;; esac
PROFILE
cat > /usr/local/bin/curl <<'CURL'
#!/bin/sh
set -eu
while [ "$1" != -o ]; do shift; done
cat > "$2" <<'INSTALL'
#!/bin/sh
set -eu
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/agy" <<'AGY'
#!/usr/bin/env probe-interpreter
set -eu
if [ "$1" = "--version" ]; then
  test "$HOME" = "$TMPDIR" && test "$HOME" = "$PWD"
  test -z "${PROBE_FIXTURE_SECRET:-}"
  echo 1.5.13
else
  id -u
fi
AGY
chmod 755 "$HOME/.local/bin/agy"
echo install >> /opt/hhcortex/conversation-cli/installs
INSTALL
CURL
printf '#!/bin/sh\\nexec /bin/sh "$@"\\n' > /usr/local/bin/bash
cat > /usr/local/bin/slow-version-fixture <<'SLOW'
#!/bin/sh
touch "$HOME/scratch" /tmp/version-probe-started
exec sleep 30
SLOW
chmod 755 /root/private/bin/agy /usr/local/bin/curl /usr/local/bin/bash /usr/local/bin/slow-version-fixture /opt/probe-interpreter/probe-interpreter
""",
            "exec",
            "-i",
            "--user",
            "0:0",
            container,
            "sh",
            "-s",
        )
        assert (
            docker(
                "",
                "exec",
                "--user",
                "0:0",
                container,
                "sh",
                "-lc",
                "command -v agy",
            )
            == "/root/private/bin/agy"
        )
        sandbox = sd.DockerSandbox(name=container)
        sandbox.started = True
        for _ in range(2):
            out, err = await sandbox.exec(
                None,
                CommandSpec(provider="agy", argv=["agy", "--identify-fixture"]),
            )
            assert err is None and out.strip() == "1000"
        path = await conversation_sandbox.ensure_conversation_cli(
            None, sandbox, "agy", "/workspace/home"
        )
        assert path == "/opt/hhcortex/conversation-cli/.local/bin/agy"
        assert (
            docker(
                "",
                "exec",
                container,
                "cat",
                "/opt/hhcortex/conversation-cli/installs",
            )
            == "install"
        )
        sandbox.profile.environment = {
            "PROBE_FIXTURE_SECRET": "workspace-value"
        }
        version = await cli_version.probe_docker_cli_version(
            None, sandbox, "agy", path
        )
        assert version == "1.5.13"

        probe_ctx = asyncio.Event()
        task = asyncio.create_task(
            cli_version.probe_docker_cli_version(
                probe_ctx,
                sandbox,
                "agy",
                "/usr/local/bin/slow-version-fixture",
            )
        )
        await asyncio.to_thread(
            docker,
            "",
            "exec",
            container,
            "sh",
            "-c",
            """
		for i in $(seq 1 50); do
			[ ! -f /tmp/version-probe-started ] || exit 0
			sleep 0.1
		done
		exit 1""",
        )
        probe_ctx.set()
        version = await asyncio.wait_for(task, timeout=2.0)
        assert version == ""
        await asyncio.to_thread(
            docker,
            "",
            "exec",
            container,
            "sh",
            "-c",
            """
		for i in $(seq 1 80); do
			set -- /tmp/hhcortex-cli-version.*
			[ -e "$1" ] || exit 0
			sleep 0.1
		done
		exit 1""",
        )
    finally:
        await asyncio.to_thread(
            subprocess.run,
            ["docker", "rm", "-f", container],
            capture_output=True,
            check=False,
            timeout=60,
        )


async def test_docker_sandbox_on_demand_cli_path_returns_install_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-platform:tested")
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(tmp_path / "npm.log"))
    monkeypatch.setenv("NPM_TEST_BIN", "kimi")
    monkeypatch.setenv("NPM_TEST_FAIL", "1")
    sandbox = sd.DockerSandbox(
        dockerfile=DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    )
    _install_fake(
        tmp_path, monkeypatch, "npm", _generic_fake_npm_body(), subdir="fakenpm-1"
    )
    got, err = await sandbox.on_demand_cli_path(
        None, CommandSpec(provider="kimi", argv=["kimi"])
    )
    assert err is not None and got == ""

    monkeypatch.setenv("NPM_TEST_CLAUDE", "1")
    monkeypatch.setenv("NPM_TEST_VERSION", claude_install.CLAUDE_CODE_VERSION)
    _install_fake(
        tmp_path, monkeypatch, "npm", _generic_fake_npm_body(), subdir="fakenpm-2"
    )
    got, err = await sandbox.on_demand_cli_path(
        None, CommandSpec(provider="claude-code", argv=["claude", "-p"])
    )
    assert err is not None and got == ""


async def test_docker_sandbox_on_demand_cli_path_skips_without_installing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "npm.log"
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-platform:tested")
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(log))
    monkeypatch.setenv("NPM_TEST_BIN", "opencode")
    _install_fake(
        tmp_path, monkeypatch, "npm", _generic_fake_npm_body(), subdir="fakenpm-skip"
    )
    sandbox = sd.DockerSandbox(
        dockerfile=DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    )
    commands = [
        CommandSpec(provider="opencode"),
        CommandSpec(provider="opencode", argv=[]),
        CommandSpec(provider="unknown-engine", argv=["unknown-engine"]),
        CommandSpec(provider="", argv=["opencode"]),
        CommandSpec(provider="agy", argv=["agy"]),
        CommandSpec(provider="opencode", argv=["kimi"]),
    ]
    for command in commands:
        got, err = await sandbox.on_demand_cli_path(None, command)
        assert err is None and got == "", (command.provider, command.argv)

    custom = sd.DockerSandbox(
        dockerfile=DockerfileDefinition(content="FROM custom\n")
    )
    got, err = await custom.on_demand_cli_path(
        None, CommandSpec(provider="opencode", argv=["opencode"])
    )
    assert err is None and got == ""
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "")
    got, err = await sandbox.on_demand_cli_path(
        None, CommandSpec(provider="opencode", argv=["opencode"])
    )
    assert err is None and got == ""
    assert not log.exists() or log.read_bytes() == b""


def test_on_demand_cli_catalog_marks_bundled_clis() -> None:
    catalog = cli_ondemand.on_demand_cli_catalog()
    expected = {
        "codex": True,
        "codebuddy": True,
        "dsh": True,
        "claude-code": False,
        "opencode": False,
        "cursor": False,
        "agy": False,
        "kimi": False,
        "pi": False,
    }
    for engine, want in expected.items():
        assert catalog[engine].bundled == want, engine
    assert (
        catalog["dsh"].package
        == "@deepseek-ai/dsh@" + cli_ondemand.DEEP_SEEK_HARNESS_VERSION
    )
    assert catalog["dsh"].relax_engines


def test_sensitive_process_environment_key_matches_credential_suffixes() -> None:
    for key in (
        "CODEBUDDY_API_KEY",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "AGENTFLOW_GIT_TOKEN",
        "GIT_CONFIG_KEY_0",
        "DEEPSEEK_API_KEY",
        "CURSOR_AUTH_TOKEN",
        "WEBHOOK_SECRET",
        "DB_PASSWORD",
        "deepseek_api_key",
        "Db_Password",
        "git_config_key_1",
    ):
        assert process.sensitive_process_environment_key(key), key
    for key in (
        "",
        "PATH",
        "HOME",
        "DSH_HOME",
        "API_KEY_FILE",
        "MAX_TOKENS",
        "TOKEN",
        "SECRET",
        "GIT_CONFIG_VALUE_0",
        "GIT_CONFIG_COUNT",
        "NODE_OPTIONS",
    ):
        assert not process.sensitive_process_environment_key(key), key
