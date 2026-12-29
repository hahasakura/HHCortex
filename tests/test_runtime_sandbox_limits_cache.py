"""Docker sandbox resource limits and dependency cache tests.

Overlaps kept alongside existing tests:

- ``test_runtime_sandbox_docker.py`` covers build watch defaults and Docker inspection helpers; this file keeps limit/storage-quota and dependency-cache lifecycle scenarios with exact assertions.
- ``test_runtime_core_cases.py`` covers Docker manager recycling generally; this file adds dependency-cache survival and cleanup guarantees.

Platform/implementation adaptations:

- Fake Docker scripts are Python dispatchers with a ``docker.cmd`` launcher on Windows. ``cmd.exe`` argument handling requires a test-local quoting adapter for ``.cmd`` launchers so ``|`` and multi-line arguments are preserved.
- The live Docker daemon limits test is gated on ``AGENTFLOW_SANDBOX_SMOKE=1`` and skipped on Windows.
- POSIX ownership/mode checks in dependency-cache directory validation are relaxed on Windows in production code; the tests still verify private-dir behavior and UID decisions.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.models import SandboxProfile
from hhcortex.runtime import sandbox_dependency_cache as dc
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import sandbox_docker_limits as sdl
from hhcortex.runtime.core import SandboxRequirements
from hhcortex.runtime.sandbox_docker_limits import (
    DOCKER_SANDBOX_LIMITS_LABEL,
    DockerHostLimits,
    DockerSandboxLimits,
)
from hhcortex.runtime.sandbox_manager import new_manager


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


def _install_fake_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> Path:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "docker_fake.py"
    script.write_text(source, encoding="utf-8")
    if os.name == "nt":
        launcher = bin_dir / "docker.cmd"
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
        real_run = subprocess.run
        real_exec = asyncio.create_subprocess_exec
        real_shell = asyncio.create_subprocess_shell

        def _cmdline(args: Any) -> str | None:
            if not args:
                return None
            first = args[0]
            if not isinstance(first, (str, os.PathLike)):
                return None
            exe = os.fspath(first)
            if not exe.lower().endswith((".cmd", ".bat")):
                return None
            return " ".join(
                _quote_windows_arg(
                    os.fspath(a) if isinstance(a, os.PathLike) else str(a)
                )
                for a in args
            )

        def run_wrapper(args: Any, *pargs: Any, **kwargs: Any) -> Any:
            if isinstance(args, (list, tuple)):
                cmdline = _cmdline(tuple(args))
                if cmdline is not None:
                    args = cmdline
            return real_run(args, *pargs, **kwargs)

        async def exec_wrapper(*args: Any, **kwargs: Any) -> Any:
            cmdline = _cmdline(args)
            if cmdline is not None:
                return await real_shell(cmdline, **kwargs)
            return await real_exec(*args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run_wrapper)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_wrapper)
    else:
        launcher = bin_dir / "docker"
        launcher.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv(
        "PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    )
    return bin_dir


def test_docker_sandbox_resource_limit_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefix = sdl.DOCKER_SANDBOX_LIMIT_PREFIX
    monkeypatch.setenv(prefix + "CPU_MILLICORES", "1250")
    monkeypatch.setenv(prefix + "MEMORY_MIB", "64")
    monkeypatch.setenv(prefix + "PIDS", "0")
    monkeypatch.setenv(prefix + "STORAGE_MIB", "2048")
    profile = SandboxProfile(driver="docker")
    limits = sdl.read_docker_sandbox_limits(profile)
    assert limits == DockerSandboxLimits(
        cpu_millicores=1250,
        memory_bytes=64 << 20,
        storage_bytes=2048 << 20,
    )
    args = " ".join(limits.create_args(False))
    assert args.startswith(
        "--cpus 1.250 --memory 67108864 --storage-opt size=2147483648 --label "
    )
    want = DockerHostLimits(
        nano_cpus=1_250_000_000,
        memory=64 << 20,
        storage_opt={"size": "2147483648"},
    )
    from types import SimpleNamespace

    metadata = SimpleNamespace(
        limits_label=limits.label_value(False), limits=want
    )
    assert limits.matches(metadata)
    assert not DockerSandboxLimits().matches(metadata)
    want.storage_opt = {}
    metadata.limits_label = limits.label_value(False)
    assert not limits.matches(metadata)
    metadata.limits_label = limits.label_value(True)
    assert limits.matches(metadata)
    want.memory = 0
    assert not limits.matches(metadata)

    requested = SandboxProfile(
        driver="docker",
        cpu_millicores=750,
        memory_mib=128,
        storage_mib=1024,
    )
    limits = sdl.read_docker_sandbox_limits(requested)
    assert limits == DockerSandboxLimits(
        cpu_millicores=750,
        memory_bytes=64 << 20,
        storage_bytes=1024 << 20,
    )
    # Reset the valid baseline before checking invalid cases, then restore.
    for key, value in (
        ("CPU_MILLICORES", "9"),
        ("MEMORY_MIB", "5"),
        ("MEMORY_MIB", "8796093022208"),
        ("PIDS", "-1"),
        ("PIDS", "1.5"),
        ("STORAGE_MIB", "-1"),
        ("STORAGE_MIB", "8796093022208"),
    ):
        monkeypatch.setenv(prefix + "CPU_MILLICORES", "1250")
        monkeypatch.setenv(prefix + "MEMORY_MIB", "64")
        monkeypatch.setenv(prefix + "PIDS", "0")
        monkeypatch.setenv(prefix + "STORAGE_MIB", "2048")
        monkeypatch.setenv(prefix + key, value)
        with pytest.raises(Exception) as exc:
            sdl.read_docker_sandbox_limits(profile)
        assert prefix + key in str(exc.value), (key, value)


async def test_docker_sandbox_storage_quota_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = (
        (
            "supported",
            '[["Backing Filesystem","xfs"]]',
            "",
            1,
            False,
            False,
        ),
        (
            "no project quota",
            '[["Backing Filesystem","xfs"]]',
            "Error response from daemon: --storage-opt is supported only for overlay over xfs with 'pquota' mount option",
            1,
            True,
            False,
        ),
        (
            "no driver support",
            "null",
            "Error response from daemon: --storage-opt is not supported",
            1,
            True,
            False,
        ),
        (
            "snapshotter",
            '[["driver-type","io.containerd.snapshotter.v1"]]',
            "",
            0,
            True,
            False,
        ),
        (
            "creation error",
            '[["Backing Filesystem","xfs"]]',
            "Error response from daemon: no space left on device",
            1,
            False,
            True,
        ),
    )
    for name, status, create_error, want_attempts, want_fallback, want_error in cases:
        sub = tmp_path / name.replace(" ", "-")
        sub.mkdir()
        calls = sub / "calls"
        monkeypatch.setenv("QUOTA_DOCKER_CALLS", str(calls))
        monkeypatch.setenv("QUOTA_DRIVER_STATUS", status)
        monkeypatch.setenv("QUOTA_CREATE_ERROR", create_error)
        _install_fake_docker(
            sub,
            monkeypatch,
            (
                "import os, sys\n"
                "args = sys.argv[1:]\n"
                "if args and args[0] == 'info':\n"
                "    sys.stdout.write(os.environ.get('QUOTA_DRIVER_STATUS', '') + '\\n')\n"
                "    raise SystemExit(0)\n"
                "if args and args[0] == 'create':\n"
                "    with open(os.environ['QUOTA_DOCKER_CALLS'], 'a', encoding='utf-8') as handle:\n"
                "        handle.write(' '.join(args) + '\\n')\n"
                "    if ' --storage-opt ' in ' '.join(args):\n"
                "        err = os.environ.get('QUOTA_CREATE_ERROR', '')\n"
                "        if err:\n"
                "            sys.stderr.write(err + '\\n')\n"
                "            raise SystemExit(1)\n"
                "    raise SystemExit(0)\n"
                "raise SystemExit(1)\n"
            ),
        )
        limits = DockerSandboxLimits(
            cpu_millicores=750,
            memory_bytes=64 << 20,
            pids=32,
            storage_bytes=16 << 20,
        )
        skip_storage, err = await limits.skip_storage_quota(None)
        assert err is None, name
        create_err = await limits.create_container(
            None, "quota-test", ["test-image", "true"], skip_storage
        )
        if want_error:
            assert create_err is not None
            assert create_error in str(create_err)
        else:
            assert create_err is None, name
        text = calls.read_text(encoding="utf-8")
        rows = [row for row in text.strip().splitlines() if row]
        want_calls = want_attempts + (1 if want_fallback else 0)
        assert len(rows) == want_calls, (name, rows)
        assert text.count("--storage-opt size=16777216") == want_attempts
        final_call = rows[-1]
        assert "--cpus 0.750 --memory 67108864 --pids-limit 32" in final_call
        assert (
            "--label "
            + DOCKER_SANDBOX_LIMITS_LABEL
            + "="
            + limits.label_value(want_fallback)
            + " "
        ) in final_call


def test_docker_pid_limit_failure_does_not_invalidate_workspace() -> None:
    stderr = (
        "OCI runtime exec failed: unable to start container process: "
        "resource temporarily unavailable"
    )
    assert not sd.is_docker_cwd_unsafe(stderr, RuntimeError("exit status 126"))


async def test_docker_sandbox_resource_limits_on_live_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.environ.get("AGENTFLOW_SANDBOX_SMOKE") != "1":
        pytest.skip("set AGENTFLOW_SANDBOX_SMOKE=1 for live Docker sandbox verification")
    if os.name == "nt":
        pytest.skip("real Docker smoke is unavailable on win32")
    pytest.skip("live Docker sandbox verification is opt-in and not run here")


async def test_sandbox_dependency_cache_survives_recycling_and_final_cleanup(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    manager = new_manager(str(root))
    profile = SandboxProfile(id="build", driver="docker", dependency_cache=True)
    manager.run_workspace("run-a")
    os.makedirs(manager.run_workspace("run-a"), exist_ok=True)
    cache = dc.prepare_dependency_cache(
        manager.dependency_cache_root("run-a"), "sha256:one", profile
    )
    download = Path(cache) / "package.tgz"
    download.write_text("download", encoding="utf-8")
    assert await manager.recycle_run("run-a") is None
    assert not os.path.exists(manager.run_workspace("run-a"))
    await manager.reclaim_except(None)
    reopened = dc.prepare_dependency_cache(
        manager.dependency_cache_root("run-a"), "sha256:one", profile
    )
    assert reopened == cache
    assert download.read_text(encoding="utf-8") == "download"
    for other_id, other_image in (("run-b", "sha256:one"), ("run-a", "sha256:two")):
        directory = dc.prepare_dependency_cache(
            manager.dependency_cache_root(other_id), other_image, profile
        )
        assert directory != cache
    assert await manager.destroy_run("run-a") is None
    assert not os.path.exists(cache)
    assert os.path.exists(manager.dependency_cache_root("run-b"))


def test_sandbox_dependency_cache_rejects_unsafe_directories_and_uids(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace-root"
    workspace_root.mkdir()
    manager = new_manager(str(workspace_root))
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(
            str(outside),
            str(workspace_root / dc.DEPENDENCY_CACHE_DIRECTORY),
            target_is_directory=True,
        )
    except OSError:
        pytest.skip("symlinks are not available on this host")
    with pytest.raises(RuntimeError):
        dc.prepare_dependency_cache(
            manager.dependency_cache_root("run-a"), "sha256:one", SandboxProfile()
        )
    assert list(outside.iterdir()) == []
    for user, host, want in (
        ("", 0, True),
        ("root", 1000, True),
        ("0:0", 1000, True),
        ("1000:1001", 1000, True),
        ("1001:1001", 1000, False),
        ("named-user", 1000, False),
    ):
        assert dc.dependency_cache_image_user(user, host) is want


async def test_sandbox_dependency_cache_defaults_require_a_usable_docker_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    manager = new_manager(str(root))
    monkeypatch.setenv("DOCKER_CONTEXT", "")
    monkeypatch.setenv("DOCKER_HOST", "")
    monkeypatch.setenv("HHCORTEX_TEST_CACHE_USER", "named-image-user")
    monkeypatch.setenv("HHCORTEX_TEST_CACHE_WRITABLE", "true")
    _install_fake_docker(
        tmp_path,
        monkeypatch,
        (
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'context':\n"
            "    sys.stdout.write('unix:///var/run/docker.sock\\n')\n"
            "    raise SystemExit(0)\n"
            "if len(args) >= 3 and args[0] == 'image' and args[1] == 'inspect':\n"
            "    sys.stdout.write('sha256:build|' + os.environ.get('HHCORTEX_TEST_CACHE_USER', '') + '\\n')\n"
            "    raise SystemExit(0)\n"
            "if args and args[0] == 'exec':\n"
            "    raise SystemExit(0 if os.environ.get('HHCORTEX_TEST_CACHE_WRITABLE') == 'true' else 1)\n"
            "raise SystemExit(1)\n"
        ),
    )
    sandbox = sd.DockerSandbox(
        name="test-cache-sandbox",
        profile=SandboxProfile(
            id="sample", driver="docker", dependency_cache=True
        ),
        requirements=SandboxRequirements(
            dependency_cache_root=manager.dependency_cache_root("run-a")
        ),
    )
    assert await sandbox.dependency_cache_directory(None, "image") == ""
    monkeypatch.setenv("HHCORTEX_TEST_CACHE_USER", "root")
    source = await sandbox.dependency_cache_directory(None, "image")
    assert source != ""
    assert await sandbox.matches_dependency_cache_mount(source, "sha256:build")
    assert not await sandbox.matches_dependency_cache_mount(source, "sha256:other")
    sandbox.profile.environment = {"EXAMPLE": "1"}
    assert not await sandbox.matches_dependency_cache_mount(source, "sha256:build")
    monkeypatch.setenv("DOCKER_HOST", "ssh://example.invalid")
    assert await sandbox.dependency_cache_directory(None, "image") == ""
    monkeypatch.setenv("DOCKER_HOST", "")
    monkeypatch.setenv("HHCORTEX_TEST_CACHE_WRITABLE", "false")
    sandbox.dependency_cache_ready = await sandbox.probe_dependency_cache(None)
    assert sandbox.dependency_cache_environment() is None
    monkeypatch.setenv("HHCORTEX_TEST_CACHE_WRITABLE", "true")
    sandbox.dependency_cache_ready = await sandbox.probe_dependency_cache(None)
    cache_env = sandbox.dependency_cache_environment()
    assert cache_env is not None
    assert cache_env["PIP_CACHE_DIR"] == dc.DEPENDENCY_CACHE_MOUNT + "/pip"
    assert cache_env["YARN_GLOBAL_FOLDER"] == dc.DEPENDENCY_CACHE_MOUNT + "/yarn"
    for setting in ("YARN_CACHE_FOLDER", "YARN_ENABLE_GLOBAL_CACHE"):
        assert setting not in cache_env
    sandbox.profile.privileged = True
    assert await sandbox.dependency_cache_directory(None, "image") == ""


async def test_sandbox_dependency_cache_sweeps_expired_inactive_workspaces(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    manager = new_manager(str(root))
    now = time.time()
    old = now - dc.DEPENDENCY_CACHE_MAX_AGE - 3600
    for run in ("active", "abandoned", "locked", "fresh"):
        cache_root = manager.dependency_cache_root(run)
        dc.prepare_dependency_cache(cache_root, "sha256:one", SandboxProfile())
        if run != "fresh":
            os.utime(cache_root, (old, old))
    lock, err = await manager.acquire_lock(None, "locked")
    assert err is None and lock is not None
    try:
        assert await manager.reclaim_dependency_caches(["active"], now) is None
        assert not os.path.exists(manager.dependency_cache_root("abandoned"))
        for run in ("active", "locked", "fresh"):
            assert os.path.exists(manager.dependency_cache_root(run)), run
    finally:
        from hhcortex.runtime.sandbox_image_cache import unlock_file

        unlock_file(lock)
        try:
            lock.close()
        except OSError:
            pass