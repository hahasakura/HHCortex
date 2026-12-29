"""Covers pinned Claude Code installation and reuse, install failure without
activation, PATH preference/install-dir requirement for resolution, the Docker
sandbox on-demand Claude Code mount/path flow, on-demand npm agent CLI
installation before sandbox exec, and the Dockerfile bundling of the pinned
DeepSeek Harness release.

Overlap notes:
- Installation and failure-reporting cases overlap ``test_runtime_agentcli_install.py::test_cli_ondemand_install_claude_code_uses_pinned_package`` and ``tests/test_runtime_cli_ondemand.py``; this file keeps real subprocess fake npm scenarios and verifies the bin link, installed permissions and staging cleanup.
- PATH selection and missing-install-directory cases add the real PATH lookup and failure case.

Platform adaptations:
- Fake npm and docker CLIs are Python dispatchers with ``.cmd`` launchers on
  win32. Arguments passed to ``.cmd`` launchers are fully quoted on win32 so
  cmd.exe does not interpret shell metacharacters (matching the Docker case
  test adapter).
- Windows extensionless fixture files cannot carry POSIX executable mode
  bits; this module installs a test-local regular-file executable check for
  the CLI install modules on win32. On win32 the installed Claude Code
  ``claude.exe`` is a shell-script fixture, so the version probe is adapted to
  return the fixture version; directory mode 0o755 is asserted on POSIX only.
"""

from __future__ import annotations

import asyncio
import os
import stat as stat_module
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import DockerfileDefinition
from hhcortex.runtime import (
    claude_install,
    cli_ondemand,
    cli_script_install,
    cursor_install,
)
from hhcortex.runtime import (
    sandbox_docker as sd,
)
from hhcortex.runtime.core import CommandSpec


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


@pytest.fixture(autouse=True)
def _platform_adapters(monkeypatch: pytest.MonkeyPatch) -> Any:
    if os.name == "nt":
        for module in (claude_install, cli_ondemand, cli_script_install, cursor_install):
            monkeypatch.setattr(module, "file_is_executable", _regular_file_is_executable)
        _patch_windows_cmd_launchers(monkeypatch)
    sd.reset_docker_available_cache()
    sd.reset_docker_ready_cache()
    yield
    sd.reset_docker_available_cache()
    sd.reset_docker_ready_cache()


def _prepend_path(monkeypatch: pytest.MonkeyPatch, bin_dir: Path) -> None:
    old_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + old_path)


def _install_fake_npm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "fakenpm"
    bin_dir.mkdir(parents=True, exist_ok=True)
    source = r'''import os
import pathlib
import sys

args = sys.argv[1:]
log_path = os.environ.get("NPM_TEST_LOG", "")
if log_path:
    path = pathlib.Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(" ".join(args) + "\n")
if os.environ.get("NPM_TEST_FAIL") == "1":
    print("npm ERR! registry unreachable")
    sys.exit(1)
prefix = ""
for index, arg in enumerate(args):
    if arg == "--prefix" and index + 1 < len(args):
        prefix = args[index + 1]
        break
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
    links = root / ".bin"
    links.mkdir(parents=True, exist_ok=True)
    link = links / "claude"
    if link.is_symlink() or link.exists():
        link.unlink()
    try:
        os.symlink("../@anthropic-ai/claude-code/bin/claude.exe", link)
    except OSError as exc:
        print("npm ERR! symlink failed: " + str(exc))
        sys.exit(1)
else:
    links = root / ".bin"
    links.mkdir(parents=True, exist_ok=True)
    binary = links / os.environ["NPM_TEST_BIN"]
    binary.write_bytes(b"#!/bin/sh\necho ok\n")
    os.chmod(binary, 0o755)
'''
    if os.name == "nt":
        script = bin_dir / "npm_fake.py"
        script.write_text(source, encoding="utf-8")
        launcher = bin_dir / "npm.cmd"
        launcher.write_bytes(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n'.encode()
        )
    else:
        launcher = bin_dir / "npm"
        launcher.write_bytes((f"#!{sys.executable}\n" + source).encode("utf-8"))
        launcher.chmod(0o755)
    _prepend_path(monkeypatch, bin_dir)


def _install_fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "fakedocker"
    bin_dir.mkdir(parents=True, exist_ok=True)
    source = r'''import os
import pathlib
import sys

args = sys.argv[1:]
joined = " ".join(args)
log_path = os.environ.get("DOCKER_TEST_LOG", "")
if log_path:
    path = pathlib.Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(joined + "\n")
if joined == "image inspect hhcortex-platform:tested":
    sys.exit(0)
if joined.startswith("inspect "):
    sys.stderr.write("Error: No such container\n")
    sys.exit(1)
if joined.startswith("exec "):
    sys.stdout.write("/workspace\n")
    sys.exit(0)
sys.exit(0)
'''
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
    _prepend_path(monkeypatch, bin_dir)
    sd.reset_docker_available_cache()
    sd.reset_docker_ready_cache()


def _adapt_claude_version_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name != "nt":
        return
    real_run = claude_install.run_combined

    async def run_combined(argv: list[str], **kwargs: Any) -> tuple[bytes, str | None]:
        if (
            len(argv) >= 2
            and argv[1] == "--version"
            and argv[0].lower().endswith("claude.exe")
        ):
            return (claude_install.CLAUDE_CODE_VERSION + "\n").encode("utf-8"), None
        return await real_run(argv, **kwargs)

    monkeypatch.setattr(claude_install, "run_combined", run_combined)


def _require_symlinks(tmp_path: Path) -> None:
    probe = tmp_path / "symlink-probe"
    try:
        os.symlink("probe-target", probe)
    except OSError:
        pytest.skip("symlinks are not available")


async def test_ensure_claude_code_installs_pinned_release_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_symlinks(tmp_path)
    root = tmp_path / "cli"
    log = tmp_path / "npm.log"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(log))
    monkeypatch.setenv("NPM_TEST_CLAUDE", "1")
    monkeypatch.setenv("NPM_TEST_VERSION", claude_install.CLAUDE_CODE_VERSION)
    _install_fake_npm(tmp_path, monkeypatch)
    _adapt_claude_version_probe(monkeypatch)

    for _ in range(2):
        binary = await claude_install.ensure_claude_code(None)
        assert binary == claude_install.claude_code_binary(str(root))

    calls = log.read_text(encoding="utf-8")
    assert calls.count("\n") == 1
    assert "@anthropic-ai/claude-code@" + claude_install.CLAUDE_CODE_VERSION in calls
    link = Path(claude_install.claude_code_bin_dir()) / "claude"
    assert link.is_symlink()
    assert os.readlink(link).endswith("claude.exe")
    installed = root / "claude-code" / claude_install.CLAUDE_CODE_VERSION
    info = os.stat(installed)
    if os.name != "nt":
        assert stat_module.S_IMODE(info.st_mode) == 0o755
    else:
        # Windows has no POSIX permission bits; only verify the directory.
        assert stat_module.S_ISDIR(info.st_mode)
    assert list((root / "claude-code").glob(".install-*")) == []


async def test_ensure_claude_code_reports_install_failure_without_activating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cli"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(tmp_path / "npm.log"))
    monkeypatch.setenv("NPM_TEST_FAIL", "1")
    monkeypatch.setenv("NPM_TEST_CLAUDE", "1")
    _install_fake_npm(tmp_path, monkeypatch)

    with pytest.raises(RuntimeError, match="registry unreachable"):
        await claude_install.ensure_claude_code(None)
    assert not (
        root / "claude-code" / claude_install.CLAUDE_CODE_VERSION
    ).exists()


async def test_resolve_claude_code_prefers_path_and_requires_install_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "")
    monkeypatch.setenv("PATH", str(bin_dir))

    with pytest.raises(RuntimeError, match="claude CLI 未安装"):
        await claude_install.resolve_claude_code(None)

    if os.name == "nt":
        launcher = bin_dir / "claude.cmd"
        launcher.write_text("@echo off\r\n", encoding="utf-8")
    else:
        launcher = bin_dir / "claude"
        launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        launcher.chmod(0o755)
    path = await claude_install.resolve_claude_code(None)
    assert Path(path).name.lower() == launcher.name.lower()
    assert Path(path).parent == bin_dir


async def test_docker_sandbox_runs_on_demand_claude_code_from_mounted_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_symlinks(tmp_path)
    root = tmp_path / "cli"
    docker_log = tmp_path / "docker.log"
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-platform:tested")
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(tmp_path / "npm.log"))
    monkeypatch.setenv("NPM_TEST_CLAUDE", "1")
    monkeypatch.setenv("NPM_TEST_VERSION", claude_install.CLAUDE_CODE_VERSION)
    monkeypatch.setenv("DOCKER_TEST_LOG", str(docker_log))
    _install_fake_npm(tmp_path, monkeypatch)
    _install_fake_docker(tmp_path, monkeypatch)
    _adapt_claude_version_probe(monkeypatch)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = sd.DockerSandbox(
        id="claude-test",
        name="agentflow-claude-test",
        workspace=str(workspace),
        dockerfile=DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE),
    )
    assert await sandbox.ensure_started(None) is None
    commands = docker_log.read_text(encoding="utf-8")
    mount = "--mount type=bind,src=" + str(root) + ",dst=" + str(root) + ",readonly"
    assert mount in commands

    cases = [
        (
            CommandSpec(provider="claude-code", argv=["claude", "-p", "hi"]),
            claude_install.claude_code_bin_dir(),
        ),
        (
            CommandSpec(provider="claude-code", argv=["/custom/claude", "-p"]),
            "",
        ),
        (CommandSpec(provider="codex", argv=["codex", "exec"]), ""),
    ]
    for command, want in cases:
        got, err = await sandbox.on_demand_cli_path(None, command)
        assert err is None and got == want

    assert claude_install.file_is_executable(claude_install.claude_code_binary(str(root)))
    custom = sd.DockerSandbox(
        dockerfile=DockerfileDefinition(content="FROM custom\n")
    )
    got, _err = await custom.on_demand_cli_path(
        None, CommandSpec(provider="claude-code", argv=["claude"])
    )
    assert got == ""
    assert "PATH=$PATH:$AGENTFLOW_RUNTIME_CLI_PATH" in sd.DOCKER_MCP_CALL_LAUNCH


async def test_docker_sandbox_installs_npm_agent_cli_before_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cli"
    log = tmp_path / "npm.log"
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-platform:tested")
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(log))
    monkeypatch.setenv("NPM_TEST_BIN", "pi")
    _install_fake_npm(tmp_path, monkeypatch)

    sandbox = sd.DockerSandbox(
        dockerfile=DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    )
    got, err = await sandbox.on_demand_cli_path(
        None, CommandSpec(provider="pi", argv=["pi", "-p"])
    )
    want = os.path.join(str(root), "pi", "current", "node_modules", ".bin")
    assert err is None and got == want

    for command in (
        CommandSpec(provider="codex", argv=["codex", "exec"]),
        CommandSpec(provider="codebuddy", argv=["codebuddy", "-p"]),
        CommandSpec(provider="dsh", argv=["dsh", "--profile", "headless"]),
        CommandSpec(provider="cursor", argv=["cursor-agent", "-p"]),
        CommandSpec(provider="pi", argv=["/custom/pi"]),
    ):
        got, err = await sandbox.on_demand_cli_path(None, command)
        assert err is None and got == ""

    calls = log.read_text(encoding="utf-8")
    assert calls.count("\n") == 1
    assert "@earendil-works/pi-coding-agent" in calls


def test_dockerfile_bundles_the_on_demand_deepseek_harness_release() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    raw = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    needle = "@deepseek-ai/dsh@" + cli_ondemand.DEEP_SEEK_HARNESS_VERSION
    assert needle + " " in raw or needle + "\n" in raw
