"""CLI install, version, live-config and toolchain tests."""

from __future__ import annotations

import asyncio
import io
import json
import os
import stat as stat_module
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex.runtime import (
    claude_install,
    cli_install_progress,
    cli_live_config,
    cli_ondemand,
    cli_script_install,
    cli_version,
    cursor_install,
    toolchain,
)


def _make_executable(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\n")
    try:
        os.chmod(path, 0o755)
    except OSError:
        pass
    if os.name == "nt" and path.suffix.lower() not in (".exe", ".bat", ".cmd", ".com"):
        pytest.skip("Windows file modes do not mark extensionless scripts executable")


def test_cli_version_from_output_table() -> None:
    cases = [
        ("codebuddy", "2.185.0\n", "2.185.0"),
        ("codex", "codex-cli 0.163.0\n", "0.163.0"),
        ("claude-code", "2.1.326 (Claude Code)\n", "2.1.326"),
        ("opencode", "1.19.6\n", "1.19.6"),
        ("cursor", "2026.11.13-eacade1\n", "2026.11.13-eacade1"),
        ("agy", "1.5.13\n", "1.5.13"),
        ("kimi", "2.7.1\n", "2.7.1"),
        ("pi", "1.5.2\n", "1.5.2"),
        ("dsh", "0.2.2-rc.1+build\n", "0.2.2-rc.1+build"),
        ("zcode", "0.17.1\n", "0.17.1"),
        ("zcode", "ZCode CLI v0.17.1\n", "0.17.1"),
        ("zcode", "Node 20.20.2\nUpgrade available: 0.17.1\n", ""),
    ]
    for provider, output, want in cases:
        assert cli_version.cli_version_from_output(provider, output) == want
    assert cli_version.normalize_cli_version(" v1.2.3 ") == "1.2.3"
    assert cli_version.normalize_cli_version("bad") == ""


def test_cli_version_metadata_from_package_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "pkg"
    binary = pkg / "bin" / "dsh.exe"
    _make_executable(binary)
    (pkg / "package.json").write_text(
        json.dumps({"name": "@deepseek-ai/dsh", "version": "0.2.2-rc.1"}), encoding="utf-8"
    )
    link = tmp_path / "dsh"
    try:
        os.symlink(binary, link)
    except OSError:
        pytest.skip("symlinks are not available")
    monkeypatch.delenv("AGENTFLOW_MANAGED_CLI_ROOT", raising=False)
    version, source = cli_version.cli_installation_version("dsh", str(link))
    assert (version, source) == ("0.2.2-rc.1", "package_metadata")


def test_observe_cli_version_reports_metadata_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = tmp_path / "pkg"
    binary = pkg / "bin" / "dsh.exe"
    _make_executable(binary)
    (pkg / "package.json").write_text(
        json.dumps({"name": "@deepseek-ai/dsh", "version": "0.2.2-rc.1"}), encoding="utf-8"
    )
    link = tmp_path / "dsh-link"
    try:
        os.symlink(binary, link)
    except OSError:
        pytest.skip("symlinks are not available")
    monkeypatch.delenv("AGENTFLOW_MANAGED_CLI_ROOT", raising=False)
    seen: list[tuple[str, str]] = []
    cancel = cli_version.observe_cli_version(
        None, None, "dsh", str(link), lambda version, source: seen.append((version, source))
    )
    cancel()
    assert seen == [("0.2.2-rc.1", "package_metadata")]


def test_cli_ondemand_catalog_and_args() -> None:
    catalog = cli_ondemand.on_demand_cli_catalog()
    assert cli_ondemand.on_demand_installable("opencode")
    assert not cli_ondemand.on_demand_installable("not-a-cli")
    assert catalog["dsh"].package == "@deepseek-ai/dsh@" + cli_ondemand.DEEP_SEEK_HARNESS_VERSION
    assert cli_ondemand.on_demand_cli_label("codex") == "Codex"
    assert cli_ondemand.on_demand_cli_label("claude-code") == "Claude Code"
    base = ["install", "--prefix", "/stage", "--no-audit", "--no-fund", "--omit=dev", "--save-exact"]
    strict = cli_ondemand.npm_cli_install_args(
        "/stage", cli_ondemand.OnDemandCLI(package="opencode-ai@1.0.0")
    )
    assert strict == [*base, "--engine-strict", "opencode-ai@1.0.0"]
    relaxed = cli_ondemand.npm_cli_install_args(
        "/stage", cli_ondemand.OnDemandCLI(package="dsh@2", relax_engines=True)
    )
    assert relaxed == [*base, "--engine-strict=false", "dsh@2"]
    assert cli_ondemand.script_cli_installer("https://cursor.com/install").startswith(
        "installer_url='https://cursor.com/install'\n"
    )


def test_activate_npm_stage_replaces_current_and_missing_binary(tmp_path: Path) -> None:
    parent = tmp_path / "pkg"
    old = parent / "current" / "stale.txt"
    old.parent.mkdir(parents=True)
    old.write_text("old", encoding="utf-8")
    stage = parent / ".install-x"
    binary = "tool.exe" if os.name == "nt" else "tool"
    staged_bin = stage / "node_modules" / ".bin" / binary
    _make_executable(staged_bin)
    path = cli_ondemand.activate_npm_stage(str(parent), str(stage), binary)
    want = parent / "current" / "node_modules" / ".bin" / binary
    assert path == str(want)
    assert claude_install.file_is_executable(path)
    assert not old.exists()
    assert not stage.exists()

    missing_parent = tmp_path / "missing"
    missing_stage = missing_parent / ".install-y"
    missing_stage.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="安装后没有找到可执行文件 tool"):
        cli_ondemand.activate_npm_stage(str(missing_parent), str(missing_stage), "tool")
    assert not (missing_parent / "current").exists()


def test_install_command_error_keeps_final_cause() -> None:
    cause = "安装失败：下载被关闭"
    output = "### 19.6%\r" * 90 + cause
    got = cli_ondemand.install_command_error(None, RuntimeError("exit status 1"), output.encode())
    assert len(got) == cli_ondemand.INSTALL_ERROR_LIMIT
    assert got.endswith(cause)
    cancelled = SimpleNamespace(is_set=lambda: True)
    assert cli_ondemand.install_command_error(cancelled, RuntimeError("x"), b"") == "安装超时或已取消"
    assert cli_ondemand.install_command_error(None, TimeoutError("x"), b"") == "安装超时或已取消"


def test_install_command_error_shows_npm_cause() -> None:
    output = (
        "npm error code ECONNREFUSED\n"
        "npm error syscall connect\n"
        "npm error FetchError: request to http://127.0.0.1:18691/@openai%2fcodex failed, "
        "reason: connect ECONNREFUSED 127.0.0.1:18691\n"
        "npm error\n"
        "npm error For a full report see:\n"
        "npm error /root/.npm/_logs/2026-12-01T19_22_05_971Z-debug-0.log\n"
        "npm notice If you need help configuring a proxy, see: 'npm help config'\n"
        "npm error A complete log of this run can be found in: "
        "/root/.npm/_logs/2026-12-01T19_22_05_971Z-debug-0.log\n"
    )
    got = cli_ondemand.install_command_error(None, RuntimeError("exit status 1"), output.encode())
    assert len(got) == cli_ondemand.INSTALL_ERROR_LIMIT
    assert "npm error code ECONNREFUSED" in got
    assert "reason: connect ECONNREFUSED" in got


def test_install_on_demand_rejects_unknown_engine_and_empty_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(RuntimeError, match="不能从对话安装"):
        asyncio.run(cli_ondemand.install_on_demand_cli(None, "not-a-cli"))
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "")
    with pytest.raises(RuntimeError, match="没有配置 CLI 安装目录"):
        asyncio.run(cli_ondemand.install_npm_cli(None, cli_ondemand.OnDemandCLI(engine="pi"), None))
    with pytest.raises(RuntimeError, match="安装 Pi 失败") as wrapped:
        asyncio.run(cli_ondemand.install_on_demand_cli(None, "pi"))
    assert wrapped.value.__cause__ is not None


def test_install_on_demand_npm_installs_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        pytest.skip("Windows scripts lack executable bits; npm shim is POSIX")
    root = tmp_path / "cli"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    calls: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: object) -> tuple[bytes, str | None]:
        del kwargs
        calls.append(list(argv))
        stage = Path(argv[argv.index("--prefix") + 1])
        binary = stage / "node_modules" / ".bin" / "opencode"
        _make_executable(binary)
        return b"", None

    monkeypatch.setattr(cli_ondemand, "run_combined", fake_run)
    first = asyncio.run(cli_ondemand.install_on_demand_cli(None, "opencode"))
    want = root / "opencode" / "current" / "node_modules" / ".bin" / "opencode"
    assert first == str(want)
    assert cli_ondemand.on_demand_cli_path("opencode") == (str(want), True)
    second = asyncio.run(cli_ondemand.install_on_demand_cli(None, "opencode"))
    assert second == str(want)
    assert len(calls) == 1
    assert "opencode-ai" in calls[0] and "--engine-strict" in calls[0]
    assert not list((root / "opencode").glob(".install-*"))


def test_claude_install_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert claude_install.CLAUDE_CODE_VERSION == "2.1.326"
    assert claude_install.tail_output("  hello  ") == "hello"
    long = claude_install.tail_output("z" * 3000)
    assert long.startswith("…") and long.endswith("z" * 100)
    assert claude_install.exit_status_text(2) == "exit status 2"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(tmp_path))
    assert claude_install.runtime_cli_dir() == str(tmp_path)
    binary = claude_install.claude_code_binary(str(tmp_path))
    assert binary == str(
        tmp_path / "claude-code" / "2.1.326" / "node_modules" / "@anthropic-ai" / "claude-code" / "bin"
        / "claude.exe"
    )
    assert claude_install.claude_code_bin_dir() == str(
        tmp_path / "claude-code" / "2.1.326" / "node_modules" / ".bin"
    )
    assert not claude_install.file_is_executable("")
    assert not claude_install.file_is_executable(str(tmp_path / "missing"))
    if os.name != "nt":
        script = tmp_path / "run.sh"
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(script, 0o755)
        assert claude_install.file_is_executable(str(script))


def test_resolve_claude_code_prefers_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_install, "_look_path", lambda name: "/usr/local/bin/" + name)
    assert asyncio.run(claude_install.resolve_claude_code(None)) == "/usr/local/bin/claude"

    async def fake_ensure() -> str:
        raise RuntimeError("missing install dir")

    monkeypatch.setattr(claude_install, "_look_path", lambda name: None)
    monkeypatch.setattr(claude_install, "ensure_claude_code", fake_ensure)
    with pytest.raises(RuntimeError, match="missing install dir"):
        asyncio.run(claude_install.resolve_claude_code(None))


def test_cli_live_config_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert cli_live_config.live_executor_args("codebuddy") == [
        "-p",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "-y",
        "--setting-sources",
        "none",
    ]
    assert cli_live_config.live_executor_args("codex") == [
        "exec",
        "--json",
        "--sandbox",
        "workspace-write",
        "--skip-git-repo-check",
    ]
    assert cli_live_config.live_executor_args("claude-code") == [
        "-p",
        "--output-format",
        "stream-json",
        "--permission-mode",
        "dontAsk",
    ]
    assert cli_live_config.live_executor_args("other") is None

    monkeypatch.setenv("CLI_LIVE_TIMEOUT", "15")
    assert cli_live_config.live_timeout() == 15.0
    monkeypatch.setenv("CLI_LIVE_TIMEOUT", "bad")
    assert cli_live_config.live_timeout() == 90.0

    assert cli_live_config.redact_live("key sk-abcdef123 end") == "key [redacted] end"
    assert cli_live_config.redact_live("token crsr_abc,next") == "token [redacted],next"

    clipped = cli_live_config.clip_live("啊" * 300)
    encoded = clipped.encode("utf-8")
    assert len(encoded) <= 700 + len("…".encode())
    assert clipped.endswith("…")
    assert encoded.decode("utf-8") == clipped

    config = tmp_path / "live.json"
    config.write_text(
        json.dumps(
            {
                "codex": {
                    "key": "sk-1",
                    "baseUrl": "https://example.invalid",
                    "protocol": "openai",
                    "model": "m",
                    "environment": "prod",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLI_LIVE_CONFIG", str(config))
    loaded = cli_live_config.load_live_config()
    assert loaded["codex"] == cli_live_config.LiveCLIConfig(
        key="sk-1",
        base_url="https://example.invalid",
        protocol="openai",
        model="m",
        environment="prod",
    )
    monkeypatch.delenv("CLI_LIVE_CONFIG", raising=False)
    with pytest.raises(RuntimeError, match="CLI_LIVE_CONFIG is required"):
        cli_live_config.load_live_config()


def test_cli_install_progress_wire_and_reporter() -> None:
    assert cli_install_progress.CLIInstallProgress().to_wire() == {}
    progress = cli_install_progress.CLIInstallProgress(
        phase=cli_install_progress.CLI_INSTALL_DOWNLOADING, downloaded_bytes=3, total_bytes=6
    )
    assert progress.to_wire() == {
        "phase": "downloading",
        "downloadedBytes": 3,
        "totalBytes": 6,
    }
    seen: list[cli_install_progress.CLIInstallProgress] = []
    cli_install_progress.report_phase(None, cli_install_progress.CLI_INSTALL_PREPARING)
    cli_install_progress.report_phase(seen.append, cli_install_progress.CLI_INSTALL_PREPARING)
    assert seen == [cli_install_progress.CLIInstallProgress(phase="preparing")]


def test_fetch_cli_installer_reports_progress() -> None:
    import httpx

    class _AsyncBytes(httpx.AsyncByteStream):
        async def __aiter__(self) -> object:
            yield b"abcdef"

        async def aclose(self) -> None:
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            headers={"Content-Length": "6"},
            stream=_AsyncBytes(),
        )

    saved = cli_script_install.cli_installer_transport
    cli_script_install.cli_installer_transport = httpx.MockTransport(handler)
    try:
        buffer = io.BytesIO()
        seen: list[cli_install_progress.CLIInstallProgress] = []
        asyncio.run(
            cli_script_install.fetch_cli_installer(
                None, "https://example.invalid/install.sh", buffer, seen.append
            )
        )
        assert buffer.getvalue() == b"abcdef"
        assert seen[0].phase == cli_install_progress.CLI_INSTALL_DOWNLOADING
        assert seen[-1].downloaded_bytes == 6
        assert seen[-1].total_bytes == 6
    finally:
        cli_script_install.cli_installer_transport = saved


def test_toolchain_package_parses_launcher_targets() -> None:
    cases = [
        ("../lib/node_modules/@openai/codex/bin/codex.js", "@openai/codex", True),
        ("../lib/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy", "@tencent-ai/codebuddy-code", True),
        ("../lib/node_modules/fakepkg/bin/fake.js", "fakepkg", True),
        ("../lib/node_modules/npm/bin/npm-cli.js", "", False),
        ("../lib/node_modules/@scope/only", "", False),
        ("../lib/node_modules/pkg", "", False),
        ("/usr/local/lib/node_modules/fakepkg/bin/fake.js", "", False),
        ("node", "", False),
        ("", "", False),
    ]
    for link, want, ok in cases:
        assert toolchain.toolchain_package(link) == (want, ok)


def test_toolchain_key_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = tmp_path / "prefix"
    (prefix / "lib" / "node_modules").mkdir(parents=True)
    commit = prefix / "commit"
    commit.write_text("testbuild\n", encoding="utf-8")
    monkeypatch.setattr(toolchain, "toolchain_node_prefix", str(prefix))
    monkeypatch.setattr(toolchain, "toolchain_commit_file", str(commit))
    assert toolchain.toolchain_key() == "testbuild"
    stamp = 1700000000
    os.utime(prefix / "lib" / "node_modules", (stamp, stamp))
    mtime_key = f"mtime-{stamp}"
    for value in ("", "  \n", "abc def", "../escape", "a\\b", "two\nlines"):
        commit.write_text(value, encoding="utf-8")
        assert toolchain.toolchain_key() == mtime_key
    commit.unlink()
    assert toolchain.toolchain_key() == mtime_key
    monkeypatch.setattr(toolchain, "toolchain_node_prefix", str(tmp_path / "empty"))
    assert toolchain.toolchain_key() == "default"


def test_toolchain_location_requires_executable_node_and_cli_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "prefix"
    bin_dir = prefix / "bin"
    bin_dir.mkdir(parents=True)
    node = bin_dir / "node"
    node.write_bytes(b"#!/bin/sh\n")
    if os.name == "nt":
        node = bin_dir / "node.exe"
        node.write_bytes(b"MZ")
    commit = prefix / "commit"
    commit.write_text("build-1\n", encoding="utf-8")
    monkeypatch.setattr(toolchain, "toolchain_node_prefix", str(prefix))
    monkeypatch.setattr(toolchain, "toolchain_commit_file", str(commit))
    cli_dir = tmp_path / "cli"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(cli_dir))
    if os.name == "nt":
        # Executable detection is extension based; path lookup uses the literal name.
        assert toolchain.toolchain_location() == ("", False)
        return
    os.chmod(node, 0o755)
    assert toolchain.toolchain_location() == (str(cli_dir / "toolchain" / "build-1"), True)
    assert toolchain.ready_toolchain_dir() == ""
    ready = cli_dir / "toolchain" / "build-1" / ".ready"
    ready.parent.mkdir(parents=True)
    ready.write_bytes(b"")
    assert toolchain.ready_toolchain_dir() == str(cli_dir / "toolchain" / "build-1")
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "")
    assert toolchain.toolchain_location() == ("", False)


def test_toolchain_elf_interpreter(tmp_path: Path) -> None:
    interp = b"/lib64/ld-linux-x86-64.so.2\x00"
    phoff = 64
    phentsize = 56
    header = bytearray(64)
    header[:4] = b"\x7fELF"
    header[4] = 2
    header[5] = 1
    struct.pack_into("<Q", header, 32, phoff)
    struct.pack_into("<H", header, 54, phentsize)
    struct.pack_into("<H", header, 56, 1)
    program = bytearray(phentsize)
    struct.pack_into("<I", program, 0, 3)
    interp_offset = phoff + phentsize
    struct.pack_into("<Q", program, 8, interp_offset)
    struct.pack_into("<Q", program, 32, len(interp))
    path = tmp_path / "elf-node"
    path.write_bytes(bytes(header) + bytes(program) + interp)
    assert toolchain.elf_interpreter(str(path)) == "/lib64/ld-linux-x86-64.so.2"

    assert toolchain.elf_interpreter(str(tmp_path / "missing")) == ""
    script = tmp_path / "script"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    assert toolchain.elf_interpreter(str(script)) == ""
    truncated = tmp_path / "truncated"
    truncated.write_bytes(b"\x7fELF but truncated")
    assert toolchain.elf_interpreter(str(truncated)) == ""


def test_toolchain_exec_env_and_with_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert toolchain.ISOLATED_DOCKERFILE
    wrapped = toolchain.with_toolchain_path(["codex", "exec"])
    assert wrapped[:3] == ["sh", "-c", toolchain.TOOLCHAIN_PATH_SETUP + 'exec "$0" "$@"']
    assert wrapped[3:] == ["codex", "exec"]

    sandbox = SimpleNamespace(dockerfile=SimpleNamespace(content="FROM debian:bookworm\n"))
    assert toolchain.toolchain_exec_env(sandbox) is None

    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(tmp_path))
    published = tmp_path / "toolchain" / toolchain.toolchain_key()
    published.mkdir(parents=True)
    (published / ".ready").write_bytes(b"")
    monkeypatch.setattr(toolchain, "toolchain_location", lambda: (str(published), True))
    assert toolchain.toolchain_exec_env(sandbox) == ["-e", "AGENTFLOW_TOOLCHAIN=" + str(published)]
    env, err = asyncio.run(toolchain.toolchain_cli_exec_env(sandbox, "missingcli"))
    assert err is None and env == ["-e", "AGENTFLOW_TOOLCHAIN=" + str(published)]


def test_cursor_install_shared_path_and_package_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(tmp_path))
    path = cursor_install.shared_cursor_cli_path()
    expected = tmp_path / "cursor" / (
        cursor_install._goos() + "-" + cursor_install._goarch()
    ) / "current" / cursor_install.CURSOR_CLI_BINARY
    assert path == str(expected)
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", "relative")
    assert cursor_install.shared_cursor_cli_path() == ""
    assert cursor_install.installed_cursor_package("") == ""

    home = tmp_path / "home"
    package_dir = home / ".local" / "share" / "cursor-agent" / "versions" / "2026.11.22-e9042b2"
    official = package_dir / "cursor-agent"
    _make_executable(official)
    legacy = home / ".local" / "bin" / "cursor-agent"
    legacy.parent.mkdir(parents=True)
    try:
        os.symlink(official, legacy)
    except OSError:
        pytest.skip("symlinks are not available")
    assert cursor_install.installed_cursor_package(str(home)) == str(package_dir)


def test_file_is_executable_extension_semantics(tmp_path: Path) -> None:
    if os.name == "nt":
        exe = tmp_path / "tool.exe"
        exe.write_bytes(b"MZ")
        txt = tmp_path / "tool.txt"
        txt.write_bytes(b"x")
        info = os.stat(txt)
        assert stat_module.S_ISREG(info.st_mode)
        assert claude_install.file_is_executable(str(exe))
        assert not claude_install.file_is_executable(str(txt))


def test_cli_ondemand_install_claude_code_uses_pinned_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cli"
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(root))
    calls: list[list[str]] = []

    async def fake_run(argv: list[str], **kwargs: object) -> tuple[bytes, str | None]:
        del kwargs
        if argv[0] == "npm":
            calls.append(list(argv))
            stage = Path(argv[argv.index("--prefix") + 1])
            target = stage / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
            _make_executable(target)
        return b"", None

    monkeypatch.setattr(claude_install, "run_combined", fake_run)
    path = asyncio.run(claude_install.ensure_claude_code())
    assert path == claude_install.claude_code_binary(str(root))
    assert claude_install.CLAUDE_CODE_VERSION in calls[0][-1]
    assert asyncio.run(claude_install.ensure_claude_code()) == path
    assert len(calls) == 1