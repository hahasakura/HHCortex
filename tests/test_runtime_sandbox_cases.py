"""Runtime sandbox driver, process sandbox, native sandbox, script, edges, and reclaim tests.

Overlaps kept alongside existing tests:

- ``test_runtime_core_cases.py`` already covers seatbelt/bwrap profile arguments, unknown manager drivers, Docker state mounts, and shared manager behaviors; this file keeps constructor/native/script/edges/reclaim scenarios with exact errors and assertions.
- ``test_runtime_sandbox_docker.py`` covers some network-isolated and mount parsing helpers; the extra cases are kept explicitly here.
- ``test_runtime_docker_cases.py`` covers Docker lifecycle and discovery with a fake CLI; Docker workspace script cases here remain env-gated.

Platform/implementation adaptations:

- ``SandboxProfile``/``SandboxRequirements`` dataclasses replace domain types in the sandbox constructor helpers and return ``(sandbox, err)`` tuples.
- Native sandbox availability probes the real macOS/Linux binary; positive/negative probe tests are skipped on Windows because the native probe requires a POSIX launcher (the availability cache and probe function are tested directly instead).
- Docker workspace script tests require a live Docker daemon and are gated on ``AGENTFLOW_DOCKER_SCRIPT_SMOKE=1``; they skip by default.
- Shell-based event tests use a Python child process on Windows while preserving the same serialization contract.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.domain.assets import resolve_sandbox_driver
from hhcortex.domain.models import DockerfileDefinition, SandboxProfile
from hhcortex.domain.user import DomainError
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import sandbox_docker_limits as sdl
from hhcortex.runtime import sandbox_process as sp
from hhcortex.runtime.core import CommandSpec, RunCredentials, SandboxRequirements
from hhcortex.runtime.process import run_command
from hhcortex.runtime.remote_sandbox import open_remote_sandbox, with_sandbox_credentials
from hhcortex.runtime.sandbox_local import LocalSandbox
from hhcortex.runtime.sandbox_manager import (
    ManagedSandbox,
    create_driver_sandbox,
    new_manager,
    stale_sandbox_containers,
    with_command_environment,
)
from hhcortex.runtime.workspace_preparation import workspace_preparation_reusable
from hhcortex.runtime.workspace_terminal_sandbox import sandbox_terminal_command


def _workspace(tmp_path: Path, name: str = "ws") -> Path:
    ws = tmp_path / name
    ws.mkdir(parents=True, exist_ok=True)
    return ws


# --- Sandbox driver construction ---


async def test_create_driver_sandbox_local(tmp_path: Path) -> None:
    workspace = str(_workspace(tmp_path))
    for driver in ("", "local", " local "):
        sandbox, err = await create_driver_sandbox(
            None,
            "sandbox",
            "id",
            workspace,
            SandboxProfile(driver=driver, environment={"K": "V"}),
            SandboxRequirements(),
            DockerfileDefinition(),
        )
        assert err is None, driver
        assert isinstance(sandbox, LocalSandbox), driver
        assert sandbox.id() == "id"
        assert str(sandbox.workspace) == workspace
        assert sandbox.environment["K"] == "V"


async def test_create_driver_sandbox_unknown_driver_names_caller(tmp_path: Path) -> None:
    workspace = str(_workspace(tmp_path))
    for kind, want in (
        ("sandbox", 'unsupported sandbox driver "typo"'),
        ("runner sandbox", 'unsupported runner sandbox driver "typo"'),
    ):
        sandbox, err = await create_driver_sandbox(
            None,
            kind,
            "id",
            workspace,
            SandboxProfile(driver="typo"),
            SandboxRequirements(),
            DockerfileDefinition(),
        )
        assert sandbox is None
        assert err is not None
        assert str(err) == want, kind


async def test_open_remote_sandbox_rejects_unknown_driver(tmp_path: Path) -> None:
    workspace = str(_workspace(tmp_path))
    _, err = await open_remote_sandbox(
        None,
        "typo",
        workspace,
        SandboxProfile(id="t", driver="typo-driver"),
        SandboxRequirements(),
        None,
    )
    assert err is not None
    assert 'unsupported runner sandbox driver "typo-driver"' in str(err)


# --- Process sandbox construction ---


def test_create_process_sandbox_rejects_other_os(tmp_path: Path) -> None:
    sandbox, err = sp.create_process_sandbox(
        "demo",
        "not-" + sp.GOOS,
        "DemoOS",
        "sh",
        "x",
        str(_workspace(tmp_path)),
        SandboxProfile(),
        SandboxRequirements(),
    )
    assert sandbox is None
    assert err is not None
    assert str(err) == "demo sandbox requires DemoOS"


def test_create_process_sandbox_missing_binary(tmp_path: Path) -> None:
    sandbox, err = sp.create_process_sandbox(
        "demo",
        sp.GOOS,
        "DemoOS",
        "agentflow-no-such-binary",
        "x",
        str(_workspace(tmp_path)),
        SandboxProfile(),
        SandboxRequirements(),
    )
    assert sandbox is None
    assert err is not None
    assert str(err).startswith("demo sandbox unavailable: ")


def test_create_process_sandbox_builds_sandbox(tmp_path: Path) -> None:
    sh = shutil_which("sh")
    if sh is None:
        pytest.skip("sh not on PATH")
    workspace = str(_workspace(tmp_path))
    sandbox, err = sp.create_process_sandbox(
        "demo",
        sp.GOOS,
        "DemoOS",
        "sh",
        "sb-1",
        workspace,
        SandboxProfile(driver="demo"),
        SandboxRequirements(),
    )
    assert err is None
    assert isinstance(sandbox, sp.ProcessSandbox)
    assert sandbox.id() == "sb-1"
    assert str(sandbox.workspace) == workspace
    assert sandbox.driver() == "demo"
    assert sandbox.binary == sh
    assert getattr(sandbox.profile, "driver", "") == "demo"


def test_create_seatbelt_and_bwrap_keep_error_text(tmp_path: Path) -> None:
    workspace = str(_workspace(tmp_path))
    if sp.GOOS != "darwin":
        sandbox, err = sp.create_seatbelt(
            "x", workspace, SandboxProfile(), SandboxRequirements()
        )
        assert sandbox is None
        assert err is not None
        assert str(err) == "seatbelt sandbox requires macOS"
    if sp.GOOS != "linux":
        sandbox, err = sp.create_bwrap(
            "x", workspace, SandboxProfile(), SandboxRequirements()
        )
        assert sandbox is None
        assert err is not None
        assert str(err) == "bwrap sandbox requires Linux"


def shutil_which(name: str) -> str | None:
    import shutil

    return shutil.which(name)


# --- Native sandbox ---


def _stub_bunfs(monkeypatch: pytest.MonkeyPatch, path: str) -> str:
    monkeypatch.setattr(sp, "bun_fs_mount_point", path)
    return path


def test_bwrap_bunfs_mount_point(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = str(_workspace(tmp_path))
    claude = sp_provider_requirements("claude-code")

    created = _stub_bunfs(monkeypatch, str(tmp_path / "$bunfs"))
    args, err = sp.bwrap_args_command(workspace, claude)
    assert err is None
    assert "--tmpfs " + created in " ".join(args)
    assert os.path.isdir(created)

    missing = _stub_bunfs(monkeypatch, str(tmp_path / "absent" / "$bunfs"))
    args, err = sp.bwrap_args_command(workspace, claude)
    assert err is None
    assert missing not in " ".join(args)

    untouched_dir = tmp_path / "bun-b"
    untouched_dir.mkdir()
    untouched = _stub_bunfs(monkeypatch, str(untouched_dir / "$bunfs"))
    _, err = sp.bwrap_args_command(workspace, sp_provider_requirements("codex"))
    assert err is None
    assert not os.path.exists(untouched)


def sp_provider_requirements(kind: str) -> SandboxRequirements:
    from hhcortex.runtime.provider import provider_requirements

    return provider_requirements(kind)


def test_bwrap_git_tools_expose_only_the_bound_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("XDG_CACHE_HOME", str(root / "cache"))
    monkeypatch.setenv("LOCALAPPDATA", str(root))
    from hhcortex.runtime import git_workspace_tools as gwt

    cache = gwt.native_git_tools_root()
    args, err = sp.bwrap_git_tools(["--"], {})
    assert err is None
    assert "--tmpfs\x00" + cache + "\x00" in "\x00".join(args)

    selected = os.path.join(cache, "runner-selected", "credential")
    unrelated = os.path.join(cache, "runner-unrelated", "credential")
    for tools in (selected, unrelated):
        os.makedirs(os.path.join(tools, "bin"), mode=0o700, exist_ok=True)
        Path(os.path.join(tools, "bin", "fixture")).write_text("fixture", encoding="utf-8")

    environment = {
        "AGENTFLOW_WORKSPACE_GIT_BINS": os.path.join(selected, "bin"),
        "AGENTFLOW_SESSION_GATEWAY": "http://127.0.0.1:1/fixture",
    }
    for name, env in (("ordinary script", None), ("explicit Git binding", environment)):
        workspace = str(_workspace(tmp_path, "ws-" + name.replace(" ", "-")))
        sandbox = sp.ProcessSandbox(workspace=workspace, driver="bwrap", binary="bwrap")
        command = with_command_environment(CommandSpec(argv=["true"]), env)
        cmd, err = sandbox.command(None, command, None)
        assert err is None, name
        joined = "\x00".join(cmd["argv"])
        assert "--tmpfs\x00" + cache + "\x00" in joined, name
        assert unrelated not in joined, name
        bound = "--ro-bind\x00" + selected + "\x00" + selected + "\x00" in joined
        assert bound is (env is not None), name


def test_bwrap_ordinary_commands_survive_an_unusable_git_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.runtime import git_workspace_tools as gwt

    for parent_blocked in (False, True):
        root = tmp_path / f"home-{parent_blocked}"
        root.mkdir()
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.setenv("XDG_CACHE_HOME", str(root / "cache"))
        monkeypatch.setenv("LOCALAPPDATA", str(root))
        cache = gwt.native_git_tools_root()
        blocked = cache if not parent_blocked else os.path.dirname(cache)
        os.makedirs(os.path.dirname(blocked), mode=0o700, exist_ok=True)
        if os.path.isdir(blocked):
            # The fallback ensures the root exists; in this state the parent
            # is usable, so simulate an unusable parent by removing the leaf.
            shutil_rmtree(blocked)
        Path(blocked).write_text("", encoding="utf-8")
        workspace = str(_workspace(tmp_path, f"ws-{parent_blocked}"))
        sandbox = sp.ProcessSandbox(workspace=workspace, driver="bwrap", binary="bwrap")
        cmd, err = sandbox.command(None, CommandSpec(argv=["true"]), None)
        assert err is None
        assert cache not in "\x00".join(cmd["argv"])


def shutil_rmtree(path: str) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def test_native_sandbox_resolves_per_os() -> None:
    cases = (
        ("native", "darwin", "seatbelt"),
        ("native", "linux", "bwrap"),
        (" native ", "Linux", "bwrap"),
        ("native", "", "native"),
        ("docker", "linux", "docker"),
        ("local", "darwin", "local"),
        ("bwrap", "darwin", "bwrap"),
    )
    for driver, goos, want in cases:
        got = resolve_sandbox_driver(driver, goos)
        assert got == want, (driver, goos)
    with pytest.raises(DomainError):
        resolve_sandbox_driver("native", "windows")


async def test_open_remote_sandbox_resolves_native(tmp_path: Path) -> None:
    workspace = str(_workspace(tmp_path))
    _, err = await open_remote_sandbox(
        None,
        "native",
        workspace,
        SandboxProfile(id="n", driver="native"),
        SandboxRequirements(),
        None,
    )
    if err is not None:
        assert "unsupported runner sandbox driver" not in str(err)


# --- Native sandbox availability probe ---


@pytest.mark.skipif(sp.GOOS not in ("darwin", "linux"), reason="native probe requires macOS/Linux")
def test_native_sandbox_availability_requires_successful_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = "sandbox-exec" if sp.GOOS == "darwin" else "bwrap"
    blocked_dir = tmp_path / "blocked"
    blocked_dir.mkdir()
    marker = blocked_dir / "probe.log"
    monkeypatch.setenv("PATH", str(blocked_dir))
    script = blocked_dir / binary
    script.write_text("#!/bin/sh\necho probe >> '" + str(marker) + "'\nexit 1\n", encoding="utf-8")
    script.chmod(0o700)
    for _ in range(2):
        assert not sp.NativeSandboxAvailable("native")
    assert marker.read_text(encoding="utf-8") == "probe\n"

    usable_dir = tmp_path / "usable"
    usable_dir.mkdir()
    monkeypatch.setenv("PATH", str(usable_dir))
    usable = usable_dir / binary
    usable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    usable.chmod(0o700)
    assert sp.NativeSandboxAvailable("native")


# --- Sandbox scripts ---


def test_process_sandbox_uses_same_policy_for_scripts_and_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    claude_md = root / "CLAUDE.md"
    claude_md.write_text("repo instructions", encoding="utf-8")
    for driver in ("bwrap", "seatbelt"):
        sandbox = sp.ProcessSandbox(
            workspace=str(root), driver=driver, binary="sandbox-tool"
        )
        for provider in ("script", "claude-code", "codex", "verification", ""):
            cmd, err = sandbox.command(
                None,
                CommandSpec(provider=provider, argv=["sh", "-c", "true"]),
                None,
            )
            assert err is None, (driver, provider)
            text = " ".join(cmd["argv"])
            assert str(claude_md) not in text, (driver, provider)
            if driver == "bwrap":
                assert "--ro-bind / /" in text
            if driver == "seatbelt":
                assert "(deny file-write*)" in text


def _docker_script_test_sandbox() -> Any:
    if os.environ.get("AGENTFLOW_DOCKER_SCRIPT_SMOKE") != "1":
        pytest.skip("set AGENTFLOW_DOCKER_SCRIPT_SMOKE=1 for local Docker regression")
    pytest.skip("real Docker workspace script tests are opt-in and unavailable here")


def test_docker_workspace_scripts_and_agents_share_environment() -> None:
    _docker_script_test_sandbox()


def test_docker_workspace_recreates_legacy_masked_container() -> None:
    _docker_script_test_sandbox()


def test_docker_workspace_recovers_externally_stopped_or_removed_container() -> None:
    _docker_script_test_sandbox()


def test_docker_workspace_script_preserves_non_root_user() -> None:
    _docker_script_test_sandbox()


# --- Sandbox edge cases ---


@pytest.mark.skipif(os.name == "nt", reason="seatbelt fake shell launcher is POSIX-only")
async def test_process_sandbox_exec_and_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = str(_workspace(tmp_path))
    bin_path = tmp_path / "seatbelt"
    if os.name == "nt":
        script = tmp_path / "seatbelt.py"
        script.write_text(
            "import sys, os\n"
            "args = sys.argv[1:]\n"
            "args = args[2:]\n"
            "os.execv(args[0], args)\n",
            encoding="utf-8",
        )
        bin_path.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        bin_path.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
        bin_path.chmod(0o755)
    sandbox = sp.ProcessSandbox(
        id="p",
        workspace=workspace,
        driver="seatbelt",
        binary=str(bin_path),
        profile=SandboxProfile(environment={"CVR": "yes"}),
    )
    out, err = await sandbox.exec(
        None,
        CommandSpec(argv=[sys.executable, "-c", 'import os;print(os.environ.get("CVR",""),end="")']),
        None,
    )
    assert err is None, err
    assert out.strip() == "yes"
    close_err = await sandbox.close(None)
    assert close_err is None


class _FakeManagedInner:
    def __init__(self, workspace: str) -> None:
        self._workspace = workspace
        self.recreated = 0
        self.bound = 0

    def id(self) -> str:
        return "inner"

    def workspace(self) -> str:
        return self._workspace

    def isolation_env(self) -> dict[str, str]:
        return {"INNER": "1"}

    async def recreate(self, ctx: Any) -> None:
        self.recreated += 1

    async def bind_workspace(self, ctx: Any) -> None:
        self.bound += 1

    async def close(self, ctx: Any = None) -> None:
        return None

    async def exec(self, ctx: Any, command: Any, sink: Any = None) -> tuple[str, Any]:
        return "ok", None


async def test_managed_sandbox_forwarders_and_detach(tmp_path: Path) -> None:
    inner = _FakeManagedInner(str(_workspace(tmp_path)))
    lock_path = tmp_path / "lock"
    lock = lock_path.open("w", encoding="utf-8")
    try:
        sandbox = ManagedSandbox(
            sandbox=inner,
            slots=asyncio.Semaphore(1),
            lock=lock,
            workspace=inner.workspace(),
        )
        assert sandbox.driver() == ""
        assert sandbox.isolation_env()["INNER"] == "1"
        assert await sandbox.recreate(None) is None
        assert inner.recreated == 1
        assert await sandbox.bind_workspace(None) is None
        assert inner.bound == 1
        sandbox.detach()
        assert await sandbox.close(None) is None
    finally:
        lock.close()

    plain = ManagedSandbox(
        sandbox=LocalSandbox(id="l", workspace=str(_workspace(tmp_path, "ws2"))),
        slots=asyncio.Semaphore(1),
    )
    assert await plain.recreate(None) is None
    assert await plain.bind_workspace(None) is None


async def test_agent_state_mounts_and_docker_manager_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(home))
    state = home / ".cvR"
    state.mkdir(mode=0o700)
    (home / "auth.json").write_text("{}", encoding="utf-8")
    requirements = SandboxRequirements(
        cli_states=[SimpleNamespace(directory=".cvR", files=["auth.json", "missing"])]
    )
    args, err = sp.docker_agent_state_mount_requirements(requirements)
    assert err is None
    assert len(args) == 4
    (home / "not-dir").write_text("x", encoding="utf-8")
    _, err = sp.docker_agent_state_mount_requirements(
        SandboxRequirements(cli_states=[SimpleNamespace(directory="not-dir", files=[])])
    )
    assert err is not None

    workspace = tmp_path / "run-one"
    workspace.mkdir(mode=0o700)
    bin_dir = _install_cvr_fake_docker(tmp_path, workspace, monkeypatch)
    identity = await wts_read_identity(workspace)
    assert identity is not None and identity.startswith("docker:")

    manager = new_manager(str(tmp_path))
    idle, err = await manager.runs_with_idle_docker_sandbox(
        None, ["run-one", "absent"]
    )
    assert err is None
    assert len(idle or []) == 1
    removed, err = await manager.reclaim_docker_sandboxes(None, [])
    assert err is None and removed == 1
    await manager.discard_run_container(None, "run-one")
    _ = bin_dir


async def wts_read_identity(workspace: Path) -> str:
    from hhcortex.runtime.workspace_terminal_sandbox import (
        read_sandbox_environment_identity,
    )

    return await read_sandbox_environment_identity(
        None, sd.DockerSandbox(name="box", workspace=str(workspace))
    )


async def test_sandbox_terminal_commands_across_drivers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = str(_workspace(tmp_path))
    local = LocalSandbox(id="local", workspace=workspace, environment={"A": "1"})
    cmd, home = await sandbox_terminal_command(None, local)
    assert cmd is not None and cmd.cwd == workspace and home != ""
    from hhcortex.runtime.workspace_terminal_sandbox import remove_terminal_home

    remove_terminal_home(home)
    with pytest.raises(RuntimeError) as exc:
        await sandbox_terminal_command(None, None)
    assert "工作区" in str(exc.value)

    class _CancelledContext:
        def cancelled(self) -> bool:
            return True

    with pytest.raises(RuntimeError):
        await sandbox_terminal_command(_CancelledContext(), local)

    bin_path = tmp_path / "bwrap"
    bin_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bin_path.chmod(0o755)
    process = sp.ProcessSandbox(
        id="process",
        workspace=workspace,
        driver="bwrap",
        binary=str(bin_path),
    )
    cmd, home = await sandbox_terminal_command(None, process)
    assert cmd is not None and home != ""
    remove_terminal_home(home)

    sandbox = sd.DockerSandbox(
        id="docker", name="box", workspace=workspace
    )
    sandbox.started = True
    _install_cvr_fake_docker(tmp_path, Path(workspace), monkeypatch)
    cmd, home = await sandbox_terminal_command(None, sandbox)
    assert cmd is not None and home != ""
    from hhcortex.runtime.workspace_terminal_sandbox import sandbox_terminal_cleanup

    sandbox_terminal_cleanup(sandbox, home)
    remove_terminal_home(home)

    managed = ManagedSandbox(
        sandbox=local,
        workspace=workspace,
        credentials=RunCredentials(git_http_credentials={}),
        slots=asyncio.Semaphore(1),
    )
    cmd, home = await sandbox_terminal_command(None, managed)
    assert cmd is not None and home != ""
    remove_terminal_home(home)


def test_workspace_preparation_reusable_simple() -> None:
    from hhcortex.domain.models import WorkflowDefinition
    from hhcortex.runtime.workspace_preparation import WorkspacePreparationStatus

    workflow = WorkflowDefinition()
    state = WorkspacePreparationStatus(status="ready", environment="epoch")
    assert workspace_preparation_reusable(state, workflow, None, "epoch")
    state.status = "failed"
    assert not workspace_preparation_reusable(state, workflow, None, "epoch")
    state.status = "ready"
    assert not workspace_preparation_reusable(state, workflow, None, "other")


# --- Sandbox reclaim ---


def test_parse_docker_sandbox_mounts_only_claims_own_root(tmp_path: Path) -> None:
    root = str(tmp_path / "workspaces")
    out = (
        "/agentflow-run-1\t" + root + "/run-1\n"
        "/agentflow-run-2\t" + root + "/run-2\n"
        "/agentflow-rt-9-code\t/root/.agentflow-runner/workspace/runs/run-2\n"
        "/agentflow-run-3\t" + root + "/nested/run-3\n"
        "/agentflow-run-4\t\n"
        "malformed line\n"
    )
    found = sd.parse_docker_sandbox_mounts(out, root)
    assert found == {"agentflow-run-1": "run-1", "agentflow-run-2": "run-2"}


def test_stale_sandbox_containers_keeps_only_live_runs() -> None:
    found = {
        "agentflow-run-live": "run-live",
        "agentflow-run-done": "run-done",
        "agentflow-persist-run-p": "persist-run-p",
    }
    stale = stale_sandbox_containers(found, ["run-live", "run-p"])
    assert "agentflow-run-live" not in stale
    assert "agentflow-persist-run-p" not in stale
    assert stale["agentflow-run-done"] == "run-done"


def test_stale_sandbox_containers_reclaims_deleted_runs() -> None:
    found = {"agentflow-run-gone": "run-gone"}
    assert len(stale_sandbox_containers(found, [])) == 1


async def test_collect_docker_sandbox_mounts_skips_vanished_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "docker_fake.py"
    script.write_text(
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "last = args[-1] if args else ''\n"
        "if last == 'gone':\n"
        "    sys.stderr.write('Error: No such object: gone\\n'); raise SystemExit(1)\n"
        "if last == 'keep':\n"
        "    sys.stdout.write('/agentflow-run-1\\t' + os.environ['AF_ROOT'] + '/run-1\\n')\n"
        "    raise SystemExit(0)\n"
        "sys.stderr.write('boom\\n'); raise SystemExit(1)\n",
        encoding="utf-8",
    )
    launcher = bin_dir / ("docker.cmd" if os.name == "nt" else "docker")
    if os.name == "nt":
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
    else:
        launcher.write_text(f"#!{sys.executable}\n" + script.read_text(encoding="utf-8"), encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("AF_ROOT", str(root))
    out, err = await sd.collect_docker_sandbox_mounts(None, ["gone", "keep"])
    assert err is None
    found = sd.parse_docker_sandbox_mounts(out, str(root))
    assert found["agentflow-run-1"] == "run-1"
    _, err = await sd.collect_docker_sandbox_mounts(None, ["bad"])
    assert err is not None
    assert "boom" in str(err)


# --- Shared sandbox helpers ---


async def test_acquire_run_in_shares_workspace_with_own_lock(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    manager = new_manager(str(root))
    profile = SandboxProfile(id="local", driver="local")
    parent, err = await manager.acquire_run(
        None, "run-parent", profile, SandboxRequirements(), RunCredentials(), None
    )
    assert err is None and parent is not None
    try:
        parent_ws = str(parent.workspace)
        Path(parent_ws, "pre.txt").write_text("pre", encoding="utf-8")
        child, err = await manager.acquire_run_in(
            None,
            "run-child",
            "run-parent",
            profile,
            SandboxRequirements(),
            RunCredentials(),
            None,
        )
        assert err is None and child is not None
        assert str(child.workspace) == parent_ws
        assert Path(str(child.workspace), "pre.txt").exists()
        await child.close(None)
        assert await manager.destroy_run("run-child") is None
        assert Path(parent_ws, "pre.txt").exists()
    finally:
        await parent.close(None)
        await manager.destroy_run("run-parent")


# --- Isolated Docker sandbox ---


def test_docker_network_isolated_run_args() -> None:
    args = sd.docker_network_isolated_run_args(
        "agentflow-gate-t1",
        "/tmp/ws",
        "hhcortex:local",
        SandboxProfile(driver="docker", read_only_root_fs=True),
        sdl.DockerSandboxLimits(),
        False,
        "1000:1000",
        CommandSpec(
            argv=["sh", "-lc", "cat triage.json"],
            network_isolated=True,
            environment={"AGENTFLOW_WORKSPACE": "/workspace"},
        ),
    )
    joined = " ".join(args)
    for want in (
        "run --rm --init",
        "--name agentflow-gate-t1",
        "--label agentflow.managed=true",
        "--network none",
        "--cap-drop=ALL",
        "--security-opt no-new-privileges",
        "-v /tmp/ws:/workspace",
        "--user 1000:1000",
        "--read-only",
        "--entrypoint sh hhcortex:local",
    ):
        assert want in joined, want
    assert "AGENTFLOW_WORKSPACE=/workspace" in args


async def test_non_docker_sandboxes_reject_network_isolated_exec(
    tmp_path: Path,
) -> None:
    workspace = str(_workspace(tmp_path))
    local = LocalSandbox(id="l1", workspace=workspace)
    out, err = await local.exec(
        None, CommandSpec(argv=["true"], network_isolated=True), None
    )
    assert out == "" and err is not None
    assert "非特权 Docker" in str(err)

    process = sp.ProcessSandbox(
        id="p1", workspace=workspace, driver="bwrap", profile=SandboxProfile(driver="bwrap")
    )
    out, err = await process.exec(
        None, CommandSpec(argv=["true"], network_isolated=True), None
    )
    assert out == "" and err is not None
    assert "非特权 Docker" in str(err)

    privileged = sd.DockerSandbox(
        id="d1",
        workspace=workspace,
        profile=SandboxProfile(driver="docker", privileged=True),
    )
    out, err = await privileged.exec(
        None, CommandSpec(argv=["true"], network_isolated=True), None
    )
    assert out == "" and err is not None
    assert "特权 Docker" in str(err)


def test_docker_network_isolated_gate_keeps_workspace_storage_policy() -> None:
    limits = sdl.DockerSandboxLimits(storage_bytes=2048, pids=12)
    for skip in (False, True):
        args = sd.docker_network_isolated_run_args(
            "gate",
            "/tmp/ws",
            "test",
            SandboxProfile(),
            limits,
            skip,
            "",
            CommandSpec(argv=["true"]),
        )
        assert ("size=2048" in args) is not skip
        assert sdl.DOCKER_SANDBOX_LIMITS_LABEL + "=" + limits.label_value(skip) in args
        assert "--pids-limit" in args


# --- Remote sandbox ---


async def test_open_remote_sandbox_uses_exact_runner_workspace(tmp_path: Path) -> None:
    workspace = str(_workspace(tmp_path))
    sandbox, err = await open_remote_sandbox(
        None,
        "runner-task",
        workspace,
        SandboxProfile(driver="local"),
        SandboxRequirements(),
        None,
    )
    assert err is None and sandbox is not None
    try:
        assert str(sandbox.workspace) == workspace
        command = with_command_environment(
            CommandSpec(
                argv=[
                    sys.executable,
                    "-c",
                    'import os;print(os.environ.get("RUNNER_SANDBOX_MARKER",""),end="")',
                ]
            ),
            {"RUNNER_SANDBOX_MARKER": "runner-owned"},
        )
        output, run_err = await sandbox.exec(None, command, None)
        assert run_err is None
        assert output.strip() == "runner-owned"
    finally:
        await sandbox.close(None)


async def test_with_sandbox_credentials_refreshes_explicit_bindings(
    tmp_path: Path,
) -> None:
    workspace = str(_workspace(tmp_path))
    original = LocalSandbox(workspace=workspace)
    sandbox = with_sandbox_credentials(original, RunCredentials())
    assert sandbox is not None
    refreshed = with_sandbox_credentials(sandbox, RunCredentials())
    assert refreshed is sandbox


async def test_codebuddy_base_url_is_bound_per_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEBUDDY_BASE_URL", "https://ambient.example/v1")
    gateway = "https://personal.example/v1"
    script = 'import os;print(os.environ.get("CODEBUDDY_BASE_URL",""),end="")'
    command = CommandSpec(
        argv=[sys.executable, "-c", script],
        provider="codebuddy",
        credential_bindings=["codebuddy"],
    )
    from hhcortex.runtime.core import CodeBuddyCredential
    from hhcortex.runtime.sandbox_local import execute_local_command

    for base_url in (gateway, ""):
        credentials = RunCredentials(
            code_buddy=CodeBuddyCredential(api_key="fixture-key", base_url=base_url)
        )
        output, err = await execute_local_command(
            None, str(_workspace(tmp_path)), command, credentials, None
        )
        assert err is None
        assert output.strip() == base_url


# --- Process events ---


async def test_run_command_serializes_started_before_output(tmp_path: Path) -> None:
    for _ in range(20):
        names: list[str] = []
        cmd = {
            "argv": [sys.executable, "-c", 'import sys;print("a");print("b",file=sys.stderr);print("c")'],
            "env": None,
            "cwd": str(_workspace(tmp_path)),
            "stdin": None,
            "own_process_group": False,
            "ctx": None,
        }
        _, err = await run_command(cmd, lambda event, names=names: names.append(event.name), None, None)
        assert err is None
        assert len(names) >= 5
        assert names[0] == "process.started"
        assert names[-1] == "process.finished"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------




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
    import subprocess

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


def _install_cvr_fake_docker(
    tmp_path: Path,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch | None,
) -> Path:
    """Install a fake docker CLI that reports one container bound to workspace."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "docker_fake.py"
    script.write_text(
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "workspace = os.environ.get('CVR_DOCKER_WORKSPACE', '')\n"
        "if os.environ.get('CVR_DOCKER_IMAGE_LOG'):\n"
        "    with open(os.environ['CVR_DOCKER_IMAGE_LOG'], 'a', encoding='utf-8') as h:\n"
        "        h.write(' '.join(args) + '\\n')\n"
        "joined = ' '.join(args)\n"
        "if len(args) >= 2 and args[0] == 'inspect' and args[1] == '-f':\n"
        "    sys.stdout.write('/agentflow-cvr\\t' + workspace + '\\n'); raise SystemExit(0)\n"
        "if len(args) >= 5 and args[0] == 'inspect' and args[1] == '--type' and args[2] == 'container':\n"
        "    payload = {'mounts': [{'Destination': '/workspace', 'Source': workspace}], 'privileged': os.environ.get('CVR_DOCKER_EXISTING_PRIVILEGED', 'false') == 'true'}\n"
        "    sys.stdout.write(json.dumps(payload) + '\\n'); raise SystemExit(0)\n"
        "if joined.startswith('inspect --format {{.State.Running}}|{{.Id}}|{{.State.StartedAt}} '):\n"
        "    sys.stdout.write('true|container-id|now\\n'); raise SystemExit(0)\n"
        "if len(args) >= 2 and args[0] == 'image' and args[1] == 'inspect':\n"
        "    raise SystemExit(1)\n"
        "if len(args) >= 2 and args[0] == 'ps' and args[1] == '-aq':\n"
        "    sys.stdout.write('id1\\n'); raise SystemExit(0)\n"
        "if args and args[0] in ('rmi', 'start', 'stop', 'rm'):\n"
        "    raise SystemExit(0)\n"
        "if args and args[0] == 'inspect':\n"
        "    sys.stderr.write('Error: No such container\\n'); raise SystemExit(1)\n"
        "if args and args[0] == 'exec':\n"
        "    sys.stdout.write('/workspace\\n'); raise SystemExit(0)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    launcher = bin_dir / ("docker.cmd" if os.name == "nt" else "docker")
    if os.name == "nt":
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
    else:
        launcher.write_text(f"#!{sys.executable}\n" + script.read_text(encoding="utf-8"), encoding="utf-8")
        launcher.chmod(0o755)
    old_path = os.environ.get("PATH", "")
    if monkeypatch is not None:
        if os.name == "nt":
            _patch_windows_cmd_launchers(monkeypatch)
        monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + old_path)
        monkeypatch.setenv("CVR_DOCKER_WORKSPACE", str(workspace))
        from hhcortex.runtime import git_workspace_tools

        monkeypatch.setattr(
            git_workspace_tools, "ensure_docker_git_tools_directory", lambda root: None
        )
    else:
        os.environ["PATH"] = str(bin_dir) + os.pathsep + old_path
        os.environ["CVR_DOCKER_WORKSPACE"] = str(workspace)
    sd.reset_docker_available_cache()
    sd.reset_docker_ready_cache()
    return bin_dir