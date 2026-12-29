"""Covers toolchain package installation/linking guards, stale launcher
replacement, missing prefix bin errors, copy failures that name the binary,
published copy reuse and modes, multi-process late-publisher and concurrent
sharing behavior, published-only sandbox exec env, PATH loader gating, and the
unusable CLI directory error branches.

Overlap notes:
- Published-toolchain exec-env cases overlap the custom image/isolated image checks in ``test_runtime_toolchain_paths.py`` and ``test_runtime_agentcli_install.py``; this file keeps the unpublished-toolchain check.
- Loader-missing path setup overlaps ``test_runtime_toolchain_paths.py``.
- Unusable CLI directory and helper error branches extend ``runtime_toolchain_dir`` coverage beyond the happy paths in ``test_runtime_toolchain_paths.py``.

Platform adaptations:
- The child-process helper test is represented by a skipped placeholder; late-publisher and concurrent-copy scenarios run lightweight Python child processes instead of re-running pytest in a subprocess.
- On Windows extensionless fixture scripts cannot carry POSIX executable mode bits and ``cp -a`` is unavailable; tests install a test-local regular-file executable adapter and a Python copy fallback (also inside child processes). ``sh`` PATH execution skips when POSIX ``sh`` or ``/bin/sh`` is unavailable, and the 0o755 mode assertion is POSIX-only.
- Guard tests rely on symlinks and non-empty directory replacement; they run wherever fixture symlinks can be created and skip otherwise.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat as stat_module
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import DockerfileDefinition
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import toolchain
from hhcortex.runtime.sandbox_docker import DockerSandbox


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
        monkeypatch.setattr(toolchain, "file_is_executable", _regular_file_is_executable)
    if shutil.which("cp") is None:
        monkeypatch.setattr(toolchain, "copy_preserving", _python_copy_preserving)
    yield


def _write_toolchain_fixture(tmp_path: Path) -> Path:
    prefix = Path(tempfile.mkdtemp(prefix="toolchain-prefix-", dir=str(tmp_path)))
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


def _require_symlinks(tmp_path: Path) -> None:
    probe = tmp_path / "symlink-probe"
    try:
        os.symlink("probe-target", probe)
    except OSError:
        pytest.skip("symlinks are not available")


_TOOLCHAIN_CHILD_SCRIPT = r'''
import asyncio
import os
import shutil
import stat
import sys
from pathlib import Path

sys.path.insert(0, os.environ["LF_TOOLCHAIN_SRC"])
from hhcortex.runtime import toolchain

prefix = os.environ["LF_TOOLCHAIN_PREFIX"]
toolchain.toolchain_node_prefix = prefix
toolchain.toolchain_python_dir = os.path.join(prefix, "no-python")
commit = os.path.join(prefix, "commit")
toolchain.toolchain_commit_file = commit
if not os.path.exists(commit):
    with open(commit, "wb") as handle:
        handle.write(b"testbuild\n")
os.environ["AGENTFLOW_RUNTIME_CLI_DIR"] = os.environ["LF_TOOLCHAIN_CLI"]
marker = os.environ.get("LF_TOOLCHAIN_MARKER", "")
if marker:
    def before_lock() -> None:
        with open(marker, "wb"):
            pass
    toolchain.toolchain_before_lock = before_lock

if os.name == "nt":
    def adapted_file_is_executable(path: str) -> bool:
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
        return stat.S_ISREG(info.st_mode)
    toolchain.file_is_executable = adapted_file_is_executable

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
    toolchain.copy_preserving = copy_preserving

async def main() -> None:
    dir_path = await toolchain.runtime_toolchain_dir()
    await toolchain.ensure_toolchain_cli(dir_path, "fakecli")
    print("TOOLCHAIN_DIR=" + dir_path)

asyncio.run(main())
'''


def _toolchain_child_argv() -> list[str]:
    return [sys.executable, "-X", "utf8", "-c", _TOOLCHAIN_CHILD_SCRIPT]


def _toolchain_child_env(prefix: Path, cli_dir: Path | str, marker: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "LF_TOOLCHAIN_SRC": str(Path(__file__).resolve().parents[1] / "src"),
            "LF_TOOLCHAIN_PREFIX": str(prefix),
            "LF_TOOLCHAIN_CLI": str(cli_dir),
            "LF_TOOLCHAIN_MARKER": marker,
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _start_toolchain_child(
    prefix: Path, cli_dir: Path | str, marker: str
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        _toolchain_child_argv(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=_toolchain_child_env(prefix, cli_dir, marker),
    )


def test_link_toolchain_launchers_links_only_that_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    try:
        os.symlink(
            "../lib/node_modules/fakepkg/bin/fake.js",
            prefix / "bin" / "fakecli-alt",
        )
    except OSError:
        pytest.skip("symlinks are not available")
    plain = prefix / "bin" / "plain"
    plain.write_bytes(b"#!/bin/sh\n")
    if os.name != "nt":
        os.chmod(plain, 0o755)
    dir_path = tmp_path / "dest"
    (dir_path / "bin").mkdir(parents=True)
    (dir_path / "bin" / "fakecli").write_bytes(b"stale")

    toolchain.link_toolchain_launchers(str(dir_path), "fakepkg")
    for name in ("fakecli", "fakecli-alt"):
        link = os.readlink(dir_path / "bin" / name)
        assert link == "../lib/node_modules/fakepkg/bin/fake.js"
    for name in ("npm", "npx", "node", "plain"):
        assert not os.path.lexists(dir_path / "bin" / name)


def test_link_toolchain_launchers_reports_missing_prefix_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    shutil.rmtree(prefix / "bin")
    with pytest.raises(RuntimeError):
        toolchain.link_toolchain_launchers(str(tmp_path / "dest"), "fakepkg")


async def test_install_toolchain_package_replaces_earlier_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    dir_path = tmp_path / "dest"
    dest = dir_path / "lib" / "node_modules" / "fakepkg"
    dest.mkdir(parents=True)
    old = dest / "old"
    old.write_bytes(b"")

    await toolchain.install_toolchain_package(str(dir_path), "fakecli", "fakepkg")
    assert toolchain.file_is_executable(str(dest / "bin" / "fake.js"))
    assert not old.exists()
    assert list((dir_path / "lib" / "node_modules").glob(".stage-*")) == []
    assert not os.path.lexists(dir_path / "bin")


async def test_install_toolchain_package_names_binary_in_copy_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    dir_path = tmp_path / "dest"
    with pytest.raises(RuntimeError, match="复制 gonecli 失败"):
        await toolchain.install_toolchain_package(str(dir_path), "gonecli", "@scope/gone")
    scope_dir = dir_path / "lib" / "node_modules" / "@scope"
    assert list(scope_dir.glob(".stage-*")) == []


def test_link_toolchain_launchers_skips_earlier_unrelated_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    try:
        os.symlink(
            "../lib/node_modules/otherpkg/bin/other.js",
            prefix / "bin" / "aaa-other",
        )
    except OSError:
        pytest.skip("symlinks are not available")
    plain = prefix / "bin" / "aab-plain"
    plain.write_bytes(b"#!/bin/sh\n")
    if os.name != "nt":
        os.chmod(plain, 0o755)
    dir_path = tmp_path / "dest"
    (dir_path / "bin").mkdir(parents=True)

    toolchain.link_toolchain_launchers(str(dir_path), "fakepkg")
    assert (
        os.readlink(dir_path / "bin" / "fakecli")
        == "../lib/node_modules/fakepkg/bin/fake.js"
    )
    for name in ("aaa-other", "aab-plain"):
        assert not os.path.lexists(dir_path / "bin" / name)


def test_link_toolchain_launchers_reports_link_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    dir_path = tmp_path / "dest"
    with pytest.raises(RuntimeError):
        toolchain.link_toolchain_launchers(str(dir_path), "fakepkg")


async def test_ensure_toolchain_cli_reports_launcher_link_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    try:
        os.symlink(
            "../lib/node_modules/fakepkg/bin/fake.js",
            prefix / "bin" / "fakecli-alt",
        )
    except OSError:
        pytest.skip("symlinks are not available")
    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path != ""
    busy = Path(dir_path) / "bin" / "fakecli-alt" / "busy"
    busy.mkdir(parents=True)
    with pytest.raises(RuntimeError):
        await toolchain.ensure_toolchain_cli(dir_path, "fakecli")


def test_toolchain_child_process() -> None:
    if os.environ.get("LF_TOOLCHAIN_CHILD") != "1":
        pytest.skip("helper process")


async def test_toolchain_late_publisher_keeps_published_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = Path(tempfile.mkdtemp(prefix="toolchain-cli-", dir=str(tmp_path)))
    _use_toolchain_fixture(monkeypatch, prefix, cli_dir)
    parent = cli_dir / "toolchain"
    dir_path = parent / "testbuild"
    unlock = toolchain.lock_toolchain(str(parent))
    unlocked = False
    marker = tmp_path / "waiting"
    child = _start_toolchain_child(prefix, cli_dir, str(marker))
    try:
        deadline = time.monotonic() + 30.0
        while not marker.exists():
            if time.monotonic() > deadline:
                unlock()
                unlocked = True
                child.kill()
                out, _ = child.communicate(timeout=10)
                pytest.fail(f"child never reached the toolchain lock: {out}")
            await asyncio.sleep(0.02)
        (dir_path / "bin").mkdir(parents=True)
        published = dir_path / "bin" / "published-cli"
        published.write_bytes(b"#!/bin/sh\n")
        if os.name != "nt":
            os.chmod(published, 0o755)
        (dir_path / ".ready").write_bytes(b"")
        unlock()
        unlocked = True
        out, _ = child.communicate(timeout=60)
        assert child.returncode == 0, out
        assert "TOOLCHAIN_DIR=" + str(dir_path) in out
        assert toolchain.file_is_executable(str(published))
        assert toolchain.file_is_executable(str(dir_path / "bin" / "fakecli"))
    finally:
        if not unlocked:
            unlock()
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=10)


async def test_toolchain_concurrent_processes_share_one_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = Path(tempfile.mkdtemp(prefix="toolchain-cli-", dir=str(tmp_path)))
    _use_toolchain_fixture(monkeypatch, prefix, cli_dir)
    children = [_start_toolchain_child(prefix, cli_dir, "") for _ in range(4)]
    try:
        for child in children:
            out, _ = child.communicate(timeout=90)
            assert child.returncode == 0, out
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=10)
    dir_path = cli_dir / "toolchain" / "testbuild"
    for name in ("node", "npm", "npx", "fakecli"):
        assert os.path.lexists(dir_path / "bin" / name), f"missing {name}"
    entries = list((cli_dir / "toolchain").iterdir())
    for entry in entries:
        assert not entry.name.startswith(".stage-")


async def test_toolchain_exec_env_uses_only_published_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    cli_dir = tmp_path / "cli"
    _use_toolchain_fixture(monkeypatch, prefix, cli_dir)
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex:test")
    custom = DockerSandbox(
        dockerfile=DockerfileDefinition(content="FROM debian:bookworm\n")
    )
    assert custom.toolchain_exec_env() is None
    assert not (cli_dir / "toolchain").exists()
    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path != ""
    env = custom.toolchain_exec_env()
    assert " ".join(env or []) == "-e " + toolchain.TOOLCHAIN_ENV + "=" + dir_path
    platform = DockerSandbox(
        dockerfile=DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    )
    assert platform.toolchain_exec_env() is None


@pytest.mark.skipif(sys.platform == "win32", reason="toolchain PATH execution requires POSIX sh")
def test_toolchain_path_setup_requires_its_loader(tmp_path: Path) -> None:
    sh = shutil.which("sh")
    if sh is None or not os.path.exists("/bin/sh"):
        pytest.skip("POSIX sh not available")
    mounted = tmp_path / "toolchain"
    mounted.mkdir()

    def run(interp: str) -> str:
        (mounted / ".interp").write_bytes((interp + "\n").encode("utf-8"))
        env = dict(os.environ)
        env[toolchain.TOOLCHAIN_ENV] = str(mounted)
        completed = subprocess.run(
            [
                sh,
                "-c",
                "set -eu\nPATH=/usr/bin:/bin\n"
                + toolchain.TOOLCHAIN_PATH_SETUP
                + 'printf %s "$PATH"',
            ],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        return completed.stdout

    want = "/usr/bin:/bin:" + str(mounted) + "/bin:" + str(mounted) + "/python/bin"
    assert run("/bin/sh") == want
    assert run(str(mounted / "missing-ld.so")) == "/usr/bin:/bin"
    (mounted / ".interp").unlink()
    completed = subprocess.run(
        [
            sh,
            "-c",
            "set -eu\nPATH=/usr/bin:/bin\n"
            + toolchain.TOOLCHAIN_PATH_SETUP
            + 'printf %s "$PATH"',
        ],
        check=False,
        env={**os.environ, toolchain.TOOLCHAIN_ENV: str(mounted)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout == "/usr/bin:/bin"


async def test_runtime_toolchain_dir_reports_unusable_cli_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    file_path = tmp_path / "not-a-dir"
    file_path.write_bytes(b"")
    _use_toolchain_fixture(monkeypatch, prefix, file_path)
    with pytest.raises(RuntimeError, match="准备工具链目录失败"):
        await toolchain.runtime_toolchain_dir()
    sandbox = DockerSandbox(
        dockerfile=DockerfileDefinition(content="FROM debian:bookworm\n")
    )
    assert sandbox.toolchain_exec_env() is None
    with pytest.raises(RuntimeError, match="准备工具链目录失败"):
        await sandbox.toolchain_cli_exec_env("fakecli")


async def test_ensure_toolchain_cli_reports_copy_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    try:
        os.symlink(
            "../lib/node_modules/gone/bin/gone.js",
            prefix / "bin" / "gonecli",
        )
    except OSError:
        pytest.skip("symlinks are not available")
    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path != ""
    with pytest.raises(RuntimeError, match="复制 gonecli 失败"):
        await toolchain.ensure_toolchain_cli(dir_path, "gonecli")
    assert not os.path.lexists(Path(dir_path) / "bin" / "gonecli")
    assert list((Path(dir_path) / "lib" / "node_modules").glob(".stage-*")) == []


async def test_toolchain_published_copies_are_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = _write_toolchain_fixture(tmp_path)
    _use_toolchain_fixture(monkeypatch, prefix, tmp_path / "cli")
    dir_path = await toolchain.runtime_toolchain_dir()
    assert dir_path != ""
    if os.name != "nt":
        assert stat_module.S_IMODE(os.stat(dir_path).st_mode) == 0o755
    sentinel = Path(dir_path) / "sentinel"
    sentinel.write_bytes(b"")
    again = await toolchain.runtime_toolchain_dir()
    assert again == dir_path
    assert sentinel.exists()

    await toolchain.ensure_toolchain_cli(dir_path, "fakecli")
    marker = Path(dir_path) / "lib" / "node_modules" / "fakepkg" / "marker"
    marker.write_bytes(b"")
    await toolchain.ensure_toolchain_cli(dir_path, "fakecli")
    assert marker.exists()
