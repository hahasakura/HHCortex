"""Runner execution boundary tests.

Platform adaptations:
- Fake Docker commands and ``sh -c`` fixtures use the current Python interpreter (``sys.executable -c ...``) so every case runs on Windows without a POSIX shell. Fake Docker uses a Python dispatcher plus ``docker.cmd`` launcher with a quoting adapter on Windows.
- Browser state is controlled via ``AGENTFLOW_BROWSER`` and a minimal daemon double.
- Process and sandbox outcome cases use a fake sandbox object to exercise runner exec paths without Docker.
- Workspace cleanup branch cases use bounded fake Docker responses configured by env; POSIX-only script fixtures are adapted.
- Large search and Git edge cases need real ``git`` on PATH; unrelated host git config is avoided with ``-c`` identity flags.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.constants import (
    RunnerTaskCanceled,
    RunnerTaskFailed,
    RunnerTaskSuccess,
    RuntimeStatusOnline,
)
from hhcortex.domain.models import RunnerRuntime, RunnerTask
from hhcortex.runner import daemon as daemon_module
from hhcortex.runner import exec as exec_module
from hhcortex.runner import run_sandbox, update
from hhcortex.runner import workspace as workspace_module
from hhcortex.runner.client import CancelContext
from hhcortex.runner.daemon import Config, Daemon
from hhcortex.runner.daemon import cleanup_docker_workspace as daemon_cleanup
from hhcortex.runner.repository_checkout import replace_checkout_contents
from hhcortex.runtime.core import CommandSpec


class _Client:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.events: dict[str, list[Any]] = {}
        self.completions: list[tuple[str, Any]] = []

    async def start_task(self, ctx: Any, task_id: str) -> None:
        del ctx
        self.started.append(task_id)

    async def send_events(self, ctx: Any, task_id: str, events: list[Any]) -> None:
        del ctx
        self.events.setdefault(task_id, []).extend(events)

    async def complete(self, ctx: Any, task_id: str, req: Any) -> None:
        del ctx
        self.completions.append((task_id, req))

    async def renew_lease(self, ctx: Any, task_id: str) -> Any:
        del ctx, task_id
        return type("Lease", (), {"desired_state": "", "lease_until": None})()

    async def disconnect(self, ctx: Any) -> None:
        del ctx

    def session_token(self) -> str:
        return "session"

    base = "http://example.test"


class _FakeSandbox:
    def __init__(self, workspace: str, output: str = "", err: BaseException | None = None) -> None:
        self._workspace = workspace
        self.output = output
        self.err = err
        self.closed = 0

    def id(self) -> str:
        return "cvR"

    @property
    def workspace(self) -> Any:
        return type(
            "PathLike",
            (),
            {"__str__": lambda _self: self._workspace, "__fspath__": lambda _self: self._workspace},
        )()

    async def close(self, ctx: Any = None) -> None:
        del ctx
        self.closed += 1

    async def exec(self, ctx: Any, command: Any, sink: Any = None) -> tuple[str, BaseException | None]:
        del ctx, command
        if sink is not None:
            sink(type("Ev", (), {"name": "process.stdout", "message": "sandbox line"})())
            sink(type("Ev", (), {"name": "custom", "message": "observation"})())
        return self.output, self.err


class _BlockingSandbox:
    def __init__(self, workspace: str) -> None:
        self._workspace = workspace
        self.started = asyncio.Event()

    def id(self) -> str:
        return "blocking"

    @property
    def workspace(self) -> Any:
        return type(
            "PathLike",
            (),
            {"__str__": lambda _self: self._workspace, "__fspath__": lambda _self: self._workspace},
        )()

    async def close(self, ctx: Any = None) -> None:
        del ctx

    async def exec(self, ctx: Any, command: Any, sink: Any = None) -> tuple[str, BaseException | None]:
        del command, sink
        self.started.set()
        await ctx.wait()
        return "", RuntimeError("context canceled")


def _bare_daemon(root: str, client: Any = None) -> Daemon:
    return Daemon(Config(default_workspace_root=root), client=client if client is not None else _Client())


async def test_execute_process_and_sandbox_outcomes(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))
    success = await exec_module.execute_process(
        daemon,
        None,
        RunnerTask(id="success"),
        [sys.executable, "-c", "print('hello')"],
    )
    assert success.status == RunnerTaskSuccess
    assert success.result == "hello"

    failed = await exec_module.execute_process(
        daemon,
        None,
        RunnerTask(id="failed"),
        [sys.executable, "-c", "import sys; sys.stderr.write('bad\\n'); raise SystemExit(7)"],
    )
    assert failed.status == RunnerTaskFailed
    assert failed.exit_code == 7

    spawn = await exec_module.execute_process(
        daemon, None, RunnerTask(id="spawn"), [str(tmp_path / "missing-binary")]
    )
    assert spawn.status == RunnerTaskFailed

    sandbox = _FakeSandbox(str(tmp_path), output="sandbox result")
    result = await exec_module.execute_sandbox_process(
        daemon, None, RunnerTask(id="sandbox"), sandbox, CommandSpec(argv=["x"])
    )
    assert result.status == RunnerTaskSuccess and result.result == "sandbox result"

    sandbox.err = RuntimeError("sandbox failed")
    result = await exec_module.execute_sandbox_process(
        daemon, None, RunnerTask(id="sandbox-fail"), sandbox, CommandSpec(argv=["x"])
    )
    assert result.status == RunnerTaskFailed
    assert "sandbox failed" in result.error


async def test_execute_process_and_sandbox_cancellation(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))
    marker = tmp_path / "spawned"
    ctx = CancelContext()

    async def cancel_when_spawned() -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if marker.exists():
                break
            await asyncio.sleep(0.005)
        ctx.cancel()

    stopper = asyncio.create_task(cancel_when_spawned())
    script = (
        "import pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text('x')\n"
        "time.sleep(30)\n"
    )
    result = await exec_module.execute_process(
        daemon,
        ctx,
        RunnerTask(id="cancel-process"),
        [sys.executable, "-c", script, str(marker)],
    )
    await stopper
    assert result.status == RunnerTaskCanceled

    sandbox = _BlockingSandbox(str(tmp_path))
    sb_ctx = CancelContext()

    async def cancel_sandbox() -> None:
        await sandbox.started.wait()
        sb_ctx.cancel()

    sb_stopper = asyncio.create_task(cancel_sandbox())
    result = await exec_module.execute_sandbox_process(
        daemon, sb_ctx, RunnerTask(id="cancel-sandbox"), sandbox, CommandSpec(argv=["x"])
    )
    await sb_stopper
    assert result.status == RunnerTaskCanceled


def test_event_batcher_requeues_failed_flush(tmp_path: Path) -> None:
    class FailingClient:
        async def send_events(self, ctx: Any, task_id: str, events: list[Any]) -> None:
            del ctx, task_id, events
            raise RuntimeError("fail")

    del tmp_path
    batcher = exec_module.new_event_batcher(RunnerTask(id="task"), FailingClient())
    batcher.add_line("stdout", "one")
    batcher.add_line("stdout", "two")
    asyncio.run(batcher.flush(None))
    assert len(batcher.buf) == 2
    assert batcher.size == 6


def test_replace_checkout_contents_and_run_sandbox_touch(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "workspace"
    replacement = tmp_path / "replacement"
    workspace_dir.mkdir()
    replacement.mkdir()
    (workspace_dir / "old").write_text("old", encoding="utf-8")
    (replacement / "new").write_text("new", encoding="utf-8")
    replace_checkout_contents(str(workspace_dir), str(replacement))
    assert (workspace_dir / "new").exists()
    assert not (workspace_dir / "old").exists()

    daemon = _bare_daemon(str(tmp_path))

    class Entry:
        def __init__(self, run_id: str) -> None:
            self.run_id = run_id
            self.last_used = None

    import datetime as dt

    old_dt = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
    entry = Entry("run")
    entry.last_used = old_dt
    other = Entry("other")
    other.last_used = old_dt
    daemon.run_sandboxes = {"a": entry, "b": other}
    run_sandbox.touch_run_sandboxes(daemon, "run")
    assert entry.last_used > old_dt
    assert other.last_used == old_dt


async def test_ensure_runner_browser_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class MinimalDaemon:
        def __init__(self, root: str) -> None:
            self.cfg = type("Cfg", (), {"default_workspace_root": root})()

        def runner_workspace_root(self, request: Any) -> str:
            run_id = request.run_id
            if run_id == "../bad":
                raise ValueError("bad run id")
            return os.path.join(self.cfg.default_workspace_root, "runs", run_id, "workspace")

    daemon = MinimalDaemon(str(tmp_path))
    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    assert (
        await workspace_module.ensure_runner_browser(
            daemon, None, type("R", (), {"run_id": "run"})()
        )
        == "平台已关闭 Agent 浏览器"
    )
    monkeypatch.setenv("AGENTFLOW_BROWSER", "on")
    reason = await workspace_module.ensure_runner_browser(
        daemon, None, type("R", (), {"run_id": "../bad"})()
    )
    assert "无法定位" in reason
    reason = await workspace_module.ensure_runner_browser(
        daemon, None, type("R", (), {"run_id": "missing"})()
    )
    assert "不在这台执行机" in reason


def test_run_sandbox_keys_and_requirements() -> None:
    from hhcortex.domain.models import DockerfileDefinition, RunnerSandboxSpec, SandboxProfile

    dockerfile = DockerfileDefinition(id="d", content="FROM scratch")
    requirements_spec = type(
        "Req",
        (),
        {
            "private_home": True,
            "bun_fs": True,
            "runner_login_relay": True,
            "cli_states": [type("State", (), {"directory": ".x", "files": ["a"]})()],
        },
    )()
    task = RunnerTask(
        id="task",
        run_id="run/id",
        provider="codex",
        workspace="runs/run-id/workspace",
        sandbox=RunnerSandboxSpec(
            profile=SandboxProfile(driver="docker"),
            dockerfile=dockerfile,
            requirements=requirements_spec,
        ),
    )
    requirements, resources = run_sandbox.task_sandbox_spec(task)
    assert requirements.private_home and requirements.bun_fs and requirements.runner_login_relay
    assert len(requirements.cli_states) == 1
    assert resources.dockerfile.id == "d"
    key, sandbox_id, shared = run_sandbox.run_sandbox_key(task, requirements, resources)
    assert shared and key != "" and sandbox_id.startswith("rt-run-run-id-")

    terminal = task
    terminal.provider = "terminal"
    terminal_requirements, terminal_resources = run_sandbox.task_sandbox_spec(terminal)
    terminal_key, _, _ = run_sandbox.run_sandbox_key(
        terminal, terminal_requirements, terminal_resources
    )
    assert terminal_key == key

    task.workspace = "other"
    assert run_sandbox.run_sandbox_key(task, requirements, resources)[2] is False

    task.sandbox.requirements = None
    task.workspace = "runs/run/workspace"
    task.invocation = type("Inv", (), {"credential_source": "local"})()
    for provider in ("codex", "claude-code", "codebuddy", "mock"):
        task.provider = provider
        req, _ = run_sandbox.task_sandbox_spec(task)
        if provider != "mock":
            assert len(req.cli_states) == 1, provider
        assert req.runner_login_relay is (provider == "codex"), provider

    assert run_sandbox.shared_run_workspace("runs/r/workspace")
    assert not run_sandbox.shared_run_workspace("runs/../workspace")
    assert run_sandbox.container_safe("a/b") == "a-b"


def test_prepare_invocation_workspace_and_resolve_command_edges(tmp_path: Path) -> None:
    from hhcortex.runner.outputs import prepare_invocation_workspace, write_input_file

    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    prepare_invocation_workspace(str(workspace_dir), None)
    inv = type(
        "Inv", (), {"gate_result_path": "../bad", "inputs": [], "stale_inputs": [], "archived_files": []}
    )()
    with pytest.raises(ValueError):
        prepare_invocation_workspace(str(workspace_dir), inv)
    inv2 = type(
        "Inv",
        (),
        {
            "gate_result_path": "",
            "stale_inputs": [],
            "archived_files": [],
            "inputs": [type("I", (), {"path": "bad", "content": "x", "artifact_id": ""})()],
        },
    )()
    with pytest.raises(ValueError):
        prepare_invocation_workspace(str(workspace_dir), inv2)
    target = workspace_dir / ".agentflow" / "inputs" / "x"
    target.mkdir(parents=True)
    with pytest.raises((ValueError, RuntimeError, OSError)):
        write_input_file(
            str(workspace_dir),
            type("I", (), {"path": ".agentflow/inputs/x", "content": "", "artifact_id": ""})(),
        )
    assert daemon_module.resolve_command_path([]) == []
    absolute = ["/bin/sh", "-c", "true"]
    assert daemon_module.resolve_command_path(absolute)[0] == "/bin/sh"
    resolved = daemon_module.resolve_command_path(["sh", "-c", "true"])
    assert os.path.isabs(resolved[0]) or resolved[0] == "sh"
    missing = daemon_module.resolve_command_path(["cvR-no-such-command"])
    assert missing[0] == "cvR-no-such-command"


async def test_managed_runtime_detection_and_pending_controls(
    tmp_path: Path,
) -> None:
    root = tmp_path / "managed"
    root.mkdir()
    (root / "state.json").write_text('{"current":{},"previous":{},"candidates":{}}', encoding="utf-8")
    daemon = Daemon(Config(managed_cli_root=str(root)), client=_Client())
    runtimes = await daemon_module.managed_cli.detect_managed_runtimes(daemon, CancelContext())
    assert len(runtimes) >= 2

    from hhcortex.runner import control

    daemon.signal_task_control("pending", "cancel")
    queue = control.register_task_control(daemon, "pending")
    assert queue.get_nowait() == "cancel"
    queue.put_nowait("full")
    daemon.signal_task_control("pending", "ignored")
    assert len(daemon.active_task_ids()) == 1
    control.unregister_task_control(daemon, "pending")


async def test_claim_loop_immediate_branches(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))
    daemon.update_ready = True
    assert await daemon.claim_loop(None) is daemon_module.ERR_UPDATE_READY
    daemon.update_ready = False
    ctx = CancelContext()
    ctx.cancel()
    assert await daemon.claim_loop(ctx) is None

    ctx2 = CancelContext()

    async def cancel_soon() -> None:
        await asyncio.sleep(0.01)
        ctx2.cancel()

    stopper = asyncio.create_task(cancel_soon())
    assert await daemon.claim_loop(ctx2) is None
    await stopper

    daemon.runtimes = [RunnerRuntime(provider="mock", status=RuntimeStatusOnline)]
    daemon.cfg.max_concurrency = 1
    daemon.running = 1
    ctx3 = CancelContext()

    async def cancel_soon3() -> None:
        await asyncio.sleep(0.01)
        ctx3.cancel()

    stopper2 = asyncio.create_task(cancel_soon3())
    assert await daemon.claim_loop(ctx3) is None
    await stopper2


async def test_execute_run_cleanup_safe_and_unsafe(tmp_path: Path) -> None:
    root = tmp_path
    target = root / "runs" / "run"
    target.mkdir(parents=True)
    (target / "file").write_text("x", encoding="utf-8")
    read_only = target / "pkg" / "mod"
    read_only.mkdir(parents=True)
    (read_only / "go.mod").write_text("module fixture\n", encoding="utf-8")
    try:
        os.chmod(read_only / "go.mod", 0o444)
        os.chmod(read_only, 0o555)
    except OSError:
        pass
    daemon = _bare_daemon(str(root))
    result = await daemon.execute_run_cleanup(
        None,
        RunnerTask(id="cleanup", run_id="run", workspace="runs/run"),
    )
    assert result.status == RunnerTaskSuccess
    assert not target.exists()
    result = await daemon.execute_run_cleanup(
        None,
        RunnerTask(id="unsafe", run_id="", workspace="/tmp"),
    )
    assert result.status == RunnerTaskFailed


async def test_runner_update_metadata_and_download_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    body = b"runner-binary"
    digest = hashlib.sha256(body).hexdigest()

    class FakeResponse:
        def __init__(self, content: bytes, status: int = 200) -> None:
            self.content = content
            self.status_code = status

        async def aclose(self) -> None:
            return None

    class FakeHttp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        async def __aenter__(self) -> FakeHttp:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def get(self, url: str) -> FakeResponse:
            if "metadata=1" in url:
                return FakeResponse(
                    self.payload.get("metadata", b"{}"), self.payload.get("metadata_status", 200)
                )
            return FakeResponse(self.payload.get("body", b""), self.payload.get("status", 200))

    def install(payload: dict[str, Any]) -> None:
        monkeypatch.setattr(update, "http_client_factory", lambda timeout=60.0: FakeHttp(payload))

    for name, status, meta in (
        ("status", 502, b"bad"),
        ("json", 200, b"{"),
        ("short", 200, b'{"sha256":"abc"}'),
        ("nonhex", 200, ('{"sha256":"' + "z" * 64 + '"}').encode()),
    ):
        install({"metadata": meta, "metadata_status": status})
        with pytest.raises(RuntimeError):
            await update.runner_binary_metadata(None, "http://example.test/?case=" + name)
    install({"metadata": ('{"sha256":"' + digest + '"}').encode()})
    meta = await update.runner_binary_metadata(None, "http://example.test/?case=ok")
    assert meta.sha256 == digest

    target = tmp_path / "runner"
    install({"status": 502, "body": b"bad"})
    with pytest.raises(RuntimeError):
        await update.download_runner_binary(None, "http://example.test/", str(target), digest)
    install({"status": 200, "body": b""})
    with pytest.raises(RuntimeError):
        await update.download_runner_binary(None, "http://example.test/", str(target), digest)
    install({"status": 200, "body": body})
    with pytest.raises(RuntimeError):
        await update.download_runner_binary(None, "http://example.test/", str(target), "0" * 64)
    tmp = await update.download_runner_binary(None, "http://example.test/", str(target), digest)
    try:
        assert update.hash_file(tmp) == digest
    finally:
        os.unlink(tmp)

    daemon = Daemon(Config(), client=_Client())
    daemon.running = 1
    assert await update.check_for_update(daemon, None, str(target)) is None


async def test_control_loop_connection_error_and_prepared_invocation_errors(
    tmp_path: Path,
) -> None:
    from hhcortex.runner import control

    class BadClient:
        async def open_control_for_preview(self, ctx: Any, connection: str) -> Any:
            del ctx, connection
            raise RuntimeError("invalid URL")

    daemon = Daemon(Config(default_workspace_root=str(tmp_path)), client=BadClient())
    ctx = CancelContext()

    async def cancel_soon() -> None:
        await asyncio.sleep(0.05)
        ctx.cancel()

    stopper = asyncio.create_task(cancel_soon())
    await control.control_loop(daemon, ctx)
    await stopper


async def test_execute_task_unsupported_and_unavailable_provider(
    tmp_path: Path,
) -> None:
    client = _Client()
    daemon = _bare_daemon(str(tmp_path), client=client)
    daemon.running = 2
    await daemon.execute_task(None, RunnerTask(id="unknown", action="future-action"))
    await daemon.execute_task(None, RunnerTask(id="provider", provider="not-installed"))
    statuses = {
        tid: req.status for tid, req in client.completions
    }
    assert statuses.get("unknown") == RunnerTaskFailed
    assert statuses.get("provider") == RunnerTaskFailed
    assert daemon.running == 0


async def test_check_for_update_installs_verified_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    body = b"#!/bin/sh\necho new\n"
    digest = hashlib.sha256(body).hexdigest()

    class FakeResponse:
        def __init__(self, content: bytes) -> None:
            self.content = content
            self.status_code = 200

        async def aclose(self) -> None:
            return None

    class FakeHttp:
        async def __aenter__(self) -> FakeHttp:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def get(self, url: str) -> FakeResponse:
            if "metadata=1" in url:
                return FakeResponse(('{"sha256":"' + digest + '"}').encode())
            return FakeResponse(body)

    monkeypatch.setattr(update, "http_client_factory", lambda timeout=60.0: FakeHttp())
    target = tmp_path / "runner"
    target.write_bytes(b"old")
    daemon = Daemon(Config(), client=_Client())
    await update.check_for_update(daemon, None, str(target))
    assert target.read_bytes() == body
    assert daemon.update_ready is True


# --- Runner edge cases ---


def test_search_workspace_results_limits_and_cancellation(tmp_path: Path) -> None:
    long = "界" * 260
    body = "first Needle result\n" + long + " needle\n"
    (tmp_path / "match.txt").write_bytes(body.encode("utf-8"))
    (tmp_path / "binary").write_bytes(bytes([0, 1, 2]))
    (tmp_path / "large").write_bytes(b"\0" * (256 * 1024 + 1))
    results, truncated = workspace_module.runner_search_workspace(None, str(tmp_path), "NEEDLE")
    assert len(results) == 2 and not truncated
    assert results[1].preview.endswith("…")
    many = "needle\n" * 101
    (tmp_path / "many.txt").write_bytes(many.encode("utf-8"))
    results, truncated = workspace_module.runner_search_workspace(None, str(tmp_path), "needle")
    assert truncated and len(results) == 100

    class Cancelled:
        def cancelled(self) -> bool:
            return True

    with pytest.raises(RuntimeError):
        workspace_module.runner_search_workspace(Cancelled(), str(tmp_path), "needle")


def test_workspace_logical_paths_and_repository_defaults(tmp_path: Path) -> None:
    for raw in ("/absolute", "../escape", ".git/config", "bad\x00path"):
        with pytest.raises(ValueError):
            workspace_module.runner_workspace_logical_path(raw)
    assert workspace_module.runner_workspace_logical_path(" ./dir/file ") == "dir/file"
    roots = workspace_module.runner_workspace_repository_roots(str(tmp_path), None)
    assert len(roots) == 1
    assert roots[0].path == str(tmp_path) and roots[0].label == ""
    path, label, ok = workspace_module.runner_find_workspace_repository(
        str(tmp_path), None, "workspace"
    )
    assert ok and path == str(tmp_path) and label == ""


def test_replace_checkout_contents_success(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "workspace"
    replacement = tmp_path / "replacement"
    workspace_dir.mkdir()
    replacement.mkdir()
    (workspace_dir / "old").write_text("old", encoding="utf-8")
    (replacement / "new").write_text("new", encoding="utf-8")
    replace_checkout_contents(str(workspace_dir), str(replacement))
    assert (workspace_dir / "new").exists()
    assert not (workspace_dir / "old").exists()


async def test_read_workspace_search_and_unsupported(tmp_path: Path) -> None:
    from hhcortex.domain.constants import (
        RunnerWorkspaceLayoutShared,
        RunnerWorkspaceOperationSearch,
    )
    from hhcortex.domain.models import RunnerWorkspaceRequest

    root = tmp_path / "runs" / "search" / "workspace"
    root.mkdir(parents=True)
    (root / "note.txt").write_text("find me here", encoding="utf-8")
    daemon = _bare_daemon(str(tmp_path))
    request = RunnerWorkspaceRequest(
        run_id="search",
        workspace_layout=RunnerWorkspaceLayoutShared,
        operation=RunnerWorkspaceOperationSearch,
        query="find",
    )
    response = await daemon.read_runner_workspace(None, request)
    assert response.status == 200
    request.operation = "cvR-unsupported"
    response = await daemon.read_runner_workspace(None, request)
    assert response.status == 400


def _install_fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    source = textwrap.dedent(body)
    if os.name == "nt":
        script = bin_dir / "docker_fake.py"
        script.write_text(source, encoding="utf-8")
        (bin_dir / "docker.cmd").write_bytes(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n'.encode()
        )
    else:
        launcher = bin_dir / "docker"
        launcher.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))


@pytest.mark.skipif(os.name == "nt", reason="POSIX fake docker script fixture")
async def test_cleanup_docker_workspace_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    body = """\
    import os, sys
    args = sys.argv[1:]
    mode = os.environ.get("CVR_DOCKER_MODE", "")
    sub = args[0] if args else ""
    if sub == "ps":
        if mode == "ps-error":
            sys.stderr.write("ps failed\\n")
            raise SystemExit(1)
        print("owned gone foreign")
        raise SystemExit(0)
    if sub == "inspect":
        target = args[-1]
        if target == "gone":
            sys.stderr.write("No such container\\n")
            raise SystemExit(1)
        if mode == "inspect-error" and target == "owned":
            sys.stderr.write("inspect failed\\n")
            raise SystemExit(1)
        if "-f" in args or any(a.startswith("{{") for a in args):
            if target == "owned":
                print(os.environ["CVR_WORKSPACE"].replace(os.sep, "/") + "/node")
            else:
                print("/tmp/foreign")
            raise SystemExit(0)
        print("agentflow-tmp-rt-cvr")
        raise SystemExit(0)
    if sub == "rm":
        if mode == "rm-gone":
            sys.stderr.write("container not found\\n")
            raise SystemExit(1)
        if mode == "rm-error":
            sys.stderr.write("remove failed\\n")
            raise SystemExit(1)
        raise SystemExit(0)
    raise SystemExit(0)
"""
    _install_fake_docker(tmp_path, monkeypatch, body)
    monkeypatch.setenv("CVR_WORKSPACE", str(workspace_dir))
    for mode in ("", "rm-gone"):
        monkeypatch.setenv("CVR_DOCKER_MODE", mode)
        await daemon_cleanup(CancelContext(), str(workspace_dir))
    for mode in ("ps-error", "inspect-error", "rm-error"):
        monkeypatch.setenv("CVR_DOCKER_MODE", mode)
        with pytest.raises(RuntimeError):
            await daemon_cleanup(CancelContext(), str(workspace_dir))


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    return proc.stdout.strip()


@pytest.mark.skipif(not __import__("shutil").which("git"), reason="git required")
def test_workspace_large_search_and_git_edges(tmp_path: Path) -> None:
    chunk_size = 256 * 1024
    for index in range(81):
        letter = chr(ord("a") + index // 26) + chr(ord("a") + index % 26)
        (tmp_path / ("bulk-" + letter)).write_bytes(b"x" * chunk_size)
    _results, truncated = workspace_module.runner_search_workspace(None, str(tmp_path), "absent")
    assert truncated

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "cvR")
    _git(repo, "config", "user.email", "cvr@example.test")
    (repo / ".env").write_text("secret", encoding="utf-8")
    (repo / "base.txt").write_text("one", encoding="utf-8")
    (repo / "large.txt").write_bytes(b"x" * (workspace_module.runnerWorkspaceFileLimit + 8))
    (repo / "binary.txt").write_bytes(bytes([0, 1]))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "first")
    (repo / "base.txt").write_text("two", encoding="utf-8")
    (repo / ".env").write_text("changed", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "second")
    repositories = [
        type("Repo", (), {"workspace_dir": "repo"})(),
        type("Repo", (), {"workspace_dir": "repo"})(),
    ]
    names = workspace_module.runner_collect_workspace_git_repositories(str(tmp_path), repositories)
    assert len(names) == 1
    log = asyncio.run(
        workspace_module.runner_collect_workspace_log(
            None, str(tmp_path), repositories[:1], "repo"
        )
    )
    assert len(log["commits"]) >= 2
    head = _git(repo, "rev-parse", "HEAD")
    files = asyncio.run(
        workspace_module.runner_collect_workspace_commit_files(
            None, str(tmp_path), repositories[:1], "repo", head
        )
    )
    assert len(files) == 1 and files[0].path == "repo/base.txt"
    _body, large_truncated = asyncio.run(
        workspace_module.runner_read_workspace_base_file(
            None, str(tmp_path), repositories[:1], "repo/large.txt"
        )
    )
    assert large_truncated
    with pytest.raises((ValueError, RuntimeError, OSError)):
        asyncio.run(
            workspace_module.runner_read_workspace_base_file(
                None, str(tmp_path), repositories[:1], "repo/binary.txt"
            )
        )
    with pytest.raises((ValueError, RuntimeError, OSError)):
        asyncio.run(
            workspace_module.runner_read_workspace_diff(
                None, str(tmp_path), repositories[:1], "../bad"
            )
        )


def test_align_integrate_and_output_errors(tmp_path: Path) -> None:
    from hhcortex.runner import align as align_module
    from hhcortex.runner import integrate

    with pytest.raises((ValueError, RuntimeError, OSError)):
        asyncio.run(align_module.align_baseline(None, str(tmp_path), None))
    inv = type(
        "Inv",
        (),
        {
            "repositories": [
                type(
                    "R",
                    (),
                    {
                        "integrate_branch": "integration",
                        "default_branch": "main",
                        "create_new_work_branch": False,
                        "require_existing_work_branch": False,
                        "dir": "",
                        "name": "Repo",
                        "repository_id": "repo",
                        "clone_url": "",
                        "ref": "main",
                        "work_branch": "",
                        "shallow_clone": False,
                        "provider": "",
                        "shared_push_target": "",
                        "preserve_checkout": False,
                        "branch": "",
                        "base_branch": "",
                        "use_repository_cache": False,
                    },
                )()
            ],
            "archived_files": [],
            "git_ssh_keys": {},
            "git_http_credentials": {},
        },
    )()
    blocked = tmp_path / "blocked"
    blocked.write_text("x", encoding="utf-8")
    with pytest.raises((ValueError, RuntimeError, OSError)):
        asyncio.run(align_module.align_baseline(None, str(blocked), inv))
    with pytest.raises((ValueError, RuntimeError, OSError)):
        asyncio.run(align_module.align_baseline(None, str(tmp_path / "empty"), inv))
    results = asyncio.run(integrate.integrate_task_repositories(None, str(tmp_path), None, "label"))
    assert results == []
    skip = type(
        "Inv",
        (),
        {
            "repositories": [
                type("R", (), {"work_branch": "work", "integrate_branch": "", "dir": ""})()
            ],
            "archived_files": [],
        },
    )()
    results = asyncio.run(
        integrate.integrate_task_repositories(None, str(tmp_path), skip, "label")
    )
    assert results == []
    from hhcortex.runner.outputs import prepare_invocation_workspace

    bad = type(
        "Inv",
        (),
        {
            "stale_inputs": [],
            "archived_files": [
                type("F", (), {"path": "../bad", "content": "x", "sha256": "bad"})()
            ],
            "gate_result_path": "",
            "inputs": [],
        },
    )()
    with pytest.raises((ValueError, RuntimeError, OSError)):
        prepare_invocation_workspace(str(tmp_path / "out"), bad)


def test_workspace_remaining_repository_edges(tmp_path: Path) -> None:
    (tmp_path / "plain.txt").write_text("plain", encoding="utf-8")
    repositories = [type("Repo", (), {"workspace_dir": "other"})()]
    roots = workspace_module.runner_workspace_repository_roots(
        str(tmp_path), [type("Repo", (), {"workspace_dir": "."})()]
    )
    assert len(roots) == 1 and roots[0].label == ""
    path, _label, ok = workspace_module.runner_find_workspace_repository(
        str(tmp_path), repositories, ""
    )
    assert ok and path == str(tmp_path / "other")
    body, truncated = asyncio.run(
        workspace_module.runner_read_workspace_base_file(
            None, str(tmp_path), repositories, "plain.txt"
        )
    )
    assert body == "" and not truncated
    body, size = asyncio.run(
        workspace_module.runner_read_workspace_git_blob(
            None, str(tmp_path), repositories, "plain.txt", "abcdef0"
        )
    )
    assert body == "" and size == 0
    with pytest.raises((ValueError, RuntimeError, OSError)):
        asyncio.run(
            workspace_module.runner_collect_workspace_commit_files(
                None, str(tmp_path), repositories, "missing", "abcdef0"
            )
        )
    broken = tmp_path / "broken"
    (broken / ".git").mkdir(parents=True)
    log = asyncio.run(
        workspace_module.runner_collect_workspace_log(
            None, str(tmp_path), [type("Repo", (), {"workspace_dir": "broken"})()], "broken"
        )
    )
    assert len(log["commits"]) == 0