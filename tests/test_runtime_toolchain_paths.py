"""Covers toolchain package launcher parsing, build-key fallbacks, platform-image
gating and base-tool copies, on-demand bundled CLI package staging and launcher
linking, unbundled binary no-ops, toolchain PATH wrapper execution, ELF loader
recording, and custom-image-only CLI exec environment preparation.

Overlap notes:
- Launcher target parsing and key fallback cases overlap ``test_runtime_agentcli_install.py::test_toolchain_package_parses_launcher_targets`` and ``::test_toolchain_key_fallbacks``; scenarios are kept alongside those checks.
- Mounted toolchain PATH wrapper execution overlaps ``test_runtime_agentcli_install.py::test_toolchain_exec_env_and_with_path`` and ``test_runtime_conv_hooks.py::test_docker_process_argv_and_child_activity`` with POSIX ``sh`` PATH expansion and supervisor argv prefix.
- Node loader recording overlaps ``test_runtime_agentcli_install.py::test_toolchain_elf_interpreter`` with the host ``sh`` loader and the copy-time ``.interp`` marker.
- On Windows extensionless fixture scripts cannot carry POSIX executable mode bits and ``cp -a`` is unavailable; these tests install a test-local regular-file executable adapter and a Python copy fallback when needed, without changing production behavior. ``sh`` execution and host-ELF loader scenarios skip when POSIX ``sh`` or a dynamic ELF loader is unavailable.
"""

from __future__ import annotations

import os
import shutil
import stat as stat_module
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from hhcortex.domain.models import DockerfileDefinition
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import toolchain
from hhcortex.runtime.conversation_docker_process import (
    docker_conversation_process_argv,
    docker_conversation_stop_argv,
)
from hhcortex.runtime.sandbox_docker import DockerSandbox


def _install_windows_adapters(
    monkeypatch: pytest.MonkeyPatch, non_executable: set[str] | None = None
) -> set[str]:
    blocked = non_executable if non_executable is not None else set()
    if os.name == "nt":

        def adapted_file_is_executable(path: str) -> bool:
            if path == "" or str(path) in blocked:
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

        monkeypatch.setattr(
            toolchain, "file_is_executable", adapted_file_is_executable
        )
    if shutil.which("cp") is None:

        async def copy_preserving(dst: str, *sources: str) -> None:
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

        monkeypatch.setattr(toolchain, "copy_preserving", copy_preserving)
    return blocked


def _write_toolchain_fixture(tmp_path: Path) -> Path:
    prefix = Path(
        tempfile.mkdtemp(prefix="toolchain-prefix-", dir=str(tmp_path))
    )
    for directory in ("bin", "lib/node_modules/npm/bin", "lib/node_modules/fakepkg/bin"):
        (prefix / directory).mkdir(parents=True, exist_ok=True)
    for file in (
        "bin/node",
        "lib/node_modules/npm/bin/npm-cli.js",
        "lib/node_modules/fakepkg/bin/fake.js",
    ):
        path = prefix / file
        path.write_bytes(b"#!/bin/sh\n")
        if os.name != "nt":
            os.chmod(path, 0o755)
    for name, target in {
        "npm": "../lib/node_modules/npm/bin/npm-cli.js",
        "npx": "../lib/node_modules/npm/bin/npm-cli.js",
        "fakecli": "../lib/node_modules/fakepkg/bin/fake.js",
    }.items():
        try:
            os.symlink(target, prefix / "bin" / name)
        except OSError:
            pytest.skip("symlinks are not available")
    return prefix


def _use_toolchain_fixture(
    monkeypatch: pytest.MonkeyPatch, prefix: Path, cli_dir: Path | str
) -> None:
    monkeypatch.setattr(toolchain, "toolchain_node_prefix", str(prefix))
    monkeypatch.setattr(toolchain, "toolchain_python_dir", str(prefix / "no-python"))
    commit = prefix / "commit"
    monkeypatch.setattr(toolchain, "toolchain_commit_file", str(commit))
    commit.write_bytes(b"testbuild\n")
    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(cli_dir))


def test_toolchain_package_parses_launcher_targets() -> None:
    cases = [
        ("../lib/node_modules/@openai/codex/bin/codex.js", "@openai/codex", True),
        (
            "../lib/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy",
            "@tencent-ai/codebuddy-code",
            True,
        ),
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


def test_toolchain_key_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    assert toolchain.toolchain_key() == "testbuild"
    stamp = 1_700_000_000
    modules = prefix / "lib" / "node_modules"
    os.utime(modules, (stamp, stamp))
    mtime_key = f"mtime-{stamp}"
    commit = prefix / "commit"
    for value in ("", "  \n", "abc def", "../escape", "a\\b", "two\nlines"):
        commit.write_bytes(value.encode("utf-8"))
        assert toolchain.toolchain_key() == mtime_key
    commit.unlink()
    assert toolchain.toolchain_key() == mtime_key
    monkeypatch.setattr(toolchain, "toolchain_node_prefix", str(tmp_path / "empty"))
    assert toolchain.toolchain_key() == "default"


async def test_runtime_toolchain_dir_disabled_outside_platform_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = tmp_path / "cli"
    blocked = _install_windows_adapters(monkeypatch)
    _use_toolchain_fixture(monkeypatch, prefix, "")
    assert await toolchain.runtime_toolchain_dir() == ""

    monkeypatch.setenv("AGENTFLOW_RUNTIME_CLI_DIR", str(cli_dir))
    node = prefix / "bin" / "node"
    if os.name == "nt":
        blocked.add(str(node))
    else:
        os.chmod(node, 0o644)
    assert await toolchain.runtime_toolchain_dir() == ""
    node.unlink()
    assert await toolchain.runtime_toolchain_dir() == ""
    assert not (cli_dir / "toolchain").exists()


async def test_runtime_toolchain_dir_copies_base_tools_and_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = tmp_path / "cli"
    _install_windows_adapters(monkeypatch)
    _use_toolchain_fixture(monkeypatch, prefix, cli_dir)
    python_dir = prefix / "python"
    monkeypatch.setattr(toolchain, "toolchain_python_dir", str(python_dir))
    (python_dir / "bin").mkdir(parents=True)
    python3 = python_dir / "bin" / "python3"
    python3.write_bytes(b"#!/bin/sh\n")
    if os.name != "nt":
        os.chmod(python3, 0o755)

    want = cli_dir / "toolchain" / "testbuild"
    (want / "bin").mkdir(parents=True)
    stale = want / "bin" / "stale"
    stale.write_bytes(b"")

    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path == str(want)
    assert not stale.exists()
    for relative in (
        "bin/node",
        "bin/npm",
        "bin/npx",
        "lib/node_modules/npm/bin/npm-cli.js",
        "python/bin/python3",
    ):
        assert toolchain.file_is_executable(os.path.join(dir_path, relative))
    link = os.readlink(os.path.join(dir_path, "bin", "npm"))
    assert link == "../lib/node_modules/npm/bin/npm-cli.js"
    for relative in ("bin/fakecli", "lib/node_modules/fakepkg"):
        assert not os.path.lexists(os.path.join(dir_path, relative))
    assert os.path.exists(os.path.join(dir_path, ".ready"))

    marker = Path(dir_path) / "bin" / "kept"
    marker.write_bytes(b"")
    again = await toolchain.runtime_toolchain_dir()
    assert again == dir_path
    assert marker.exists()


async def test_runtime_toolchain_dir_without_python_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = tmp_path / "cli"
    _install_windows_adapters(monkeypatch)
    _use_toolchain_fixture(monkeypatch, prefix, cli_dir)
    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path != ""
    assert not (Path(dir_path) / "python").exists()


async def test_ensure_toolchain_cli_copies_scoped_package_and_all_launchers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = tmp_path / "cli"
    _install_windows_adapters(monkeypatch)
    _use_toolchain_fixture(monkeypatch, prefix, cli_dir)
    pkg = prefix / "lib" / "node_modules" / "@scope" / "agent"
    (pkg / "bin").mkdir(parents=True)
    for file in ("bin/agent.js", "bin/agent-mcp.js"):
        path = pkg / file
        path.write_bytes(b"#!/bin/sh\n")
        if os.name != "nt":
            os.chmod(path, 0o755)
    for name, target in {
        "agent": "../lib/node_modules/@scope/agent/bin/agent.js",
        "agent-mcp": "../lib/node_modules/@scope/agent/bin/agent-mcp.js",
    }.items():
        try:
            os.symlink(target, prefix / "bin" / name)
        except OSError:
            pytest.skip("symlinks are not available")
    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path != ""

    await toolchain.ensure_toolchain_cli(dir_path, "agent")
    for name in ("agent", "agent-mcp"):
        assert toolchain.file_is_executable(os.path.join(dir_path, "bin", name))
    assert toolchain.file_is_executable(
        os.path.join(dir_path, "lib", "node_modules", "@scope", "agent", "bin", "agent.js")
    )
    for relative in ("bin/fakecli", "lib/node_modules/fakepkg"):
        assert not os.path.lexists(os.path.join(dir_path, relative))
    scope_dir = Path(dir_path) / "lib" / "node_modules" / "@scope"
    assert all(not entry.name.startswith(".stage-") for entry in scope_dir.iterdir())

    kept = Path(dir_path) / "lib" / "node_modules" / "@scope" / "agent" / "kept"
    kept.write_bytes(b"")
    await toolchain.ensure_toolchain_cli(dir_path, "agent-mcp")
    assert kept.exists()


async def test_ensure_toolchain_cli_ignores_unbundled_binaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = tmp_path / "cli"
    _use_toolchain_fixture(monkeypatch, prefix, cli_dir)
    dir_path = str(cli_dir / "toolchain" / "testbuild")
    cases = [
        ("", "fakecli"),
        (dir_path, ""),
        (dir_path, "../bin/fakecli"),
        (dir_path, "bin/fakecli"),
        (dir_path, "bin\\fakecli"),
        (dir_path, "npm"),
        (dir_path, "node"),
        (dir_path, "missing"),
    ]
    for directory, binary in cases:
        await toolchain.ensure_toolchain_cli(directory, binary)
    assert not (cli_dir / "toolchain").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="toolchain PATH execution requires POSIX sh")
def test_with_toolchain_path_appends_mounted_toolchain(tmp_path: Path) -> None:
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("sh not available")
    image = os.path.dirname(sh)
    mounted = tmp_path / "toolchain"
    mounted.mkdir()
    (mounted / ".interp").write_bytes((sh + "\n").encode("utf-8"))

    def run(extra_env: dict[str, str] | None = None) -> list[str]:
        argv = toolchain.with_toolchain_path(
            [
                "sh",
                "-c",
                'printf \'%s|%s|%s\' "$PATH" "$1" "$2"',
                "argv0",
                "two words",
                "--flag",
            ]
        )
        env = {"PATH": image}
        if extra_env:
            env.update(extra_env)
        completed = subprocess.run(
            argv, check=False, env=env, capture_output=True, text=True
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        return completed.stdout.split("|")

    got = run({toolchain.TOOLCHAIN_ENV: str(mounted)})
    assert got[0] == image + ":" + str(mounted) + "/bin:" + str(mounted) + "/python/bin"
    assert got[1] == "two words"
    assert got[2] == "--flag"
    for extra_env in (
        {},
        {toolchain.TOOLCHAIN_ENV: ""},
        {toolchain.TOOLCHAIN_ENV: str(mounted / "missing")},
    ):
        assert run(extra_env)[0] == image
    for argv in (
        docker_conversation_process_argv("/tmp/p", ["codex"]),
        docker_conversation_stop_argv("/tmp/p"),
    ):
        assert (
            len(argv) >= 4
            and argv[0] == "sh"
            and argv[1] == "-c"
            and argv[2].startswith(toolchain.TOOLCHAIN_PATH_SETUP)
            and argv[3] == "python3"
        )


@pytest.mark.skipif(sys.platform == "win32", reason="host ELF loader check requires POSIX sh")
async def test_runtime_toolchain_dir_records_node_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("sh not available")
    sh = os.path.realpath(sh)
    interp = toolchain.elf_interpreter(sh)
    if interp == "":
        pytest.skip(f"{sh} is not a dynamic ELF executable")
    assert interp.startswith("/")
    assert not any(ch in interp for ch in "\x00\r\n")
    assert os.stat(interp)

    script = tmp_path / "script"
    script.write_bytes(b"#!/bin/sh\n")
    truncated = tmp_path / "truncated"
    truncated.write_bytes(b"\x7fELF but truncated")
    for path in (tmp_path / "missing", script, truncated):
        assert toolchain.elf_interpreter(str(path)) == ""

    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli-script")
    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path != ""
    assert not (Path(dir_path) / ".interp").exists()

    raw = Path(sh).read_bytes()
    prefix = _write_toolchain_fixture(tmp_path)
    node = prefix / "bin" / "node"
    node.write_bytes(raw)
    os.chmod(node, 0o755)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli-elf")
    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path != ""
    assert (Path(dir_path) / ".interp").read_text(encoding="utf-8") == interp + "\n"


async def test_toolchain_cli_exec_env_only_for_custom_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = tmp_path / "cli"
    _install_windows_adapters(monkeypatch)
    _use_toolchain_fixture(monkeypatch, prefix, cli_dir)
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-runtime:test")

    platform = DockerSandbox(
        dockerfile=DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    )
    assert await platform.toolchain_cli_exec_env("fakecli") is None
    assert not (cli_dir / "toolchain").exists()

    custom = DockerSandbox(
        dockerfile=DockerfileDefinition(content="FROM debian:bookworm\n")
    )
    expected_dir = cli_dir / "toolchain" / "testbuild"
    env = await custom.toolchain_cli_exec_env("fakecli")
    assert env == ["-e", toolchain.TOOLCHAIN_ENV + "=" + str(expected_dir)]
    assert toolchain.file_is_executable(
        os.path.join(str(expected_dir), "bin", "fakecli")
    )
    assert custom.toolchain_exec_env() == env

    with_files = DockerSandbox(
        dockerfile=DockerfileDefinition(
            content=sd.ISOLATED_DOCKERFILE, files={"extra": "x"}
        )
    )
    assert with_files.toolchain_exec_env() == env

    (prefix / "bin" / "node").unlink()
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli-missing")
    assert await custom.toolchain_cli_exec_env("fakecli") is None
    assert custom.toolchain_exec_env() is None
