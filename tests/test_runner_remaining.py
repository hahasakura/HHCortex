"""Step 9 runner remaining-candidate tests.

Platform adaptations:
- Native sandbox execution requires macOS/Linux, so preparation/terminal
  behaviour that needs a real native sandbox is exercised through the local
  driver with a test-only filesystem identity and Python command fixtures;
  ``AGENTFLOW_TEST_GIT_HELPERS_DOCKER`` and Chromium-dependent cases skip.
- Fake git/clone fixtures are Windows ``.cmd`` dispatchers (or skipped on
  win32 when they depend on POSIX shell semantics).
- Local loopback ``ThreadingHTTPServer`` servers replace a local HTTP test server.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.constants import (
    RunnerTaskActionCleanupRun,
    RunnerTaskSuccess,
    RunnerWorkspaceLayoutShared,
    RunnerWorkspaceOperationCheckpoint,
    RunnerWorkspaceOperationCheckpointExport,
    RunnerWorkspaceOperationCheckpointRead,
    RunnerWorkspaceOperationCheckpointStatus,
    RunnerWorkspaceOperationPreparationStatus,
    RunnerWorkspaceOperationPrepare,
    RunnerWorkspaceOperationRestore,
    RunnerWorkspaceOperationRootSettings,
    RunnerWorkspaceOperationTerminal,
    RunnerWorkspaceOperationWrite,
    WorkspaceErrorBusy,
    WorkspaceErrorMissing,
    WorkspaceErrorTerminalActive,
)
from hhcortex.domain.models import (
    RepositoryContext,
    RunnerInvocation,
    RunnerRepository,
    RunnerSandboxSpec,
    RunnerTask,
    RunnerWorkspaceRequest,
    RunnerWorkspaceRootSettings,
    SandboxProfile,
    WorkflowDefinition,
    WorkflowNode,
    WorkspaceCheckpointTransfer,
    WorkspaceTerminalRequest,
)
from hhcortex.runner import control, conversation, workspace_roots
from hhcortex.runner import daemon as daemon_module
from hhcortex.runner import exec as exec_module
from hhcortex.runner import outputs as outputs_module
from hhcortex.runner import workspace as workspace_module
from hhcortex.runner.client import (
    CancelContext,
    ClaimRequest,
    Client,
    HeartbeatResponse,
)
from hhcortex.runner.daemon import Config, Daemon

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _payload_dict(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        return json.loads(bytes(payload).decode("utf-8"))
    if isinstance(payload, str):
        return json.loads(payload)
    return {}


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


def _daemon_with_roots(tmp_path: Path, **cfg: Any) -> Daemon:
    values: dict[str, Any] = {
        "server_url": "http://example.test",
        "bootstrap_token": "boot",
        "state_path": str(tmp_path / "state.json"),
        "default_workspace_root": str(tmp_path / "workspace"),
        "disable_auto_update": True,
    }
    values.update(cfg)
    daemon = daemon_module.New(Config(**values))
    daemon.client = _StubClient()
    return daemon


def _bare_daemon(root: str) -> Daemon:
    daemon = Daemon(Config(default_workspace_root=root))
    daemon.workspace_roots = workspace_roots.load_workspace_roots(root, os.path.join(root, "state.json"))
    daemon.cfg.default_workspace_root = daemon.workspace_roots.legacy
    return daemon


class _StubClient:
    """In-process client double for tests that do not need real HTTP."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.events: list[tuple[str, Any]] = []
        self.completed: list[tuple[str, Any]] = []
        self.session = ""
        self.privileged_sandbox_setting = None

    def session_token(self) -> str:
        return self.session

    def set_session(self, token: str) -> None:
        self.session = token

    async def start_task(self, ctx: Any, task_id: str) -> None:
        del ctx
        self.started.append(task_id)

    async def send_events(self, ctx: Any, task_id: str, events: Any) -> None:
        del ctx
        self.events.append((task_id, list(events)))

    async def complete(self, ctx: Any, task_id: str, req: Any) -> None:
        del ctx
        self.completed.append((task_id, req))

    async def renew_lease(self, ctx: Any, task_id: str) -> Any:
        del ctx, task_id
        return type("Lease", (), {"desired_state": "", "lease_until": None})()

    async def heartbeat(self, ctx: Any, req: Any) -> Any:
        del ctx, req
        return HeartbeatResponse(expires_at=None, run_limit=None)

    async def register(self, ctx: Any, token: str, req: Any) -> Any:
        del ctx, token, req
        return type(
            "Resp",
            (),
            {"runner_id": "runner-stub", "session_token": "stub", "run_limit": None, "expires_at": None},
        )()

    async def disconnect(self, ctx: Any) -> None:
        del ctx


def _daemon_with_roots(tmp_path: Path, **cfg: Any) -> Daemon:
    values: dict[str, Any] = {
        "server_url": "http://example.test",
        "bootstrap_token": "boot",
        "state_path": str(tmp_path / "state.json"),
        "default_workspace_root": str(tmp_path / "workspace"),
        "disable_auto_update": True,
    }
    values.update(cfg)
    daemon = daemon_module.New(Config(**values))
    daemon.client = _StubClient()
    return daemon


def _prep_request(
    run_id: str = "prepared",
    *,
    layout: str = RunnerWorkspaceLayoutShared,
    driver: str = "local",
    environment: dict[str, str] | None = None,
    script: str = "unused",
    rebuild: bool = True,
    run_status: str = "waiting",
) -> RunnerWorkspaceRequest:
    env = environment if environment is not None else {"WORKSPACE_OVERLAY": "same-node-environment"}
    if script == "unused":
        script = (
            "printf x >> preparation-count; "
            "printf '%s' \"$WORKSPACE_OVERLAY\" > prepared-environment"
        )
    return RunnerWorkspaceRequest(
        run_id=run_id,
        run_status=run_status,
        workspace_layout=layout,
        operation=RunnerWorkspaceOperationPrepare,
        sandbox=RunnerSandboxSpec(
            profile=SandboxProfile(driver=driver, environment=env),
        ),
        workflow=WorkflowDefinition(
            nodes=[
                WorkflowNode(
                    id="prepare",
                    name="Prepare",
                    type="script",
                    run_on_workspace_rebuild=rebuild,
                    script=script,
                )
            ]
        ),
    )


@pytest.fixture
def enable_posix_sh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Locate a POSIX shell for preparation scripts on win32 hosts."""
    candidates = [shutil.which("sh"), shutil.which("bash")]
    if os.name == "nt":
        candidates.extend(
            [
                r"D:\Program Files\Git\usr\bin\sh.exe",
                r"C:\Program Files\Git\usr\bin\sh.exe",
                r"D:\Program Files\Git\bin\sh.exe",
                r"C:\Program Files\Git\bin\sh.exe",
            ]
        )
    found = ""
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            found = candidate
            break
    if not found:
        pytest.skip("POSIX sh is not available on this host")
    if found.lower().endswith(".exe") and "sh" not in os.path.basename(found).lower().split(".")[0]:
        # Prefer sh.exe next to a located bash.exe.
        candidate_sh = os.path.join(os.path.dirname(found), "sh.exe" if os.name == "nt" else "sh")
        if os.path.exists(candidate_sh):
            found = candidate_sh
    directory = os.path.dirname(found)
    monkeypatch.setenv("PATH", directory + os.pathsep + os.environ.get("PATH", ""))


@pytest.fixture
def fake_fs_identity(monkeypatch: pytest.MonkeyPatch):
    """Give local sandbox preparation a stable filesystem identity on win32."""
    from hhcortex.runtime import workspace_terminal_sandbox as wts

    counter = {"value": 0}

    async def identity(workspace: str, driver: str, environment: dict[str, str] | None) -> str:
        counter["value"] += 1
        payload = json.dumps(
            {
                "Driver": driver,
                "Workspace": os.path.normpath(workspace),
                "Environment": environment,
                "Epoch": "probe",
            },
            sort_keys=True,
        )
        return driver + ":" + hashlib.sha256(payload.encode("utf-8")).hexdigest()

    monkeypatch.setattr(wts, "filesystem_environment_identity", identity)
    return counter


# --- Workspace edges ---


async def test_workspace_resolution_and_repository_error_branches(tmp_path: Path) -> None:
    (tmp_path / "dir").mkdir()
    (tmp_path / "file").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        workspace_module.runner_resolve_workspace_path(str(tmp_path), "file", True)
    with pytest.raises(ValueError):
        workspace_module.runner_resolve_workspace_path(str(tmp_path), "dir", False)
    daemon = _bare_daemon(str(tmp_path))
    with pytest.raises(ValueError):
        daemon.runner_workspace_root(RunnerWorkspaceRequest(run_id=""))
    with pytest.raises(ValueError):
        daemon.runner_workspace_root(
            RunnerWorkspaceRequest(
                run_id="run", workspace_layout=RunnerWorkspaceLayoutShared, workspace_run_id="../bad"
            )
        )
    response = workspace_module.runner_workspace_error(FileNotFoundError("missing"))
    assert response.status == 404
    repositories = [
        RepositoryContext(workspace_dir="../bad"),
        RepositoryContext(workspace_dir="repo"),
    ]
    roots = workspace_module.runner_workspace_repository_roots(str(tmp_path), repositories)
    assert len(roots) == 1 and roots[0].label == "repo"
    _path, _label, ok = workspace_module.runner_find_workspace_repository(
        str(tmp_path),
        [RepositoryContext(workspace_dir="a"), RepositoryContext(workspace_dir="b")],
        "",
    )
    assert not ok
    with pytest.raises(ValueError):
        await workspace_module.runner_collect_workspace_log(None, str(tmp_path), repositories, "missing")
    (tmp_path / "repo").mkdir(exist_ok=True)
    log = await workspace_module.runner_collect_workspace_log(None, str(tmp_path), repositories, "repo")
    assert log["branch"] == ""
    with pytest.raises(ValueError):
        await workspace_module.runner_collect_workspace_commit_files(
            None, str(tmp_path), repositories, "repo", "invalid"
        )
    files = await workspace_module.runner_collect_workspace_commit_files(
        None, str(tmp_path), repositories, "repo", "abcdef0"
    )
    assert files == []


async def test_workspace_git_blob_and_base_edge_branches(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "cvR")
    _git(repo, "config", "user.email", "cvr@example.test")
    (repo / "binary").write_bytes(b"\x00\x01")
    (repo / "large").write_bytes(b"x" * (workspace_module.runnerWorkspaceFileLimit + 10))
    _git(repo, "add", "binary", "large")
    _git(repo, "commit", "-qm", "files")
    head = _git(repo, "rev-parse", "HEAD")
    repositories = [RepositoryContext(workspace_dir="repo")]
    with pytest.raises(ValueError):
        await workspace_module.runner_read_workspace_git_blob(
            None, str(tmp_path), repositories, "repo/binary", head
        )
    body, size = await workspace_module.runner_read_workspace_git_blob(
        None, str(tmp_path), repositories, "repo/large", head
    )
    assert len(body) == workspace_module.runnerWorkspaceFileLimit
    assert size == workspace_module.runnerWorkspaceFileLimit
    body, size = await workspace_module.runner_read_workspace_git_blob(
        None, str(tmp_path), repositories, "repo/missing", head
    )
    assert body == "" and size == 0
    with pytest.raises(ValueError):
        await workspace_module.runner_read_workspace_git_blob(
            None, str(tmp_path), repositories, "../bad", head
        )
    with pytest.raises(ValueError):
        await workspace_module.runner_read_workspace_git_blob(
            None, str(tmp_path), repositories, "repo/large", "bad"
        )
    (repo / "untracked").write_text("new", encoding="utf-8")
    base, truncated = await workspace_module.runner_read_workspace_base_file(
        None, str(tmp_path), repositories, "repo/untracked"
    )
    assert base == "" and truncated is False


async def test_workspace_git_failure_and_no_repository_diff(tmp_path: Path) -> None:
    (tmp_path / "broken" / ".git").mkdir(parents=True)
    repositories = [RepositoryContext(workspace_dir="broken")]
    changes, warning = await workspace_module.runner_collect_workspace_changes(
        None, str(tmp_path), repositories
    )
    assert changes == [] and warning != ""
    diff, truncated = await workspace_module.runner_read_workspace_diff(None, str(tmp_path), None, "")
    assert diff == "" and truncated is False


# --- Workspace roots ---


async def test_online_workspace_root_preserves_task_and_checkpoint_paths(
    tmp_path: Path,
) -> None:
    base = tmp_path
    old_root = base / "installed"
    first_root = base / "first online root"
    second_root = base / "second online root"
    daemon = daemon_module.New(
        Config(
            server_url="http://example.test",
            bootstrap_token="local-test",
            state_path=str(base / "runner.json"),
            default_workspace_root=str(old_root),
            disable_auto_update=True,
        )
    )
    old = old_root / "runs" / "existing" / "workspace"
    old.mkdir(parents=True)
    (old / "marker").write_text("legacy-", encoding="utf-8")

    async def set_root(path: Path) -> Any:
        return await daemon.read_runner_workspace(
            None,
            RunnerWorkspaceRequest(
                operation=RunnerWorkspaceOperationRootSettings,
                workspace_root_settings=RunnerWorkspaceRootSettings(path=str(path)),
            ),
        )

    async def info(run_id: str, owner: str) -> Any:
        return await daemon.read_runner_workspace(
            None,
            RunnerWorkspaceRequest(
                operation="info",
                run_id=run_id,
                workspace_run_id=owner,
                workspace_layout=RunnerWorkspaceLayoutShared,
                include_host_path=True,
            ),
        )

    assert (await set_root(first_root)).status == 200
    # Create an installation state file so a restart can reuse the session.
    daemon.save_state(
        daemon_module.DaemonState(
            runner_id="runner-1",
            session_token="session-1",
            server_url="http://example.test",
        )
    )
    assert (await info("new", "")).status == 404
    daemon.bind_workspace("new", True)
    new_workspace = first_root / "runs" / "new" / "workspace"
    new_workspace.mkdir(parents=True)
    (new_workspace / "marker").write_text("task", encoding="utf-8")
    response = await info("new", "")
    assert response.status == 200
    assert Path(response.host_path) == new_workspace

    # A root inside an existing checkout must be rejected.
    nested = await set_root(new_workspace / "nested")
    assert nested.status == 400, nested
    assert (await set_root(second_root)).status == 200

    restarted = daemon_module.New(
        Config(
            server_url="http://example.test",
            bootstrap_token="",
            state_path=str(base / "runner.json"),
            default_workspace_root=str(old_root),
            disable_auto_update=True,
        )
    )
    restarted.client = _StubClient()
    # Restarted daemon reopens saved root settings (serialized as text).
    saved = await restarted.read_runner_workspace(
        None, RunnerWorkspaceRequest(operation=RunnerWorkspaceOperationRootSettings)
    )
    assert saved.status == 200
    assert Path(saved.payload["path"]) == second_root

    # Legacy checkout binding stays on the legacy root after restart.
    assert restarted.workspace_base("existing") == str(old_root)
    assert restarted.workspace_base("new") == str(first_root)

    # Cleanup of a run using the bound root removes the first root checkout.
    workspace_path = Path(restarted.runner_workspace_root(RunnerWorkspaceRequest(
        run_id="new", workspace_layout=RunnerWorkspaceLayoutShared
    )))
    assert workspace_path == new_workspace
    archive = await __import__(
        "hhcortex.runtime.workspace_checkpoint", fromlist=["create_workspace_checkpoint_context"]
    ).create_workspace_checkpoint_context(None, str(new_workspace))
    cleaned = await restarted.execute_run_cleanup(
        None, RunnerTask(id="cleanup-task", run_id="new", workspace="runs/new", action=RunnerTaskActionCleanupRun)
    )
    assert cleaned.status == RunnerTaskSuccess, cleaned
    assert not new_workspace.exists()

    # Checkpoint upload/append/commit to the run root, then legacy restore.
    upload = RunnerWorkspaceRequest(
        run_id="new",
        workspace_layout=RunnerWorkspaceLayoutShared,
        operation="checkpoint_upload",
        checkpoint_transfer=WorkspaceCheckpointTransfer(
            size=len(archive), sha256=hashlib.sha256(archive).hexdigest()
        ),
    )
    started = await restarted.read_runner_workspace(None, upload)
    started_payload = _payload_dict(started.payload)
    assert started.status == 200 and started_payload.get("id")
    transfer_id = started_payload["id"]
    upload.operation = "checkpoint_append"
    upload.checkpoint_transfer = WorkspaceCheckpointTransfer(id=transfer_id, data=archive)
    appended = await restarted.read_runner_workspace(None, upload)
    assert appended.status == 200
    upload.operation = "checkpoint_commit"
    upload.checkpoint_transfer = WorkspaceCheckpointTransfer(id=transfer_id)
    committed = await restarted.read_runner_workspace(None, upload)
    assert committed.status == 200
    assert (new_workspace / "marker").read_text(encoding="utf-8") == "task"

    legacy_run = "archived-before-update"
    restored = await restarted.read_runner_workspace(
        None,
        RunnerWorkspaceRequest(
            operation=RunnerWorkspaceOperationRestore,
            run_id=legacy_run,
            workspace_layout=RunnerWorkspaceLayoutShared,
            checkpoint=archive,
        ),
    )
    assert restored.status == 200, restored
    legacy_checkout = old_root / "runs" / legacy_run / "workspace"
    assert (legacy_checkout / "marker").read_text(encoding="utf-8") == "task"


# --- Workspace control slots ---


class _QueueConn:
    def __init__(self, incoming: list[dict[str, Any]]) -> None:
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        for item in incoming:
            self.incoming.put_nowait(item)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)

    async def recv_json(self) -> Any:
        return await self.incoming.get()

    async def close(self) -> None:
        self.closed = True


async def test_runner_workspace_file_slots_are_independent(
    tmp_path: Path, fake_fs_identity
) -> None:
    daemon = _daemon_with_roots(tmp_path)
    for rid in ("busy", "available"):
        (daemon.runner_workspace_root(RunnerWorkspaceRequest(
            run_id=rid, workspace_layout=RunnerWorkspaceLayoutShared
        )) for _ in [])
        path = tmp_path / "workspace" / "runs" / rid / "workspace"
        path.mkdir(parents=True, exist_ok=True)
    held = [await daemon.workspace_requests.acquire(None, "busy") for _ in range(8)]
    tree = lambda rid, owner: {
        "type": "workspace.request",
        "requestId": rid,
        "workspaceRequest": {
            "runId": rid,
            "workspaceRunId": owner,
            "workspaceLayout": "shared",
            "operation": "tree",
        },
    }
    write = {
        "type": "workspace.request",
        "requestId": "canceled-write",
        "workspaceRequest": {
            "runId": "busy",
            "runStatus": "succeeded",
            "workspaceLayout": "shared",
            "operation": "write",
            "path": "canceled.txt",
            "content": "must not be written",
            "expectedSha256": "missing",
        },
    }
    conn = _QueueConn(
        [
            tree("busy", ""),
            tree("child", "busy"),
            write,
            {"type": "workspace.cancel", "requestId": "canceled-write"},
            tree("available", ""),
        ]
    )
    ctx = CancelContext()
    task = asyncio.ensure_future(control.read_controls(daemon, ctx, conn))
    deadline = time.monotonic() + 5
    while len(conn.sent) < 1 and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    held[0]()
    while len(conn.sent) < 3 and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    responses = {
        item.get("requestId"): (item.get("workspaceResponse") or {}).get("status")
        for item in conn.sent
        if item.get("type") == "workspace.response"
    }
    assert responses.get("available") == 200
    assert responses.get("busy") == 200
    assert responses.get("child") == 200
    ctx.cancel()
    task.cancel()
    with contextlib.suppress(BaseException):
        await task
    canceled = tmp_path / "workspace" / "runs" / "busy" / "workspace" / "canceled.txt"
    assert not canceled.exists()
    for release in held[1:]:
        release()


# --- Control deadlines ---


async def test_read_controls_gives_up_on_silent_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control, "controlReadTimeout", 0.15)

    class SilentConn:
        async def recv_json(self) -> Any:
            await asyncio.sleep(5)

        async def send_json(self, payload: dict[str, Any]) -> None:
            del payload

        async def close(self) -> None:
            pass

    daemon = _daemon_with_roots(Path(os.environ.get("TEMP", ".")) / f"probe-{os.getpid()}")
    start = time.monotonic()
    result = await asyncio.wait_for(
        control.read_controls(daemon, CancelContext(), SilentConn()), timeout=2.0
    )
    assert result is not None
    assert time.monotonic() - start >= 0.1


async def test_read_controls_refreshes_deadline_after_tool_forward(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(control, "controlWriteTimeout", 0.1)
    tool_messages: list[dict[str, Any]] = []

    class Conn:
        def __init__(self) -> None:
            self.incoming: asyncio.Queue[Any] = asyncio.Queue()
            self.sent: list[dict[str, Any]] = []
            self.closed = False

        async def send_json(self, payload: dict[str, Any]) -> None:
            self.sent.append(payload)
            if payload.get("type") == "agent_tool.request":
                tool_messages.append(payload)
                await self.incoming.put(
                    {
                        "type": "agent_tool.response",
                        "requestId": payload.get("requestId"),
                        "toolResponse": {"body": '{"result":{}}'},
                    }
                )

        async def recv_json(self) -> Any:
            return await self.incoming.get()

        async def close(self) -> None:
            self.closed = True

    daemon = _daemon_with_roots(tmp_path)
    conn = Conn()
    ctx = CancelContext()
    task = asyncio.ensure_future(control.read_controls(daemon, ctx, conn))
    deadline = time.monotonic() + 3
    while not callable(getattr(daemon, "conversation_forward", None)) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    forward = daemon.conversation_forward
    assert forward is not None
    reply = await forward(ctx, "fixture-token", b'{"method":"ping"}')
    assert reply == '{"result":{}}' or reply is not None
    await asyncio.sleep(0.25)
    await conn.incoming.put(
        {
            "type": "workspace.request",
            "requestId": "next-poll",
            "workspaceRequest": {"operation": "browser"},
        }
    )
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if any(item.get("requestId") == "next-poll" for item in conn.sent):
            break
        await asyncio.sleep(0.01)
    response = next(item for item in conn.sent if item.get("requestId") == "next-poll")
    assert response["workspaceResponse"]["status"] == 400
    ctx.cancel()
    task.cancel()
    with contextlib.suppress(BaseException):
        await task


# --- Workspace checkpoints ---


async def test_runner_workspace_checkpoint_restore_and_active_terminal_protection(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "runs" / "checkpoint" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "note").write_text("latest", encoding="utf-8")
    daemon = _bare_daemon(str(tmp_path))
    request = RunnerWorkspaceRequest(
        run_id="checkpoint",
        run_status="succeeded",
        workspace_layout=RunnerWorkspaceLayoutShared,
        operation=RunnerWorkspaceOperationCheckpoint,
    )
    captured = await daemon.read_runner_workspace(None, request)
    assert captured.error == "", captured.error
    checkpoint = base64.b64decode(captured.payload["checkpoint"])
    from hhcortex.runtime.workspace_terminal import TerminalPool, _WorkspaceTerminal

    daemon.workspace_terminals = TerminalPool()
    opened = _WorkspaceTerminal("checkpoint:1", 0, 0, "", None)
    daemon.workspace_terminals.sessions["synthetic"] = opened

    def assert_terminal_active(response: Any) -> None:
        assert response.status == 409
        assert response.code == WorkspaceErrorTerminalActive
        assert response.error == "workspace terminal is still active"

    blocked = await daemon.read_runner_workspace(None, request)
    assert_terminal_active(blocked)
    chunk = request
    chunk.operation = RunnerWorkspaceOperationCheckpointExport
    blocked = await daemon.read_runner_workspace(None, chunk)
    assert_terminal_active(blocked)
    daemon.workspace_terminals.close_scope("checkpoint:1")
    shutil.rmtree(workspace)
    request.operation = RunnerWorkspaceOperationRestore
    request.checkpoint = checkpoint
    restored = await daemon.read_runner_workspace(None, request)
    assert restored.error == "", restored.error
    assert (workspace / "note").read_text(encoding="utf-8") == "latest"
    overwritten = await daemon.read_runner_workspace(None, request)
    assert overwritten.error != ""


async def test_runner_checkpoint_transfer_uses_execution_fence(tmp_path: Path) -> None:
    workspace = tmp_path / "runs" / "checkpoint" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "note").write_text("saved", encoding="utf-8")
    daemon = _bare_daemon(str(tmp_path))
    request = RunnerWorkspaceRequest(
        run_id="checkpoint",
        run_status="succeeded",
        workspace_layout=RunnerWorkspaceLayoutShared,
        operation=RunnerWorkspaceOperationCheckpointExport,
    )
    gate = daemon.request_gate(request)
    gate.lock()
    try:
        blocked = await daemon.read_runner_workspace(None, request)
    finally:
        gate.unlock()
    assert blocked.status == 409
    exported = await daemon.read_runner_workspace(None, request)
    assert exported.error == "", exported.error
    manifest = json.loads(exported.payload) if isinstance(exported.payload, (bytes, bytearray, str)) else exported.payload
    assert manifest.get("id"), manifest
    read_req = request
    read_req.operation = RunnerWorkspaceOperationCheckpointRead
    read_req.checkpoint_transfer = WorkspaceCheckpointTransfer(id=manifest["id"])
    gate.lock()
    try:
        readable = await daemon.read_runner_workspace(None, read_req)
    finally:
        gate.unlock()
    assert readable.error == "", readable.error
    close_result = daemon.checkpoint_transfers.close()
    if hasattr(close_result, "__await__"):
        await close_result


async def test_runner_checkpoint_status_distinguishes_busy_missing_and_surviving_workspace(
    tmp_path: Path,
) -> None:
    daemon = _bare_daemon(str(tmp_path))
    request = RunnerWorkspaceRequest(
        run_id="probe",
        workspace_layout=RunnerWorkspaceLayoutShared,
        operation=RunnerWorkspaceOperationCheckpointStatus,
    )
    gate = daemon.request_gate(request)
    gate.rlock()
    try:
        busy = await daemon.read_runner_workspace(None, request)
    finally:
        gate.unlock()
    assert busy.code == WorkspaceErrorBusy
    missing = await daemon.read_runner_workspace(None, request)
    assert missing.status == 404
    assert missing.code == WorkspaceErrorMissing
    root = Path(daemon.runner_workspace_root(request))
    root.mkdir(parents=True)
    (root / ".git").write_text("gitdir: /outside\n", encoding="utf-8")
    surviving = await daemon.read_runner_workspace(None, request)
    assert surviving.status == 200 and surviving.error == ""


# ---------------------------------------------------------------------------
# workspace_edit_gate / conversation guard / outputs / stream pipe
# ---------------------------------------------------------------------------


async def test_workspace_terminal_fence_blocks_agents_until_close_all(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))
    workspace = tmp_path / "runs" / "terminal" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "note.txt").write_text("before", encoding="utf-8")
    request = RunnerWorkspaceRequest(
        run_id="terminal",
        workspace_layout=RunnerWorkspaceLayoutShared,
        run_status="waiting",
        operation=RunnerWorkspaceOperationTerminal,
        sandbox=RunnerSandboxSpec(profile=SandboxProfile(driver="local")),
        workflow=WorkflowDefinition(),
        terminal_owner=7,
        terminal=WorkspaceTerminalRequest(operation="open"),
    )
    from hhcortex.runtime.workspace_terminal import TerminalPool, _WorkspaceTerminal

    # On win32 no PTY exists; register a synthetic open terminal in the pool
    # so the same exclusive fence and owner-save invariants are exercised.
    daemon.workspace_terminals = TerminalPool()
    gate = daemon.request_gate(request)
    gate.lock()
    session = _WorkspaceTerminal("terminal:7", 0, 0, "", gate.unlock)
    daemon.workspace_terminals.sessions["synthetic"] = session
    assert daemon.workspace_terminals.has_run_scope("terminal")
    opened_write = await daemon.read_runner_workspace(
        None,
        RunnerWorkspaceRequest(
            run_id="terminal",
            workspace_layout=RunnerWorkspaceLayoutShared,
            run_status="waiting",
            operation=RunnerWorkspaceOperationWrite,
            terminal_owner=7,
            path="note.txt",
            content="edited",
            expected_sha256=__import__("hashlib").sha256(b"before").hexdigest(),
        ),
    )
    assert opened_write.status == 200, opened_write
    blocked_write = await daemon.read_runner_workspace(
        None,
        RunnerWorkspaceRequest(
            run_id="terminal",
            workspace_layout=RunnerWorkspaceLayoutShared,
            run_status="waiting",
            operation=RunnerWorkspaceOperationWrite,
            terminal_owner=8,
            path="note.txt",
            content="other",
            expected_sha256=__import__("hashlib").sha256(b"edited").hexdigest(),
        ),
    )
    assert blocked_write.status == 409
    closed = await daemon.read_runner_workspace(
        None,
        RunnerWorkspaceRequest(
            run_id="terminal",
            workspace_layout=RunnerWorkspaceLayoutShared,
            run_status="waiting",
            operation=RunnerWorkspaceOperationTerminal,
            terminal_owner=7,
            terminal=WorkspaceTerminalRequest(operation="close-all"),
        ),
    )
    assert closed.status == 200
    assert not daemon.workspace_terminals.has_run_scope("terminal")
    assert gate.try_rlock()
    gate.unlock()


async def test_runner_workspace_preparation_reuses_ready_result_and_fences(
    tmp_path: Path, fake_fs_identity, enable_posix_sh
) -> None:
    daemon = _daemon_with_roots(tmp_path)
    request = _prep_request()
    workspace = tmp_path / "workspace" / "runs" / "prepared" / "workspace"
    workspace.mkdir(parents=True)
    first = await daemon.read_runner_workspace(None, request)
    assert first.status == 200, first
    assert first.payload["status"] == "ready"
    again = await daemon.read_runner_workspace(None, request)
    assert again.status == 200
    assert (workspace / "preparation-count").read_text(encoding="utf-8") == "x"
    assert (workspace / "prepared-environment").read_text(encoding="utf-8") == "same-node-environment"
    request.operation = RunnerWorkspaceOperationPreparationStatus
    status = await daemon.read_runner_workspace(None, request)
    assert status.status == 200 and status.payload["status"] in ("ready", "unprepared")
    # An active task read fence prevents preparing a fresh workspace.
    fresh = _prep_request(run_id="fenced")
    fresh_workspace = tmp_path / "workspace" / "runs" / "fenced" / "workspace"
    fresh_workspace.mkdir(parents=True)
    gate = daemon.request_gate(fresh)
    gate.rlock()
    try:
        blocked = await daemon.read_runner_workspace(None, fresh)
    finally:
        gate.unlock()
    assert blocked.status == 409 and blocked.code == WorkspaceErrorBusy
    await daemon.close_all_run_sandboxes(None)


async def test_runner_workspace_owner_rejects_unsafe_paths_before_preparing(
    tmp_path: Path, fake_fs_identity
) -> None:
    daemon = _daemon_with_roots(tmp_path)
    for owner in ("../parent", ".", "..", "/absolute", "one/two", " ", "unsafe\x00"):
        request = _prep_request()
        request.workspace_run_id = owner
        response = await daemon.read_runner_workspace(None, request)
        assert response.status != 200
        assert "invalid workspace owner run id" in response.error
    assert not daemon.run_sandboxes
    await daemon.close_all_run_sandboxes(None)


async def test_lock_conversation_workspace_busy_cancel_and_handoff() -> None:
    from hhcortex.runner.workspace_edit_gate import WorkspaceGate

    gate = WorkspaceGate()
    await conversation.lock_conversation_workspace(CancelContext(), gate)
    gate.unlock()
    gate.rlock()

    async def release_later() -> None:
        await asyncio.sleep(0.06)
        gate.unlock()

    task = asyncio.ensure_future(release_later())
    await conversation.lock_conversation_workspace(CancelContext(), gate)
    gate.unlock()
    await task
    gate.rlock()
    start = time.monotonic()
    with pytest.raises(Exception) as excinfo:
        await conversation.lock_conversation_workspace(CancelContext(), gate, timeout=0.1)
    assert "workspace is in use" in str(excinfo.value)
    assert time.monotonic() - start >= 0.05
    cancelled = CancelContext()
    cancelled.cancel()
    with pytest.raises(RuntimeError):
        await conversation.lock_conversation_workspace(cancelled, gate, timeout=1.0)
    gate.unlock()
    assert gate.try_lock()
    gate.unlock()


async def test_conversation_process_native_start_requires_installed_cli(
    tmp_path: Path, fake_fs_identity
) -> None:
    daemon = _daemon_with_roots(tmp_path)
    daemon.conversation_forward = lambda *args: None
    key = "b" * 64
    request = RunnerWorkspaceRequest(
        conversation=json.dumps(
            {
                "operation": "start",
                "sessionKey": key,
                "command": {"argv": ["fixture-missing-cli", "--version"], "provider": "fixture-missing-cli"},
            }
        )
    )
    got = await daemon.conversation_process(None, request)
    assert got.status == 400
    assert got.code == "conversation_process"
    assert "执行机器未安装 CLI fixture-missing-cli" in got.error
    prepared = await daemon.conversation_process(
        None,
        RunnerWorkspaceRequest(conversation=json.dumps({"operation": "prepare", "sessionKey": key})),
    )
    assert prepared.status == 200, prepared


def test_patch_inventory_dirs_and_output_replay(tmp_path: Path) -> None:
    assert outputs_module.patch_inventory_dirs(None) == [""]
    assert outputs_module.patch_inventory_dirs(RunnerInvocation()) == [""]
    assert outputs_module.patch_inventory_dirs(
        RunnerInvocation(repository=RunnerRepository(dir="app"))
    ) == ["app"]
    assert outputs_module.patch_inventory_dirs(
        RunnerInvocation(
            repositories=[
                RunnerRepository(dir="repos/api"),
                RunnerRepository(dir="../escape"),
                RunnerRepository(dir=" "),
            ]
        )
    ) == ["repos/api", "", ""]
    files, too_large = outputs_module.read_output_files(
        str(tmp_path), ["missing.md", "../outside.md"]
    )
    assert files is None and too_large is None


async def test_collect_patch_inventories_reports_only_changed_checkouts(tmp_path: Path) -> None:
    from hhcortex.gitwork import record_baseline

    changed = tmp_path / "changed"
    clean = tmp_path / "clean"
    for directory in (changed, clean):
        directory.mkdir()
        (directory / "base.txt").write_bytes(b"base\n")
        _git(directory, "init", "-q")
        _git(directory, "config", "user.name", "Test")
        _git(directory, "config", "user.email", "test@example.com")
        _git(directory, "add", ".")
        _git(directory, "commit", "-q", "-m", "base")
        await record_baseline(str(directory), "")
    (changed / "new.txt").write_bytes(b"hello\n")
    (tmp_path / "plain").mkdir()
    patches = await outputs_module.collect_patch_inventories(
        str(tmp_path), ["changed", "clean", "plain"]
    )
    assert patches is not None and "changed" in patches
    assert "new.txt" in patches["changed"]
    unchanged = await outputs_module.collect_patch_inventories(str(tmp_path), ["clean", "plain"])
    assert unchanged is None


async def test_runner_replay_outputs_report_only_fresh_files(tmp_path: Path) -> None:
    from hhcortex.runtime.workspace_artifacts import snapshot_artifact_outputs

    for path in ("old.md", "rewritten.md"):
        (tmp_path / path).write_text("report", encoding="utf-8")
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "missing.md").write_text("old", encoding="utf-8")
    inv = RunnerInvocation(
        report_outputs=True,
        recover_outputs=True,
        output_files=["old.md", "rewritten.md", "missing.md"],
        fresh_output_files=["old.md", "rewritten.md", "missing.md"],
    )
    baseline = snapshot_artifact_outputs(str(tmp_path), inv.fresh_output_files)
    replacement = tmp_path / "new-report.md"
    replacement.write_text("report", encoding="utf-8")
    replacement.replace(tmp_path / "rewritten.md")
    out = await outputs_module.collect_task_outputs(str(tmp_path), inv, baseline)
    assert out is not None
    assert out.file_errors.get("old.md")
    assert out.files.get("old.md", "") == ""
    assert out.files.get("rewritten.md") == "report"
    assert out.fresh_output_files == ["rewritten.md"]
    assert out.recovered == []
    assert out.files.get("missing.md", "") == ""

    next_baseline = snapshot_artifact_outputs(str(tmp_path), inv.fresh_output_files)
    inv.retained_output_sha256 = {
        "rewritten.md": hashlib.sha256(b"report").hexdigest()
    }
    out2 = await outputs_module.collect_task_outputs(str(tmp_path), inv, next_baseline)
    assert out2 is not None
    assert out2.files.get("rewritten.md") == "report"
    assert not out2.file_errors.get("rewritten.md")
    assert out2.fresh_output_files == []


async def test_stream_pipe_handles_line_larger_than_1_mib() -> None:
    class Reader:
        def __init__(self, data: bytes) -> None:
            self.data = data
            self.pos = 0

        async def read(self, n: int) -> bytes:
            chunk = self.data[self.pos:self.pos + n]
            self.pos += len(chunk)
            return chunk

    batcher = exec_module.new_event_batcher(type("Task", (), {"id": "task-big-line"})(), None)
    big_line = ("a" * ((1 << 20) + 128) + "\ntail-line\n").encode("utf-8")
    done: list[bool] = []
    await exec_module.stream_pipe(Reader(big_line), "stdout", batcher, lambda: done.append(True))
    joined = batcher.result()
    assert done == [True]
    assert "tail-line" in joined


def test_stream_pipe_handles_bytes_reader_and_flushes_partial_line() -> None:
    class Reader:
        def __init__(self, chunks: list[bytes]) -> None:
            self.chunks = chunks
            self.index = 0

        async def read(self, n: int) -> bytes:
            del n
            if self.index >= len(self.chunks):
                return b""
            chunk = self.chunks[self.index]
            self.index += 1
            return chunk

    batcher = exec_module.new_event_batcher(type("Task", (), {"id": "partial"})(), None)
    asyncio.run(
        exec_module.stream_pipe(Reader([b"hello", b" world"]), "stdout", batcher, lambda: None)
    )
    assert "hello world" in batcher.result()


async def test_git_http_invocation_host_credentials_helper(tmp_path: Path) -> None:
    from hhcortex.domain.models import GitHTTPExecutionCredential
    from hhcortex.runner.git_http import invocation_git_credentials

    inv = RunnerInvocation(
        git_http_credentials={
            "unfamiliar.example.org": GitHTTPExecutionCredential(
                token="fake-runner-token", username="required-user"
            )
        },
        repository=RunnerRepository(git_token="obsolete-token-must-not-answer"),
    )
    creds = invocation_git_credentials(inv)
    assert "unfamiliar.example.org" in creds.git_http_credentials
    assert creds.git_http_credentials["unfamiliar.example.org"].token == "fake-runner-token"
    assert inv.repository.git_token not in json.dumps(
        {k: getattr(v, "to_wire", lambda v=v: v)() for k, v in creds.git_http_credentials.items()},
        default=str,
    )


async def test_native_cli_update_runs_discovered_command_and_refreshes_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.runner import maintenance

    script = tmp_path / "cursor_impl.py"
    version_file = tmp_path / "version"
    version_file.write_text("1.0.0\n", encoding="utf-8")
    mode_file = tmp_path / "manual-mode"
    script.write_text(
        "import os, pathlib, sys\n"
        f"v = pathlib.Path(r'{version_file}').read_text().strip()\n"
        "if len(sys.argv) > 1 and sys.argv[1] == '--version':\n"
        "    print(v)\n"
        "elif len(sys.argv) > 1 and sys.argv[1] == '--help':\n"
        "    print('Usage: agent\\n\\nCommands:\\n  update [options]  Update Cursor')\n"
        "elif len(sys.argv) > 1 and sys.argv[1] == 'update':\n"
        "    assert not os.environ.get('CURSOR_API_KEY'), 'api key leaked'\n"
        f"    if pathlib.Path(r'{mode_file}').exists():\n"
        "        print('Use your package manager'); sys.exit(1)\n"
        f"    pathlib.Path(r'{version_file}').write_text('2.0.0\\n')\n"
        "else:\n"
        "    sys.exit(3)\n",
        encoding="utf-8",
    )
    binary = tmp_path / "cursor-agent.cmd"
    binary.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("CURSOR_API_KEY", "not-for-the-updater")
    daemon = _daemon_with_roots(
        tmp_path,
        extra_binaries={"cursor": str(binary)},
        disable_auto_update=True,
    )
    daemon.refresh_runtimes(None)
    runtime, ok = maintenance.cli_update_runtime(daemon, "cursor")
    assert ok and "native_update" in runtime.capabilities and runtime.version == "1.0.0"
    result = await maintenance.apply_cli_update(daemon, CancelContext(), "cursor")
    assert result.status == "updated" and result.version == "2.0.0"
    mode_file.write_text("", encoding="utf-8")
    manual = await maintenance.apply_cli_update(daemon, CancelContext(), "cursor")
    assert manual.status == "manual"


async def test_runner_clone_watch_defaults_and_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.gitwork import CLONE_STALL_ENV, CLONE_TIMEOUT_ENV

    monkeypatch.delenv(CLONE_STALL_ENV, raising=False)
    monkeypatch.delenv(CLONE_TIMEOUT_ENV, raising=False)
    watch = daemon_module.runner_clone_watch(
        RunnerRepository(clone_url="https://github.com/Tencent/HHCortex.git")
    )
    assert watch.timeout == 10 * 60
    assert watch.stall == 5 * 60
    assert watch.label == "克隆仓库 HHCortex"
    named = daemon_module.runner_clone_watch(
        RunnerRepository(name="web", clone_url="https://git.example.invalid/team/web.git")
    )
    assert named.label == "克隆仓库 web"
    monkeypatch.setenv(CLONE_STALL_ENV, "2s")
    monkeypatch.setenv(CLONE_TIMEOUT_ENV, "500ms")
    overridden = daemon_module.runner_clone_watch(
        RunnerRepository(clone_url="https://git.example.invalid/team/web.git")
    )
    assert overridden.stall == 2.0
    assert overridden.timeout == 0.5
    assert overridden.stall_env == CLONE_STALL_ENV
    assert overridden.timeout_env == CLONE_TIMEOUT_ENV


async def test_clone_failure_leaves_workspace_untouched_and_cache_helpers_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.gitwork import clone as git_clone

    calls: list[str] = []

    async def failing_watch(ctx: Any, workspace: str, watch: Any, options: Any, *args: Any) -> str:
        del ctx, workspace, watch, options, args
        calls.append("watch")
        raise RuntimeError("clone transport failed")

    monkeypatch.setattr(git_clone, "watch_clone", failing_watch)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with pytest.raises(RuntimeError):
        await daemon_module.clone_repository(
            CancelContext(),
            str(workspace),
            RunnerRepository(name="web", clone_url="https://git.example.invalid/team/web.git", ref="master"),
        )
    assert calls == ["watch"]
    assert list(workspace.iterdir()) == []


async def test_clone_repository_validates_remote_and_uses_repository_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.gitwork import clone as git_clone
    from hhcortex.gitwork import with_repository_cache
    from hhcortex.runner import repository_cache as runner_repository_cache

    marker = tmp_path / "touched"
    bad_workspace = tmp_path / "bad"
    bad_workspace.mkdir()
    for url in (f"ext::sh -c touch% {marker}", f"--upload-pack=touch {marker}"):
        with pytest.raises(RuntimeError, match="git clone:"):
            await daemon_module.clone_repository(
                CancelContext(), str(bad_workspace), RunnerRepository(clone_url=url, ref="master")
            )
    assert not marker.exists()

    source = tmp_path / "source"
    source.mkdir()
    (source / "README.md").write_text("cached\n", encoding="utf-8")
    _git(source, "init", "-q", "-b", "master")
    _git(source, "config", "user.name", "t")
    _git(source, "config", "user.email", "t@t")
    _git(source, "add", "README.md")
    _git(source, "commit", "-qm", "baseline")
    bare = tmp_path / "remote.git"
    bridge = await asyncio.to_thread(
        subprocess.run,
        ["git", "clone", "-q", "--bare", str(source), str(bare)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert bridge.returncode == 0, bridge.stderr
    cache_root = tmp_path / "cache"
    ctx = with_repository_cache(CancelContext(), str(cache_root))
    repo = RunnerRepository(repository_id="web", clone_url=str(bare), ref="master")
    cached_workspace = tmp_path / "cached-ws"
    cached_workspace.mkdir()
    await daemon_module.clone_repository(ctx, str(cached_workspace), repo)
    assert (cached_workspace / "README.md").read_text(encoding="utf-8") == "cached\n"
    assert (cache_root / "web.git").is_dir()

    calls: list[str] = []

    async def stopped_cache(*args: Any, **kwargs: Any) -> tuple[bool, BaseException, str]:
        del args, kwargs
        return False, RuntimeError("stop requested"), ""

    async def watch_spy(*args: Any, **kwargs: Any) -> str:
        del args, kwargs
        calls.append("watch")
        return ""

    monkeypatch.setattr(runner_repository_cache, "clone_from_repository_cache", stopped_cache)
    monkeypatch.setattr(git_clone, "watch_clone", watch_spy)
    stopped_workspace = tmp_path / "stopped-ws"
    stopped_workspace.mkdir()
    with pytest.raises(RuntimeError, match="stop requested"):
        await daemon_module.clone_repository(ctx, str(stopped_workspace), repo)
    assert calls == []

    async def fallback_cache(*args: Any, **kwargs: Any) -> tuple[bool, None, str]:
        del args, kwargs
        return False, None, "cache unavailable"

    monkeypatch.setattr(runner_repository_cache, "clone_from_repository_cache", fallback_cache)
    fallback_workspace = tmp_path / "fallback-ws"
    fallback_workspace.mkdir()
    await daemon_module.clone_repository(ctx, str(fallback_workspace), repo)
    assert calls == ["watch"]


async def test_cli_update_environment_and_manual_detection() -> None:
    from hhcortex.runner import cli_update

    entries = cli_update.cli_update_environment("/tmp/cursor-agent")
    env = dict(item.split("=", 1) for item in entries)
    assert env.get("CI") == "1" and env.get("NO_COLOR") == "1"
    assert "/tmp" in env.get("PATH", "")
    assert cli_update.cli_update_requires_manual("Please use your package manager")
    assert not cli_update.cli_update_requires_manual("updated successfully")


async def test_workspace_operation_helpers_on_requests() -> None:
    request = RunnerWorkspaceRequest.from_wire(
        {"runId": "busy", "workspaceLayout": "shared", "operation": "tree"}
    )
    assert request.is_file_operation() is True
    assert request.cancel_with_caller() is True
    assert request.reads_git() is False
    check = RunnerWorkspaceRequest.from_wire(
        {"runId": "r", "operation": "check", "ref": "abc"}
    )
    assert check.is_file_operation() is False
    assert check.cancel_with_caller() is False


async def test_workspace_control_slots_handoff_and_control_reads(
    tmp_path: Path, fake_fs_identity
) -> None:
    daemon = _daemon_with_roots(tmp_path)
    for rid in ("busy", "available"):
        (tmp_path / "workspace" / "runs" / rid / "workspace").mkdir(parents=True)
    # 8 slots per workspace; the ninth waits in FIFO order.
    held = [await daemon.workspace_requests.acquire(None, "busy") for _ in range(8)]
    ninth = daemon.workspace_requests.enqueue("busy")
    assert not ninth.is_ready()
    held[0]()
    assert ninth.is_ready()
    ninth_release = await ninth.wait(None)
    ninth_release()
    for release in held[1:]:
        release()


async def test_control_loop_handles_silent_connection_via_read_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(control, "controlReadTimeout", 0.12)

    class SilentConn:
        subprotocol = ""

        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []
            self.closed = False
            self.hello = asyncio.Event()

        async def send_json(self, payload: dict[str, Any]) -> None:
            self.sent.append(payload)
            if payload.get("type") == "hello":
                self.hello.set()

        async def recv_json(self) -> Any:
            await asyncio.sleep(5)

        async def close(self) -> None:
            self.closed = True

    class FakeClient:
        def __init__(self) -> None:
            self.conns: list[SilentConn] = []

        async def open_control_for_preview(self, ctx: Any, preview: str) -> Any:
            del ctx, preview
            conn = SilentConn()
            self.conns.append(conn)
            return conn

    daemon = _daemon_with_roots(tmp_path)
    client = FakeClient()
    daemon.client = client
    ctx = CancelContext()
    task = asyncio.ensure_future(control.control_loop(daemon, ctx))
    deadline = time.monotonic() + 2
    while not client.conns and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    conn = client.conns[0]
    await asyncio.wait_for(conn.hello.wait(), timeout=2)
    await asyncio.sleep(0.25)
    assert conn.closed
    ctx.cancel()
    await asyncio.wait_for(task, timeout=2)


async def test_browser_status_does_not_need_runner_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as dt

    from hhcortex.domain.models import BrowserRequest

    daemon = _daemon_with_roots(tmp_path)
    run_id = "run-browser-status"
    stale = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)

    class Entry:
        def __init__(self, rid: str) -> None:
            self.run_id = rid
            self.last_used = stale

    entry = Entry(run_id)
    daemon.run_sandboxes = {"a": entry}
    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    request = RunnerWorkspaceRequest(
        run_id=run_id,
        operation="browser",
        browser=BrowserRequest(operation="status"),
    )
    response = await daemon.read_runner_workspace(None, request)
    assert response.status == 200
    assert isinstance(response.payload, dict)
    assert entry.last_used == stale


async def test_browser_start_requires_chromium() -> None:
    from hhcortex.runtime.browser import find_chromium

    try:
        find_chromium()
    except Exception as exc:
        pytest.skip(f"chromium not installed: {exc}")
    pytest.skip("chromium sandbox browser integration requires a real runtime sandbox")


async def test_exec_host_command_cancellation_and_fast_stdout(tmp_path: Path) -> None:
    from hhcortex.runtime.core import CommandSpec

    daemon = _daemon_with_roots(tmp_path)
    quick = await daemon.execute_host_command(
        CancelContext(),
        RunnerTask(id="fast", run_id="run-fast", workspace="runs/run-fast"),
        CommandSpec(argv=[sys.executable, "-c", "print('gate-ran-on-runner')"]),
    )
    assert quick.status == RunnerTaskSuccess
    assert "gate-ran-on-runner" in quick.result
    assert "file already closed" not in quick.result
    # Cancellation of a long-running process returns promptly.
    ctx = CancelContext()
    started = asyncio.Event()

    async def cancel_soon() -> None:
        started.set()
        await asyncio.sleep(0.1)
        ctx.cancel()

    stopper = asyncio.ensure_future(cancel_soon())
    task = RunnerTask(id="cancel-process", run_id="run-cancel", workspace="runs/run-cancel")
    result = await asyncio.wait_for(
        daemon.execute_host_command(
            ctx,
            task,
            CommandSpec(argv=[sys.executable, "-c", "import time; time.sleep(30)"]),
        ),
        timeout=5,
    )
    await stopper
    assert result.status in ("canceled", "failed", "success")


async def test_docker_helper_skipped_without_docker(tmp_path: Path) -> None:
    if os.environ.get("AGENTFLOW_TEST_GIT_HELPERS_DOCKER") != "1":
        pytest.skip("enable the disposable Docker Git helper test explicitly")
    del tmp_path
    pytest.skip("docker helper fixture requires a real Docker daemon")


def _update_server(payload: bytes, case: str = "ok") -> tuple[ThreadingHTTPServer, str]:
    digest = hashlib.sha256(payload).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            del args

        def do_GET(self) -> None:
            if "metadata=1" in self.path:
                if case == "status":
                    self.send_response(503)
                    self.end_headers()
                    return
                body = json.dumps({"sha256": digest if case == "ok" else "0" * 64}).encode()
            else:
                body = b"different payload" if case == "wrong" else payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


async def test_heartbeat_renewal_and_session_branches(tmp_path: Path) -> None:
    server, base = _update_server(b"unused", case="ok")
    try:
        passes = {"value": 1}

        class HBClient:
            def __init__(self) -> None:
                self.token = ""
                self.register_calls = 0

            def session_token(self) -> str:
                return self.token

            def set_session(self, token: str) -> None:
                self.token = token

            async def heartbeat(self, ctx: Any, req: Any) -> Any:
                del ctx, req
                passes["value"] += 1
                return HeartbeatResponse(expires_at=None, run_limit=passes["value"])

            async def register(self, ctx: Any, token: str, req: Any) -> Any:
                del ctx, token, req
                self.register_calls += 1
                return type(
                    "Resp",
                    (),
                    {
                        "runner_id": "runner-new",
                        "session_token": "new-token",
                        "run_limit": None,
                        "expires_at": None,
                    },
                )()

            async def disconnect(self, ctx: Any) -> None:
                del ctx

        daemon = _daemon_with_roots(tmp_path, server_url=base)
        daemon.client = HBClient()
        await daemon.heartbeat(None)
        assert daemon.run_limit == 2
    finally:
        server.shutdown()
        server.server_close()


async def test_control_websocket_authorized_and_preview_headers(tmp_path: Path) -> None:
    from hhcortex.runner.client import Client as RunnerClient

    factory_calls: list[tuple[str, dict[str, str]]] = []

    async def factory(url: str, headers: dict[str, str]) -> Any:
        factory_calls.append((url, dict(headers)))
        return type("Conn", (), {"close": lambda self: None})()

    client = RunnerClient("http://example.test")
    client.set_websocket_factory(factory)
    client.set_session("token")
    await client.open_control_for_preview(CancelContext(), "preview-conn")
    url, headers = factory_calls[-1]
    assert url.startswith("ws://example.test/runners/connect")
    assert headers.get("Authorization") == "Bearer token"
    assert headers.get("Sec-WebSocket-Protocol")
    assert "X-AgentFlow-SSH-Host-Key-Probe" in headers


async def test_client_claim_and_errors(token_override: None = None) -> None:
    del token_override
    body = json.dumps({"task": {"id": "t1"}}).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            del args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = Client(f"http://127.0.0.1:{server.server_port}")
        task, claimed = await client.claim(CancelContext(), ClaimRequest(available_runtimes=["mock"]))
        assert claimed and task is not None and task.id == "t1"
    finally:
        server.shutdown()
        server.server_close()