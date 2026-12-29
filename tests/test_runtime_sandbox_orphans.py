"""Docker sandbox orphan process counting and reclaim tests.

Overlaps kept alongside existing tests:

- Docker sandbox lifecycle, inspect/gone handling and fake Docker CLI helpers are also covered by ``test_runtime_docker_cases.py`` and ``test_runtime_sandbox_docker.py``; this file keeps orphan-reclaim scenarios intact.

Platform/implementation adaptations:

- ``test_docker_process_listing_runs_in_posix_shell`` needs a real POSIX ``sh`` and procfs; it is skipped on Windows and any host without ``/proc/1/stat``.
- The fake ``docker`` command is replaced with a Python dispatcher and a ``docker.cmd`` launcher on Windows so PATH resolution through ``shutil.which`` works. cmd.exe truncates multi-line arguments, but the orphan reclaim flow only asserts inspect/exec call presence and the ``stop -t 0 box`` call, which is unaffected.
- The wrapped case uses ``ManagedSandbox(sandbox=...)`` to exercise ``unwrap_sandbox``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hhcortex.runtime import sandbox_docker_orphans as orphans
from hhcortex.runtime.sandbox_docker import DockerSandbox
from hhcortex.runtime.sandbox_manager import ManagedSandbox


def test_count_leftover_processes() -> None:
    # tini (1) -> keep-alive sh (7) -> sleep (8); the listing shell is 40 with
    # a transient child 41.
    init_chain = "1 0 100\n7 1 101\n8 7 101\n40 0 900\n41 40 901\n"
    cases = [
        ("only the init chain", "self 40\n" + init_chain, 0, None),
        (
            "agent CLI still attached through docker exec",
            "self 40\n" + init_chain + "20 0 500\n21 20 501\n22 21 502\n",
            3,
            None,
        ),
        (
            "tool orphaned to tini after the CLI died",
            "self 40\n" + init_chain + "30 1 600\n",
            1,
            None,
        ),
        (
            "orphan started in the same tick as the keep-alive command",
            "self 40\n" + init_chain + "9 1 101\n",
            1,
            None,
        ),
        ("container without tini", "self 40\n1 0 100\n7 1 100\n40 0 900\n", 0, None),
        (
            "no PID 1",
            "self 40\n7 1 101\n40 0 900\n",
            0,
            "container process listing has no PID 1",
        ),
        (
            "no listing shell",
            init_chain,
            0,
            "container process listing has no listing shell",
        ),
        (
            "garbage",
            "self 40\n" + init_chain + "x y\n",
            0,
            'parse container process listing: "x y"',
        ),
    ]
    for name, listing, want, want_err in cases:
        got, err = orphans.count_leftover_processes(listing)
        assert got == want, name
        assert (str(err) if err is not None else None) == want_err, name


def test_docker_process_listing_runs_in_posix_shell() -> None:
    if os.name == "nt" or not os.path.exists("/proc/1/stat"):
        pytest.skip("no procfs")
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("no POSIX sh")
    proc = subprocess.run(
        [shell, "-c", orphans.DOCKER_PROCESS_LISTING],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    out = proc.stdout.decode("utf-8", errors="replace")
    _, err = orphans.count_leftover_processes(out)
    assert err is None, f"parse listing: {err}\n{out}"
    assert f"\n{os.getpid()} " in out, f"listing misses the test process {os.getpid()}:\n{out}"


def _install_fake_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    running: str,
    listing: str,
    listing_fails: bool,
) -> Path:
    bin_dir = tmp_path / f"fakebin-{len(list(tmp_path.iterdir()))}"
    bin_dir.mkdir(parents=True)
    calls = bin_dir / "calls"
    source = (
        "import sys\n"
        f"CALLS = {str(calls)!r}\n"
        "args = sys.argv[1:]\n"
        "with open(CALLS, 'a', encoding='utf-8', newline='\\n') as handle:\n"
        "    handle.write(' '.join(args) + '\\n')\n"
        "if args and args[0] == 'inspect':\n"
        f"    if {running!r} == 'gone':\n"
        "        sys.stderr.write('Error: No such object: box\\n')\n"
        "        sys.exit(1)\n"
        f"    sys.stdout.write({running!r} + '\\n')\n"
        "    sys.exit(0)\n"
        "if args and args[0] == 'exec':\n"
        f"    if {listing_fails!r}:\n"
        "        sys.stderr.write('OCI runtime exec failed\\n')\n"
        "        sys.exit(126)\n"
        f"    sys.stdout.write({listing!r})\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n"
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
        launcher.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    return calls


def _docker_calls(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


async def test_reclaim_orphaned_workload_stops_container_with_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = (
        "self 40\n1 0 100\n7 1 101\n8 7 101\n40 0 900\n20 0 500\n21 20 501\n"
    )
    calls = _install_fake_docker(tmp_path, monkeypatch, "true", listing, False)
    sb = DockerSandbox(id="run", name="box", workspace=str(tmp_path))
    got, err = await orphans.reclaim_orphaned_workload(
        None, ManagedSandbox(sandbox=sb)
    )
    assert (got, err) == (2, None)
    log = _docker_calls(calls)
    assert "stop -t 0 box\n" in log


async def test_reclaim_orphaned_workload_leaves_idle_container_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = "self 40\n1 0 100\n7 1 101\n8 7 101\n40 0 900\n"
    calls = _install_fake_docker(tmp_path, monkeypatch, "true", listing, False)
    sb = DockerSandbox(id="run", name="box", workspace=str(tmp_path))
    got, err = await orphans.reclaim_orphaned_workload(None, sb)
    assert (got, err) == (0, None)
    log = _docker_calls(calls)
    assert "stop" not in log


async def test_reclaim_orphaned_workload_stops_container_it_cannot_inspect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_fake_docker(tmp_path, monkeypatch, "true", "", True)
    sb = DockerSandbox(id="run", name="box", workspace=str(tmp_path))
    got, err = await orphans.reclaim_orphaned_workload(None, sb)
    assert (got, err) == (-1, None)
    log = _docker_calls(calls)
    assert "stop -t 0 box\n" in log


async def test_reclaim_orphaned_workload_skips_stopped_or_missing_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for state in ("false", "gone"):
        calls = _install_fake_docker(tmp_path, monkeypatch, state, "", False)
        sb = DockerSandbox(id="run", name="box", workspace=str(tmp_path))
        got, err = await orphans.reclaim_orphaned_workload(None, sb)
        assert (got, err) == (0, None), state
        log = _docker_calls(calls)
        assert "exec" not in log and "stop" not in log, state


async def test_reclaim_orphaned_workload_ignores_started_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = "self 40\n1 0 100\n7 1 101\n20 0 500\n"
    calls = _install_fake_docker(tmp_path, monkeypatch, "true", listing, False)
    sb = DockerSandbox(id="run", name="box", workspace=str(tmp_path))
    sb.started = True
    got, err = await orphans.reclaim_orphaned_workload(None, sb)
    assert (got, err) == (0, None)
    assert _docker_calls(calls) == ""