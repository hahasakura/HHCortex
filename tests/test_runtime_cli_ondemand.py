"""Covers install error excerpt formatting, on-demand npm package installation and
reuse, DeepSeek engine fallback, npm failure without activation, Cursor's
official installer and package sharing, unknown engine/empty CLI directory
rejection, and pinned Claude Code installation.

Overlap notes:
- Install-error, npm-package installation, unknown-engine and Claude pinned-release cases overlap ``test_runtime_agentcli_install.py`` helper checks and mocked installation tests; this file keeps real subprocess fake CLI scenarios where possible.
- Cursor shared-package detection adds the staging/copy activation flow.

Platform adaptations:
- Fake npm CLIs are Python dispatchers with an ``npm.cmd`` launcher on Windows.
- Windows extensionless fixture scripts cannot carry POSIX executable mode bits; this module installs a test-local regular-file executable check for the CLI install modules on Windows. Without ``cp`` the toolchain copy helper is replaced with a Python copy fallback for the test run.
- On hosts without bash, a test-local Python ``bash`` fake performs the fixture installer effects while still checking downloaded installer content and exercising the real HTTP transport, staging, verification and activation flow. On Windows the ``claude.exe`` version probe cannot execute a shell-script fixture, so the test replaces that probe's result for the run.
"""

from __future__ import annotations

import os
import shutil
import stat as stat_module
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from hhcortex.runtime import (
    claude_install,
    cli_ondemand,
    cli_script_install,
    cursor_install,
    toolchain,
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


@pytest.fixture(autouse=True)
def _platform_adapters(monkeypatch: pytest.MonkeyPatch) -> Any:
    if os.name == "nt":
        for module in (claude_install, cli_ondemand, cli_script_install, cursor_install):
            monkeypatch.setattr(module, "file_is_executable", _regular_file_is_executable)
    if shutil.which("cp") is None:
        monkeypatch.setattr(toolchain, "copy_preserving", _python_copy_preserving)
    yield


def _set_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


def _use_fake_npm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "fakenpm"
    bin_dir.mkdir(parents=True, exist_ok=True)
    source = r'''import os
import pathlib
import sys

args = sys.argv[1:]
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
    target = os.path.join("..", "@anthropic-ai", "claude-code", "bin", "claude.exe")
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
    old_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + old_path)


def _install_fake_bash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installer: str
) -> None:
    bin_dir = tmp_path / "fakebash"
    bin_dir.mkdir(parents=True, exist_ok=True)
    source = r'''import os
import pathlib
import sys

args = sys.argv[1:]
if len(args) < 3:
    print("fake bash: missing installer script", file=sys.stderr)
    sys.exit(2)
script_path = pathlib.Path(args[-1])
expected = os.environ.get("CURSOR_INSTALLER_SCRIPT", "")
if expected and script_path.read_text(encoding="utf-8") != expected:
    print("fake bash: installer script content mismatch", file=sys.stderr)
    sys.exit(3)
home = pathlib.Path(os.environ["HOME"])
package = (
    home
    / ".local"
    / "share"
    / "cursor-agent"
    / "versions"
    / "2026.11.22-e9042b2"
)
package.mkdir(parents=True, exist_ok=True)
bin_dir = home / ".local" / "bin"
bin_dir.mkdir(parents=True, exist_ok=True)
binary = package / "cursor-agent"
binary.write_bytes(b"#!/bin/sh\necho cursor\n")
os.chmod(binary, 0o755)
(package / "index.js").write_bytes(b"runtime\n")
legacy = bin_dir / "cursor-agent"
if legacy.is_symlink() or legacy.exists():
    legacy.unlink()
os.symlink(str(binary), legacy)
'''
    if os.name == "nt":
        script = bin_dir / "bash_fake.py"
        script.write_text(source, encoding="utf-8")
        launcher = bin_dir / "bash.cmd"
        launcher.write_bytes(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n'.encode()
        )
    else:
        launcher = bin_dir / "bash"
        launcher.write_bytes((f"#!{sys.executable}\n" + source).encode("utf-8"))
        launcher.chmod(0o755)
    old_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + old_path)
    monkeypatch.setenv("CURSOR_INSTALLER_SCRIPT", installer)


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


def test_install_command_error_keeps_final_cause() -> None:
    cause = "下载失败：连接已关闭"
    output = "### 19.6%\r" * 90 + cause
    got = cli_ondemand.install_command_error(
        None, RuntimeError("exit status 1"), output.encode("utf-8")
    )
    assert len(got) == cli_ondemand.INSTALL_ERROR_LIMIT
    assert got.endswith(cause)


def test_install_command_error_shows_npm_cause_not_just_log_path() -> None:
    output = (
        "npm error code ECONNREFUSED\n"
        "npm error syscall connect\n"
        "npm error FetchError: request to http://127.0.0.1:18691/@openai%2fcodex "
        "failed, reason: connect ECONNREFUSED 127.0.0.1:18691\n"
        "npm error\n"
        "npm error For a full report see:\n"
        "npm error /root/.npm/_logs/2026-12-01T19_22_05_971Z-debug-0.log\n"
        "npm notice If you need help configuring a proxy, see: 'npm help config'\n"
        "npm error A complete log of this run can be found in: "
        "/root/.npm/_logs/2026-12-01T19_22_05_971Z-debug-0.log\n"
    )
    got = cli_ondemand.install_command_error(
        None, RuntimeError("exit status 1"), output.encode("utf-8")
    )
    assert len(got) == cli_ondemand.INSTALL_ERROR_LIMIT
    assert "npm error code ECONNREFUSED" in got
    assert "reason: connect ECONNREFUSED" in got


async def test_install_on_demand_cli_installs_npm_package_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cli"
    log = tmp_path / "npm.log"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(log))
    monkeypatch.setenv("NPM_TEST_BIN", "opencode")
    _use_fake_npm(tmp_path, monkeypatch)

    first = await cli_ondemand.install_on_demand_cli(None, "opencode")
    want = root / "opencode" / "current" / "node_modules" / ".bin" / "opencode"
    assert first == str(want)
    got, ok = cli_ondemand.on_demand_cli_path("opencode")
    assert ok and got == str(want)
    second = await cli_ondemand.install_on_demand_cli(None, "opencode")
    assert second == str(want)
    calls = log.read_text(encoding="utf-8")
    assert calls.count("\n") == 1
    assert "opencode-ai" in calls
    assert "--engine-strict" in calls
    assert "--engine-strict=false" not in calls
    assert list((root / "opencode").glob(".install-*")) == []


async def test_install_on_demand_cli_keeps_deepseek_engine_relaxation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cli"
    log = tmp_path / "npm.log"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(log))
    monkeypatch.setenv("NPM_TEST_BIN", "dsh")
    _use_fake_npm(tmp_path, monkeypatch)
    await cli_ondemand.install_on_demand_cli(None, "dsh")
    calls = log.read_text(encoding="utf-8")
    assert "@deepseek-ai/dsh@" + cli_ondemand.DEEP_SEEK_HARNESS_VERSION in calls
    assert "--engine-strict=false" in calls


async def test_install_on_demand_cli_reports_npm_failure_without_activating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cli"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(tmp_path / "npm.log"))
    monkeypatch.setenv("NPM_TEST_FAIL", "1")
    monkeypatch.setenv("NPM_TEST_BIN", "kimi")
    _use_fake_npm(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="registry unreachable"):
        await cli_ondemand.install_on_demand_cli(None, "kimi")
    assert not (root / "kimi" / "current").exists()


async def test_install_on_demand_cli_installs_cursor_with_official_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _set_home(monkeypatch, home)
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(tmp_path / "cli"))
    installer = (
        "set -eu\n"
        'package="$HOME/.local/share/cursor-agent/versions/2026.11.22-e9042b2"\n'
        'mkdir -p "$package"\n'
        'mkdir -p "$HOME/.local/bin"\n'
        "printf '#!/bin/sh\\necho cursor\\n' > \"$package/cursor-agent\"\n"
        'chmod 755 "$package/cursor-agent"\n'
        "printf 'runtime\\n' > \"$package/index.js\"\n"
        'ln -s "$package/cursor-agent" "$HOME/.local/bin/cursor-agent"\n'
    )
    calls: list[str] = []

    class _AsyncBytes(httpx.AsyncByteStream):
        def __init__(self, body: bytes) -> None:
            self.body = body

        async def __aiter__(self) -> Any:
            yield self.body

        async def aclose(self) -> None:
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        body = installer.encode("utf-8")
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(body))},
            stream=_AsyncBytes(body),
        )

    monkeypatch.setattr(
        cli_script_install, "cli_installer_transport", httpx.MockTransport(handler)
    )
    if shutil.which("bash") is None:
        _install_fake_bash(tmp_path, monkeypatch, installer)

    path = await cli_ondemand.install_on_demand_cli(None, "cursor")
    assert path == cursor_install.shared_cursor_cli_path()
    assert cursor_install.file_is_executable(path)
    index = Path(path).parent / "index.js"
    assert index.read_bytes() == b"runtime\n"
    await cli_ondemand.install_on_demand_cli(None, "cursor")
    assert calls == ["https://cursor.com/install"]


async def test_cursor_shares_only_the_existing_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _set_home(monkeypatch, home)
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(tmp_path / "cli"))
    legacy = home / ".local" / "bin" / cursor_install.CURSOR_CLI_BINARY
    legacy.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "script"
    outside.write_bytes(b"#!/bin/sh\n")
    if os.name != "nt":
        os.chmod(outside, 0o755)
    try:
        os.symlink(str(outside), legacy)
    except OSError:
        pytest.skip("symlinks are not available")
    assert await cursor_install.prepare_shared_cursor_cli(None, False, None) == ""
    legacy.unlink()
    package_dir = (
        home
        / ".local"
        / "share"
        / cursor_install.CURSOR_CLI_BINARY
        / "versions"
        / "2026.11.22-e9042b2"
    )
    package_dir.mkdir(parents=True, exist_ok=True)
    official = package_dir / cursor_install.CURSOR_CLI_BINARY
    official.write_bytes(b"#!/bin/sh\n")
    if os.name != "nt":
        os.chmod(official, 0o755)
    try:
        os.symlink(str(official), legacy)
    except OSError:
        pytest.skip("symlinks are not available")
    path = await cursor_install.prepare_shared_cursor_cli(None, False, None)
    assert path == cursor_install.shared_cursor_cli_path()
    assert cursor_install.file_is_executable(path)
    assert cursor_install.file_is_executable(str(legacy))


async def test_install_on_demand_cli_rejects_unknown_engine_and_empty_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not cli_ondemand.on_demand_installable("not-a-cli")
    with pytest.raises(RuntimeError, match="不能从对话安装"):
        await cli_ondemand.install_on_demand_cli(None, "not-a-cli")
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "")
    with pytest.raises(RuntimeError, match="没有配置 CLI 安装目录"):
        await cli_ondemand.install_on_demand_cli(None, "pi")


async def test_install_on_demand_claude_code_uses_pinned_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cli"
    log = tmp_path / "npm.log"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    monkeypatch.setenv("NPM_TEST_LOG", str(log))
    monkeypatch.setenv("NPM_TEST_CLAUDE", "1")
    monkeypatch.setenv("NPM_TEST_VERSION", claude_install.CLAUDE_CODE_VERSION)
    _use_fake_npm(tmp_path, monkeypatch)
    _adapt_claude_version_probe(monkeypatch)
    path = await cli_ondemand.install_on_demand_cli(None, "claude-code")
    assert path == claude_install.claude_code_binary(str(root))
    calls = log.read_text(encoding="utf-8")
    assert (
        "@anthropic-ai/claude-code@" + claude_install.CLAUDE_CODE_VERSION in calls
    )
