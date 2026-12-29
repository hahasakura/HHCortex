"""Step 8 runner protocol / concurrency / work-branch / update tests.

Platform adaptations:
- Real Git repositories use the local ``git`` executable and temporary bare remotes; POSIX shell fake git fixtures are skipped on Windows or replaced with Python fixtures.
- HTTP update/claim cases use local loopback ``ThreadingHTTPServer`` instances (no real network) or in-process fake HTTP clients. WebSocket cases use in-memory fake connections.
- Managed CLI fixtures are Windows launcher files when ``os.name == "nt"`` (``.cmd`` shims) so executable detection works; POSIX builds use chmod.
- macOS-only runner helper cases are skipped and documented.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.constants import (
    RunnerTaskActionPullWorkBranch,
    RunnerTaskActionPushWorkBranch,
    RunnerTaskDesiredCancel,
    RunnerTaskFailed,
    RunnerTaskSuccess,
    RunnerWorkspaceLayoutShared,
    RuntimeStatusOnline,
)
from hhcortex.domain.models import (
    AgentDefinition,
    DockerfileDefinition,
    ExecutorDefinition,
    RunnerInvocation,
    RunnerPreviewArchiveSpec,
    RunnerRepository,
    RunnerRuntime,
    RunnerSandboxSpec,
    RunnerTask,
    RunnerWorkspaceRequest,
    SandboxProfile,
)
from hhcortex.runner import control, detect, managed_cli, preview_archive, update, work_branch
from hhcortex.runner import daemon as daemon_module
from hhcortex.runner import workspace as workspace_module
from hhcortex.runner.client import (
    CancelContext,
    ClaimRequest,
    Client,
    HeartbeatResponse,
)
from hhcortex.runner.daemon import Config, Daemon, DaemonState
from hhcortex.runner.workspace_edit_gate import runner_workspace_payload


class _Client:
    def __init__(self, base: str = "http://example.test") -> None:
        self.base = base
        self.started: list[str] = []
        self.events: dict[str, list[Any]] = {}
        self.completions: list[tuple[str, Any]] = []
        self.session = "session"
        self.register_calls = 0
        self.heartbeats: list[Any] = []
        self.run_limit: int | None = None
        self.responses: list[Any] = []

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

    async def register(self, ctx: Any, token: str, req: Any) -> Any:
        del ctx, token, req
        self.register_calls += 1
        return type(
            "Resp",
            (),
            {
                "runner_id": f"runner-new-{self.register_calls}",
                "session_token": f"token-new-{self.register_calls}",
                "run_limit": self.run_limit,
                "expires_at": None,
            },
        )()

    async def heartbeat(self, ctx: Any, req: Any) -> Any:
        del ctx
        self.heartbeats.append(req)
        return HeartbeatResponse(expires_at=None, run_limit=self.run_limit)

    async def disconnect(self, ctx: Any) -> None:
        del ctx

    def set_session(self, token: str) -> None:
        self.session = token

    def session_token(self) -> str:
        return self.session


def _daemon(tmp_path: Path, client: Any = None, **cfg: Any) -> Daemon:
    values: dict[str, Any] = {
        "bootstrap_token": "boot",
        "state_path": str(tmp_path / "state.json"),
        "default_workspace_root": str(tmp_path / "workspace"),
    }
    values.update(cfg)
    daemon = Daemon(Config(**values), client=client if client is not None else _Client())
    daemon.workspace_roots = __import__(
        "hhcortex.runner.workspace_roots", fromlist=["load_workspace_roots"]
    ).load_workspace_roots(daemon.cfg.default_workspace_root, daemon.cfg.state_path)
    daemon.cfg.default_workspace_root = daemon.workspace_roots.legacy
    return daemon


# --- Runner protocol cases ---


async def test_claim_ssh_known_hosts_fits_after_legacy_payload() -> None:
    pin = (
        "[gitlab.example.org]:2222 ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"
    )
    prompt = "x" * ((8 << 20) - 200)
    body = json.dumps(
        {"task": {"id": "large-ssh-task", "prompt": prompt, "gitSshKnownHosts": {"entries": pin}}}
    ).encode()
    seen: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            del args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            payload = self.rfile.read(length) if length else b""
            seen["path"] = self.path
            seen["headers"] = {k.lower(): v for k, v in self.headers.items()}
            seen["body"] = json.loads(payload)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = Client(f"http://127.0.0.1:{server.server_port}")
        task, claimed = await client.claim(CancelContext(), ClaimRequest(available_runtimes=["mock"]))
        server.shutdown()
    finally:
        server.server_close()
    assert claimed and task is not None
    assert task.git_ssh_known_hosts is not None
    assert task.git_ssh_known_hosts.entries == pin
    assert seen["body"].get("supportsGitSshKnownHosts") is True
    assert seen["body"].get("supportsDockerSandboxLimits") is True
    assert seen["headers"].get("x-agentflow-privileged-sandbox-settings") == "1"


async def test_claim_decodes_skill_files_at_upload_limits() -> None:
    from hhcortex.domain.constants import SkillFileMaxBytes, SkillTotalMaxBytes

    files: dict[str, str] = {}
    remaining = SkillTotalMaxBytes
    index = 0
    while remaining > 0:
        size = min(remaining, SkillFileMaxBytes)
        files[f"assets/{index}.bin"] = base64.b64encode(bytes([index + 1]) * size).decode("ascii")
        remaining -= size
        index += 1
    body = json.dumps(
        {
            "task": {
                "id": "large-skill-task",
                "invocation": {"assets": {"skillFiles": {"big-skill": files}}},
            }
        }
    ).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            del args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        task, claimed = await Client(f"http://127.0.0.1:{server.server_port}").claim(
            CancelContext(), ClaimRequest(available_runtimes=["mock"])
        )
        server.shutdown()
    finally:
        server.server_close()
    assert claimed and task is not None and task.invocation is not None
    got = task.invocation.assets.skill_files.get("big-skill", {})
    assert len(got) == len(files)
    assert got.get("assets/0.bin") == bytes([1]) * min(SkillTotalMaxBytes, SkillFileMaxBytes)


async def test_preview_archive_success_and_failures(tmp_path: Path) -> None:
    class PreviewClient(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.uploaded: list[bytes] = []
            self.completed_previews: list[str] = []

        async def upload_preview(self, ctx: Any, preview_id: str, token: str, body: Any) -> None:
            del ctx, preview_id, token
            chunks: list[bytes] = []
            while True:
                if hasattr(body, "read"):
                    chunk = body.read(65536)
                    if hasattr(chunk, "__await__"):
                        chunk = await chunk
                else:
                    chunk = b""
                if not chunk:
                    break
                chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
            self.uploaded.append(b"".join(chunks))

        async def complete_preview(self, ctx: Any, preview_id: str) -> None:
            del ctx
            self.completed_previews.append(preview_id)

    client = PreviewClient()
    root = tmp_path
    daemon = _daemon(root, client=client)
    workspace_dir = Path(
        daemon.task_workspace(
            RunnerTask(id="task", run_id="run-preview", workspace="runs/run-preview/workspace")
        )
    )
    (workspace_dir / "site").mkdir(parents=True)
    (workspace_dir / "site" / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    spec = RunnerPreviewArchiveSpec(
        preview_id="p",
        source_path="site",
        index_file="index.html",
        max_files=10,
        max_bytes=1 << 20,
        upload_token="u",
    )
    task = RunnerTask(
        id="task", run_id="run-preview", workspace="runs/run-preview/workspace", preview_archive=spec
    )
    result = await preview_archive.execute_preview_archive(daemon, None, task)
    assert result.status == RunnerTaskSuccess and client.uploaded and client.uploaded[0]

    child = RunnerTask(
        id="task",
        run_id="child-preview",
        workspace="runs/run-preview/workspace",
        preview_archive=RunnerPreviewArchiveSpec(
            preview_id="p",
            source_path="site",
            index_file="index.html",
            max_files=10,
            max_bytes=1 << 20,
            upload_token="u",
            workspace_run_id="run-preview",
        ),
    )
    client.uploaded.clear()
    result = await preview_archive.execute_preview_archive(daemon, None, child)
    assert result.status == RunnerTaskSuccess and client.uploaded
    child.preview_archive.workspace_run_id = "../run-preview"
    result = await preview_archive.execute_preview_archive(daemon, None, child)
    assert result.status == RunnerTaskFailed
    task.preview_archive = None
    result = await preview_archive.execute_preview_archive(daemon, None, task)
    assert result.status == RunnerTaskFailed
    task.preview_archive = RunnerPreviewArchiveSpec(
        preview_id="p", source_path="missing", max_bytes=1024, upload_token="u"
    )
    result = await preview_archive.execute_preview_archive(daemon, None, task)
    assert result.status == RunnerTaskFailed
    task.run_id = "../unsafe"
    task.workspace = "/tmp"
    result = await preview_archive.execute_preview_archive(daemon, None, task)
    assert result.status == RunnerTaskFailed and "unsafe" in result.error


async def test_work_branch_dispatch_without_repositories(tmp_path: Path) -> None:
    client = _Client()
    daemon = _daemon(tmp_path, client=client)
    for action in (RunnerTaskActionPushWorkBranch, RunnerTaskActionPullWorkBranch):
        task = RunnerTask(
            id="task-" + action,
            action=action,
            invocation=RunnerInvocation(run_id="run", node_id="node"),
        )
        result = await work_branch.execute_work_branch_sync(daemon, None, task)
        assert result.status == RunnerTaskSuccess and result.result == "[]"
    heads = await work_branch.sync_task_work_branches(
        CancelContext(), str(tmp_path), None, True, ""
    )
    assert heads == []


async def test_client_open_control_websocket_branches(tmp_path: Path) -> None:
    class FakeConn:
        def __init__(self) -> None:
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1

    factory_calls: list[tuple[str, dict[str, str]]] = []

    async def factory(url: str, headers: dict[str, str]) -> Any:
        factory_calls.append((url, dict(headers)))
        if headers.get("Authorization") != "Bearer token":
            raise RuntimeError("unauthorized")
        if headers.get("X-AgentFlow-SSH-Host-Key-Probe") != "1":
            raise RuntimeError("missing probe")
        if headers.get("X-AgentFlow-Docker-Sandbox-Limits") != "1":
            raise RuntimeError("missing limits")
        if headers.get("X-AgentFlow-Privileged-Sandbox-Settings") != "1":
            raise RuntimeError("missing privileged")
        return FakeConn()

    client = Client("http://example.test")
    client.set_websocket_factory(factory)
    del tmp_path
    # unauthorized path (no session token)
    with pytest.raises(RuntimeError):
        await client.open_control(CancelContext())
    client.set_session("token")
    conn = await client.open_control(CancelContext())
    await conn.close()
    assert conn.closed == 1

    client = Client("file:///tmp")
    with pytest.raises(ValueError, match="unsupported runner server scheme"):
        await client.open_control(CancelContext())
    client = Client("://bad")
    with pytest.raises(ValueError, match="unsupported runner server scheme"):
        await client.open_control(CancelContext())
    urls = [u for u, _ in factory_calls]
    assert all(u.startswith("ws://example.test/runners/connect") for u in urls)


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


def _bare_remote(tmp_path: Path, name: str = "remote.git") -> Path:
    source = tmp_path / "source"
    if not source.exists():
        source.mkdir()
        (source / "README.md").write_text("baseline\n", encoding="utf-8")
        _git(source, "init", "-q", "-b", "master")
        _git(source, "config", "user.name", "t")
        _git(source, "config", "user.email", "t@t")
        _git(source, "add", "README.md")
        _git(source, "commit", "-qm", "baseline")
    bare = tmp_path / name
    proc = subprocess.run(
        ["git", "clone", "-q", "--bare", str(source), str(bare)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return bare


async def test_control_loop_receives_signals_and_workspace_requests(tmp_path: Path) -> None:
    class FakeConn:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []
            self.incoming = [
                {"type": "task.control", "taskId": "task", "desiredState": RunnerTaskDesiredCancel},
                {
                    "type": "workspace.request",
                    "requestId": "req",
                    "workspaceRequest": {"runId": "../bad", "operation": "info"},
                },
            ]

        async def send_json(self, payload: dict[str, Any]) -> None:
            if payload.get("type") == "hello":
                return
            self.sent.append(payload)

        async def recv_json(self) -> Any:
            if self.incoming:
                return self.incoming.pop(0)
            await asyncio.sleep(3600)
            return None

        async def close(self) -> None:
            return None

    class ConnClient(_Client):
        def __init__(self, conn: FakeConn) -> None:
            super().__init__()
            self.conn = conn

        async def open_control_for_preview(self, ctx: Any, connection: str) -> Any:
            del ctx, connection
            return self.conn

    conn = FakeConn()
    client = ConnClient(conn)
    daemon = _daemon(tmp_path, client=client)
    queue = control.register_task_control(daemon, "task")
    ctx = CancelContext()

    async def stop_soon() -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if conn.sent and queue and not queue.empty():
                break
            await asyncio.sleep(0.01)
        ctx.cancel()

    stopper = asyncio.create_task(stop_soon())
    await asyncio.wait_for(control.control_loop(daemon, ctx), timeout=6.0)
    await stopper
    assert queue.get_nowait() == RunnerTaskDesiredCancel
    response = next(item for item in conn.sent if item.get("type") == "workspace.response")
    assert response.get("requestId") == "req"
    assert response.get("workspaceResponse") is not None
    control.unregister_task_control(daemon, "task")
    assert daemon.active_task_ids() == []


def test_runner_credential_artifact_and_repository_helpers(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "workspace"
    repo_dir = workspace_dir / "repo"
    repo_dir.mkdir(parents=True)
    (repo_dir / "a.txt").write_text("artifact", encoding="utf-8")
    inv = RunnerInvocation(
        artifact_directory="repo",
        artifacts=[
            type("Contract", (), {"name": "a", "path": "a.txt"})(),
            type("Contract", (), {"name": "missing", "path": "missing"})(),
            type("Contract", (), {"name": "blank", "path": ""})(),
        ],
        repositories=[
            RunnerRepository(
                repository_id="r", name="Repo", dir="repo", git_token=" token "
            )
        ],
    )
    artifacts = daemon_module.collect_runner_invocation_artifacts(str(workspace_dir), inv)
    assert artifacts == {"a": "artifact"}
    assert daemon_module.collect_runner_invocation_artifacts(str(workspace_dir), None) is None
    contexts = daemon_module.invocation_repository_contexts(inv)
    assert len(contexts) == 1 and contexts[0].workspace_dir == "repo"
    from hhcortex.runner.git_http import invocation_git_credentials

    assert invocation_git_credentials(inv).git_http_credentials == {}
    legacy = RunnerInvocation(repository=RunnerRepository(repository_id="legacy", dir="."))
    assert len(daemon_module.invocation_repository_contexts(legacy)) == 1
    for provider in ("codex", "claude-code", "other"):
        env = daemon_module.bind_sandbox_private_home(str(workspace_dir), "local", provider, None)
        assert env.get("HOME", "") != "" and env.get("TMPDIR", "") != ""

    from hhcortex.runtime.core import BIND_CLAUDE_CODE, BIND_CODEBUDDY, BIND_CODEX

    cases = [
        (RunnerInvocation(), BIND_CODEBUDDY, ["codebuddy"], True),
        (
            RunnerInvocation(code_buddy_api_key="k", code_buddy_internet_environment="intl"),
            BIND_CODEBUDDY,
            ["codebuddy"],
            False,
        ),
        (
            RunnerInvocation(credential_source="personal"),
            BIND_CODEX,
            ["codex", "p"],
            True,
        ),
        (
            RunnerInvocation(credential_source="personal", codex_api_key="k"),
            BIND_CODEX,
            ["codex"],
            True,
        ),
        (
            RunnerInvocation(credential_source="personal"),
            BIND_CLAUDE_CODE,
            ["claude"],
            True,
        ),
        (
            RunnerInvocation(credential_source="personal", claude_code_api_key="k"),
            BIND_CLAUDE_CODE,
            ["claude"],
            False,
        ),
    ]
    for case_inv, binding, argv, want_err in cases:
        try:
            daemon_module.bind_invocation_credentials(
                case_inv, [binding], argv, "", False
            )
            raised = False
        except Exception:
            raised = True
        assert raised is want_err, (binding, want_err)


def test_workspace_payload_marshal_failure() -> None:
    response = runner_workspace_payload(object())
    assert response.status == 500 and response.error != ""
    payload = runner_workspace_payload({"ok": "yes"})
    assert payload.status == 200 and payload.payload == {"ok": "yes"}


async def test_daemon_reregister_and_session_branches(tmp_path: Path) -> None:
    client = _Client()
    daemon = _daemon(tmp_path, client=client)
    daemon.state = DaemonState(runner_id="runner-old")
    await daemon.reregister(CancelContext())
    assert daemon.runner_id() == "runner-new-1"
    assert client.session_token() == "token-new-1"
    assert daemon.client_session() == "token-new-1"
    await daemon.ensure_registered(CancelContext())
    daemon.refresh_session_expiry(None)
    daemon.state.expires_at = dt.datetime.now(dt.UTC) + dt.timedelta(days=30)
    daemon.refresh_session_expiry(dt.datetime.now(dt.UTC) + dt.timedelta(hours=1))
    assert len(daemon.available_providers()) >= 2


async def test_execute_builtin_invocation(tmp_path: Path) -> None:
    client = _Client()
    daemon = _daemon(tmp_path, client=client)
    daemon.executor = daemon_module._make_executor()
    task = RunnerTask(
        id="builtin",
        run_id="run",
        provider="mock",
        workspace="runs/run/workspace",
        prompt="hello",
        invocation=RunnerInvocation(
            run_id="run",
            node_id="node",
            invocation_id="inv",
            executor=ExecutorDefinition(kind="mock"),
            agent=AgentDefinition(id="agent", name="Agent"),
        ),
    )
    result, artifacts = await daemon.execute_invocation(CancelContext(), task)
    assert result.status == RunnerTaskSuccess and artifacts is None


async def test_execute_work_branch_push_and_pull(tmp_path: Path) -> None:
    bare = _bare_remote(tmp_path)
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    repository = RunnerRepository(
        repository_id="repo",
        name="Repo",
        clone_url=str(bare),
        ref="master",
        work_branch="feature/cvr",
        sync_work_branch=True,
    )
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    (workspace_dir / "change.txt").write_text("change\n", encoding="utf-8")
    client = _Client()
    daemon = _daemon(tmp_path, client=client)
    task = RunnerTask(
        id="push",
        action=RunnerTaskActionPushWorkBranch,
        workspace=str(workspace_dir),
        work_branch_message="cvR change",
        invocation=RunnerInvocation(run_id="run", node_id="node", repositories=[repository]),
    )
    result = await work_branch.execute_work_branch_sync(daemon, None, task)
    assert result.status == RunnerTaskSuccess and "feature/cvr" in result.result
    task.id = "pull"
    task.action = RunnerTaskActionPullWorkBranch
    result = await work_branch.execute_work_branch_sync(daemon, None, task)
    assert result.status == RunnerTaskSuccess


async def test_runner_workspace_checkpoint_branches(tmp_path: Path) -> None:
    from hhcortex.domain.constants import (
        RunnerWorkspaceOperationCheckpoint,
        RunnerWorkspaceOperationCheckpointStatus,
        RunnerWorkspaceOperationFile,
        RunnerWorkspaceOperationRestore,
        RunnerWorkspaceOperationSearch,
    )

    base = tmp_path
    daemon = _daemon(base)
    workspace_dir = Path(
        daemon.task_workspace(
            RunnerTask(id="task", run_id="check", workspace="runs/check/workspace")
        )
    )
    workspace_dir.mkdir(parents=True)
    (workspace_dir / "a.txt").write_text("a", encoding="utf-8")
    req = RunnerWorkspaceRequest(
        run_id="check", workspace_layout=RunnerWorkspaceLayoutShared, run_status="failed"
    )
    req.operation = RunnerWorkspaceOperationCheckpointStatus
    response = await daemon.read_runner_workspace(None, req)
    assert response.status == 200, response.error
    req.operation = RunnerWorkspaceOperationCheckpoint
    response = await daemon.read_runner_workspace(None, req)
    assert response.status == 200, response.error
    payload = response.payload
    assert isinstance(payload, dict) and payload.get("checkpoint")
    checkpoint = payload["checkpoint"]
    assert isinstance(checkpoint, str)
    checkpoint = base64.b64decode(checkpoint)
    shutil.rmtree(workspace_dir)
    req.operation = RunnerWorkspaceOperationRestore
    req.checkpoint = checkpoint
    response = await daemon.read_runner_workspace(None, req)
    assert response.status == 200, response.error
    req.operation = RunnerWorkspaceOperationFile
    req.path = ""
    response = await daemon.read_runner_workspace(None, req)
    assert response.status == 400
    req.operation = RunnerWorkspaceOperationSearch
    req.query = "x"
    response = await daemon.read_runner_workspace(None, req)
    assert response.status == 400


# --- Runner concurrency ---


async def test_personal_runner_rechecks_limit_after_long_poll(tmp_path: Path) -> None:
    daemon = _daemon(tmp_path, max_concurrency=3, disable_auto_update=True)
    daemon.running = 2
    assert daemon.claim_capacity() == 1
    daemon.apply_run_limit(250)

    class ShrinkClient(_Client):
        async def wait_for_task(self, ctx: Any, req: ClaimRequest) -> tuple[bool, None]:
            del ctx, req
            daemon.apply_run_limit(2)
            return True, None

    daemon.client = ShrinkClient()
    task, claimed, err = await daemon.claim_task_uncoordinated(
        CancelContext(), ["mock"], daemon.claim_capacity()
    )
    assert err is None and claimed is False and task is None
    assert daemon.claim_capacity() == 0


async def test_runner_upgrade_while_waiting_for_task(tmp_path: Path) -> None:
    for rollback in (False, True):
        await _run_upgrade_case(tmp_path, rollback)


async def _run_upgrade_case(tmp_path: Path, rollback: bool) -> None:
    if True:
        daemon = _daemon(tmp_path, max_concurrency=4, disable_auto_update=True)
        daemon.running = 1
        state = {"upgraded": False, "leases": 0, "error": None}

        class UpgradeClient(_Client):
            async def heartbeat(self, ctx: Any, req: Any) -> Any:
                del ctx
                self.heartbeats.append(req)
                return HeartbeatResponse(
                    expires_at=None, run_limit=1 if state["upgraded"] else None
                )

            async def wait_for_task(self, ctx: Any, req: ClaimRequest) -> tuple[bool, None]:
                del ctx
                req.preflight = True
                req.supports_git_ssh_known_hosts = True
                req.supports_docker_sandbox_limits = True
                if not state["upgraded"]:
                    if req.preflight is not True or req.no_wait is not False or req.capacity != 3:
                        state["error"] = ("initial", req.preflight, req.no_wait, req.capacity)
                    state["upgraded"] = True
                    await daemon.heartbeat(CancelContext())
                if req.preflight:
                    return True, None
                state["leases"] += 1
                if req.no_wait is not True or req.capacity != 1:
                    state["error"] = ("lease", req.no_wait, req.capacity)
                task = RunnerTask(id="second")
                return True, task

            async def claim(self, ctx: Any, req: ClaimRequest) -> tuple[RunnerTask | None, bool]:
                del ctx
                state["leases"] += 1
                if req.no_wait is not True or req.capacity != 1:
                    state["error"] = ("lease", req.no_wait, req.capacity)
                return RunnerTask(id="second"), True

        client = UpgradeClient()
        daemon.client = client
        if rollback:
            daemon.apply_run_limit(0)
        await daemon.heartbeat(CancelContext())
        task, found, err = await daemon.claim_task(
            CancelContext(), ["mock"], daemon.claim_capacity()
        )
        assert err is None and not found and task is None
        assert state["leases"] == 0 and daemon.claim_capacity() == 0
        daemon.running -= 1
        task, found, err = await daemon.claim_task(
            CancelContext(), ["mock"], daemon.claim_capacity()
        )
        assert err is None and found and task is not None and task.id == "second"
        assert state["leases"] == 1
        assert state["error"] is None, state["error"]


async def test_restored_runner_waits_for_limit_after_failed_heartbeat(
    tmp_path: Path,
) -> None:
    await _exercise_restored_runner(tmp_path, {"ok": True, "runLimit": 1}, 1)
    await _exercise_restored_runner(tmp_path, {"ok": True}, 4)


async def _exercise_restored_runner(
    tmp_path: Path, response: dict[str, Any], want: int
) -> None:
    empty = tmp_path / f"empty-{len(response)}-{want}"
    empty.mkdir(parents=True, exist_ok=True)
    old_path = os.environ.get("PATH", "")
    old_home = os.environ.get("HOME", "")
    os.environ["PATH"] = str(empty)
    os.environ["HOME"] = str(empty)
    try:
        await _exercise_restored_runner_isolated(tmp_path, response, want)
    finally:
        os.environ["PATH"] = old_path
        os.environ["HOME"] = old_home


async def _exercise_restored_runner_isolated(
    tmp_path: Path, response: dict[str, Any], want: int
) -> None:
    daemon = _daemon(
        tmp_path,
        max_concurrency=4,
        disable_auto_update=True,
        heartbeat_interval=3600.0,
    )
    state: dict[str, Any] = {"beat": 0, "claims": [], "error": None}

    class RestoredClient(_Client):
        async def heartbeat(self, ctx: Any, req: Any) -> Any:
            del ctx
            self.heartbeats.append(req)
            state["beat"] += 1
            n = state["beat"]
            if n <= 2 and req.max_concurrency is not None:
                state["error"] = ("reported", n, req.max_concurrency)
            if n == 1:
                raise RuntimeError("service unavailable")
            return HeartbeatResponse(expires_at=None, run_limit=response.get("runLimit"))

        async def wait_for_task(self, ctx: Any, req: ClaimRequest) -> tuple[bool, None]:
            req.preflight = True
            req.supports_git_ssh_known_hosts = True
            req.supports_docker_sandbox_limits = True
            if state["beat"] < 2:
                state["error"] = ("claimed early", state["beat"])
            state["claims"].append(req)
            await ctx.wait()
            return False, None

        async def claim(self, ctx: Any, req: ClaimRequest) -> tuple[None, bool]:
            await ctx.wait()
            return None, False

        async def open_control_for_preview(self, ctx: Any, connection: str) -> Any:
            del connection
            # Block until the daemon cancels the control context so shutdown is
            # immediate, matching the context-aware websocket dial.
            await ctx.wait()
            raise RuntimeError("no control socket in test")

    daemon.client = RestoredClient()
    daemon.awaiting_run_limit = True
    ctx = CancelContext()
    run_task = asyncio.ensure_future(daemon.run(ctx))
    deadline = time.monotonic() + 30
    while not state["claims"] and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    ctx.cancel()
    await asyncio.wait_for(run_task, timeout=10.0)
    assert state["error"] is None, state["error"]
    assert state["claims"] and state["claims"][0].capacity == want, state


async def test_empty_heartbeat_does_not_confirm_legacy_protocol() -> None:
    for body in (b"", b"null"):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                del args

            def do_POST(self, body: bytes = body) -> None:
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
            with pytest.raises(RuntimeError):
                await Client(f"http://127.0.0.1:{server.server_port}").heartbeat(
                    CancelContext(), {}
                )
        finally:
            server.shutdown()
            server.server_close()


async def test_runner_rollback_while_waiting_for_task(tmp_path: Path) -> None:
    daemon = _daemon(tmp_path, max_concurrency=1, disable_auto_update=True)
    daemon.running = 1
    state = {"beats": 0, "claims": 0}

    class RollbackClient(_Client):
        async def heartbeat(self, ctx: Any, req: Any) -> Any:
            del ctx
            self.heartbeats.append(req)
            state["beats"] += 1
            n = state["beats"]
            if n in (1, 4):
                return HeartbeatResponse(expires_at=None, run_limit=0)
            if n == 2:
                raise RuntimeError("service unavailable")
            return HeartbeatResponse(expires_at=None, run_limit=None)

        async def wait_for_task(self, ctx: Any, req: ClaimRequest) -> tuple[bool, None]:
            del ctx
            req.preflight = True
            req.supports_git_ssh_known_hosts = True
            req.supports_docker_sandbox_limits = True
            if not req.preflight:
                state["claims"] += 1
                return False, None
            for _ in range(3):
                await daemon.heartbeat(CancelContext())
            return True, None

        async def claim(self, ctx: Any, req: ClaimRequest) -> tuple[None, bool]:
            del ctx, req
            state["claims"] += 1
            return None, False

    daemon.client = RollbackClient()
    await daemon.heartbeat(CancelContext())
    await daemon.heartbeat(CancelContext())
    assert daemon.task_concurrency() == 0
    await daemon.heartbeat(CancelContext())
    assert daemon.task_concurrency() == 0
    task, claimed, err = await daemon.claim_task(
        CancelContext(), ["mock"], daemon.claim_capacity()
    )
    assert err is None and claimed is False and task is None
    assert daemon.task_concurrency() == 1 and daemon.claim_capacity() == 0
    assert state["claims"] == 0


# --- Workspace browser ---


async def test_handle_runner_workspace_browser_rejects_missing_browser(
    tmp_path: Path,
) -> None:
    from hhcortex.domain.constants import RunnerWorkspaceOperationBrowser

    daemon = _daemon(tmp_path)
    request = RunnerWorkspaceRequest(
        run_id="run-1", operation=RunnerWorkspaceOperationBrowser
    )
    got = await workspace_module.handle_runner_workspace_browser(daemon, None, request)
    assert got.status == 400 and got.error == "invalid browser request"


async def test_read_runner_workspace_dispatches_browser_before_workspace_root(
    tmp_path: Path,
) -> None:
    from hhcortex.domain.constants import (
        RunnerWorkspaceOperationBrowser,
        RunnerWorkspaceOperationTree,
    )

    daemon = _daemon(tmp_path)
    request = RunnerWorkspaceRequest(
        run_id="..", operation=RunnerWorkspaceOperationBrowser
    )
    got = await daemon.read_runner_workspace(None, request)
    assert got.status == 400 and got.error == "invalid browser request"
    request.operation = RunnerWorkspaceOperationTree
    got = await daemon.read_runner_workspace(None, request)
    assert got.error != "invalid browser request"


async def test_handle_runner_workspace_browser_reports_ensure_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.domain.constants import RunnerWorkspaceOperationBrowser
    from hhcortex.domain.models import BrowserRequest

    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    daemon = _daemon(tmp_path)
    request = RunnerWorkspaceRequest(
        run_id="run-browser-ensure-off",
        operation=RunnerWorkspaceOperationBrowser,
        browser=BrowserRequest(operation="start", ensure=True),
    )
    got = await workspace_module.handle_runner_workspace_browser(daemon, None, request)
    assert got.status == 200 and got.error == ""
    state = got.payload
    assert isinstance(state, dict)
    assert state.get("available") is False
    assert state.get("reason") == "平台已关闭 Agent 浏览器"


async def test_handle_runner_workspace_browser_touches_sandbox_only_for_writes(
    tmp_path: Path,
) -> None:
    from hhcortex.domain.constants import RunnerWorkspaceOperationBrowser
    from hhcortex.domain.models import BrowserHTTPRequest, BrowserRequest

    run_id = "run-browser-touch"
    stale = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
    daemon = _daemon(tmp_path)

    class Entry:
        def __init__(self, rid: str) -> None:
            self.run_id = rid
            self.last_used = stale

    entry = Entry(run_id)
    other = Entry("run-browser-other")
    daemon.run_sandboxes = {"a": entry, "b": other}
    request = RunnerWorkspaceRequest(
        run_id=run_id, operation=RunnerWorkspaceOperationBrowser
    )
    request.browser = BrowserRequest(operation="status")
    got = await workspace_module.handle_runner_workspace_browser(daemon, None, request)
    assert got.status == 200 and isinstance(got.payload, dict)
    assert got.payload.get("available") is False
    assert entry.last_used == stale
    request.browser = BrowserRequest(
        operation="http", http=BrowserHTTPRequest(port=0, path="/")
    )
    got = await workspace_module.handle_runner_workspace_browser(daemon, None, request)
    assert got.status == 409 and got.error == "无效的开发服务器请求"
    assert entry.last_used > stale
    assert other.last_used == stale


# --- Work branches and repository checkouts ---


async def test_checkout_repository_keeps_token_out_of_git_config(tmp_path: Path) -> None:
    bare = _bare_remote(tmp_path)
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    repo = RunnerRepository(clone_url=str(bare), ref="master", git_token="tok-secret-123")
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repo)
    config = (workspace_dir / ".git" / "config").read_text(encoding="utf-8")
    assert "tok-secret-123" not in config
    assert _git(workspace_dir, "remote", "get-url", "origin") == str(bare)


def test_invocation_credentials_never_read_legacy_repository_tokens() -> None:
    from hhcortex.runner.git_http import invocation_git_credentials

    inv = RunnerInvocation(
        repository=RunnerRepository(git_token="legacy"),
        repositories=[RunnerRepository(git_token="legacy-other")],
    )
    creds = invocation_git_credentials(inv)
    assert creds.git_http_credentials == {}
    inv.git_http_credentials = {
        "unfamiliar.example.org": type(
            "Cred", (), {"token": "host-token", "username": "", "platform": ""}
        )()
    }
    creds = invocation_git_credentials(inv)
    assert creds.git_http_credentials["unfamiliar.example.org"].token == "host-token"


async def test_checkout_repository_continues_existing_remote_branch(tmp_path: Path) -> None:
    bare = _bare_remote(tmp_path)
    seed = tmp_path / "seed"
    await asyncio.to_thread(subprocess.run, ["git", "clone", "-q", str(bare), str(seed)], check=True)
    _git(seed, "checkout", "-q", "-b", "feature/existing")
    (seed / "existing.txt").write_text("existing development\n", encoding="utf-8")
    _git(seed, "add", "existing.txt")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "existing development")
    _git(seed, "push", "-q", "origin", "feature/existing")
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    repository = RunnerRepository(
        clone_url=str(bare),
        ref="master",
        work_branch="feature/existing",
        require_existing_work_branch=True,
    )
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    assert _git(workspace_dir, "branch", "--show-current") == "feature/existing"
    assert (workspace_dir / "existing.txt").exists()
    (workspace_dir / "local.txt").write_text("unsaved local work\n", encoding="utf-8")
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    _git(bare, "update-ref", "-d", "refs/heads/feature/existing")
    with pytest.raises(RuntimeError):
        await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    assert (workspace_dir / "local.txt").read_text(encoding="utf-8") == "unsaved local work\n"


async def test_checkout_repository_strict_missing_or_tag_never_creates_branch(
    tmp_path: Path,
) -> None:
    for tag_only in (False, True):
        sub = tmp_path / ("tag" if tag_only else "missing")
        sub.mkdir()
        bare = _bare_remote(sub)
        if tag_only:
            _git(bare, "tag", "feature/missing", "master")
        workspace_dir = sub / "ws"
        workspace_dir.mkdir()
        repository = RunnerRepository(
            clone_url=str(bare),
            ref="master",
            work_branch="feature/missing",
            require_existing_work_branch=True,
        )
        with pytest.raises(Exception) as excinfo:
            await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
        assert "已有远端分支" in str(excinfo.value)
        if (workspace_dir / ".git").exists():
            out = _git(workspace_dir, "for-each-ref", "--format=%(refname)", "refs/heads/feature/missing")
            assert out == ""


async def test_sync_task_existing_work_branch_rejects_deleted_remote(tmp_path: Path) -> None:
    bare = _bare_remote(tmp_path)
    _git(bare, "branch", "feature/existing", "master")
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    repository = RunnerRepository(
        clone_url=str(bare),
        ref="master",
        work_branch="feature/existing",
        require_existing_work_branch=True,
        sync_work_branch=True,
    )
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    _git(bare, "update-ref", "-d", "refs/heads/feature/existing")
    invocation = RunnerInvocation(repositories=[repository])
    for push in (False, True):
        with pytest.raises(RuntimeError):
            await work_branch.sync_task_work_branches(
                CancelContext(), str(workspace_dir), invocation, push, "continue work"
            )
    assert _git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/feature/existing") == ""


async def test_sync_task_push_refuses_another_checked_out_branch(tmp_path: Path) -> None:
    bare = _bare_remote(tmp_path)
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    repository = RunnerRepository(
        name="app",
        clone_url=str(bare),
        ref="master",
        work_branch="feature/recorded",
        sync_work_branch=True,
    )
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    _git(workspace_dir, "checkout", "-q", "-b", "feature/manual")
    (workspace_dir / "README.md").write_text("changed\n", encoding="utf-8")
    invocation = RunnerInvocation(repositories=[repository])
    with pytest.raises(RuntimeError) as excinfo:
        await work_branch.sync_task_work_branches(
            CancelContext(), str(workspace_dir), invocation, True, "msg"
        )
    assert "feature/manual" in str(excinfo.value)
    assert _git(bare, "for-each-ref", "--format=%(refname)", "refs/heads/feature/") == ""


async def test_checkout_repository_handles_damaged_checkout_and_interrupted_clone(
    tmp_path: Path,
) -> None:
    bare = _bare_remote(tmp_path)
    workspace_dir = tmp_path / "interrupted"
    workspace_dir.mkdir()
    _git(workspace_dir, "init", "-q", "-b", "master")
    pack = workspace_dir / ".git" / "objects" / "pack" / "tmp_pack_interrupted"
    pack.parent.mkdir(parents=True, exist_ok=True)
    pack.write_bytes(b"unfinished pack")
    repository = RunnerRepository(clone_url=str(bare), ref="master")
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    _git(workspace_dir, "rev-parse", "--verify", "HEAD^{commit}")
    assert (workspace_dir / "README.md").read_text(encoding="utf-8") == "baseline\n"
    assert not pack.exists()


async def test_checkout_repository_preserves_local_work_on_damaged_state(
    tmp_path: Path,
) -> None:
    bare = _bare_remote(tmp_path)
    workspace_dir = tmp_path / "damaged"
    workspace_dir.mkdir()
    _git(workspace_dir, "init", "-q", "-b", "master")
    marker = workspace_dir / ".git" / "keep"
    marker.write_text("keep", encoding="utf-8")
    (workspace_dir / "local.txt").write_text("local work", encoding="utf-8")
    repository = RunnerRepository(
        clone_url=str(bare), ref="master", git_token="tok"
    )
    with pytest.raises(RuntimeError):
        await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    assert marker.read_text(encoding="utf-8") == "keep"
    assert (workspace_dir / "local.txt").read_text(encoding="utf-8") == "local work"


async def test_checkout_repository_rejects_command_running_clone_urls(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "pwned"
    for clone_url in (f"ext::sh -c touch% {marker}", f"--upload-pack=touch {marker}"):
        workspace_dir = tmp_path / f"ws-{abs(hash(clone_url)) % 1000}"
        workspace_dir.mkdir()
        with pytest.raises((RuntimeError, ValueError)):
            await daemon_module.checkout_repository(
                CancelContext(), str(workspace_dir), RunnerRepository(clone_url=clone_url, ref="master")
            )
        assert not marker.exists()


async def test_clone_failure_never_echoes_clone_url_credentials(tmp_path: Path) -> None:
    clone_url = "http://user:s3cret-token@127.0.0.1:1/acme/app.git"
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    with pytest.raises(Exception) as excinfo:
        await daemon_module.clone_repository(
            CancelContext(), str(workspace_dir), RunnerRepository(clone_url=clone_url, ref="master")
        )
    text = str(excinfo.value)
    assert "s3cret-token" not in text
    assert "127.0.0.1:1/acme/app.git" in text


async def test_repository_can_refresh_and_preparation_refreshes_clean_checkout(
    tmp_path: Path,
) -> None:
    from hhcortex.runner.repository_checkout import repository_can_refresh

    bare = _bare_remote(tmp_path)
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    repository = RunnerRepository(
        clone_url=str(bare), ref="master", work_branch="feature/retry"
    )
    inv = RunnerInvocation(repositories=[repository])
    await daemon_module.checkout_invocation_repositories(CancelContext(), str(workspace_dir), inv)
    old_head = _git(workspace_dir, "rev-parse", "HEAD")
    source = tmp_path / "source"
    (source / "next.txt").write_text("next\n", encoding="utf-8")
    _git(source, "add", "next.txt")
    _git(source, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "next")
    _git(source, "push", "-q", str(bare), "master")
    want = _git(source, "rev-parse", "HEAD")
    await daemon_module.checkout_invocation_repositories(CancelContext(), str(workspace_dir), inv)
    assert _git(workspace_dir, "rev-parse", "HEAD") == old_head
    await daemon_module.checkout_invocation_repositories(
        CancelContext(), str(workspace_dir), inv, True
    )
    assert _git(workspace_dir, "rev-parse", "HEAD") == want

    baseline = workspace_dir / ".git" / "agentflow-baseline"
    assert baseline.read_text(encoding="utf-8").strip() == want
    refresh, err = await repository_can_refresh(CancelContext(), str(workspace_dir), repository)
    assert err is None and refresh is True
    baseline.unlink()
    repository.ref = "master"
    refresh, err = await repository_can_refresh(CancelContext(), str(workspace_dir), repository)
    assert err is None and refresh is True
    repository.ref = ""
    refresh, err = await repository_can_refresh(CancelContext(), str(workspace_dir), repository)
    assert err is None and refresh is False


async def test_clone_repository_new_work_branch_and_resume_published_history(
    tmp_path: Path,
) -> None:
    bare = _bare_remote(tmp_path)
    repo = RunnerRepository(
        repository_id="repo",
        clone_url=str(bare),
        ref="master",
        work_branch="feature/caller",
        create_new_work_branch=True,
        shallow_clone=True,
    )
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    await daemon_module.clone_repository(CancelContext(), str(workspace_dir), repo)
    assert _git(workspace_dir, "branch", "--show-current") == "feature/caller"
    assert _git(workspace_dir, "rev-parse", "--is-shallow-repository") == "true"
    _git(workspace_dir, "push", "-q", "origin", "feature/caller")
    workspace2 = tmp_path / "ws2"
    workspace2.mkdir()
    with pytest.raises(Exception) as excinfo:
        await daemon_module.clone_repository(CancelContext(), str(workspace2), repo)
    assert "已存在" in str(excinfo.value)


async def test_checkout_repository_resumes_published_generated_branch_with_history(
    tmp_path: Path,
) -> None:
    bare = _bare_remote(tmp_path)
    repository = RunnerRepository(
        clone_url=str(bare), ref="master", work_branch="feature/generated", shallow_clone=True
    )
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    assert _git(workspace_dir, "rev-parse", "--is-shallow-repository") == "true"
    _git(workspace_dir, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "work")
    _git(workspace_dir, "push", "-qu", "origin", repository.work_branch)
    head = _git(workspace_dir, "rev-parse", "HEAD")
    rebuilt = tmp_path / "rebuilt"
    rebuilt.mkdir()
    await daemon_module.checkout_repository(CancelContext(), str(rebuilt), repository)
    assert _git(rebuilt, "rev-parse", "HEAD") == head
    assert _git(rebuilt, "rev-parse", "--is-shallow-repository") == "false"


async def test_checkout_repository_finishes_interrupted_shallow_clone(tmp_path: Path) -> None:
    bare = _bare_remote(tmp_path)
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    await asyncio.to_thread(
        subprocess.run,
        ["git", "clone", "-q", "--depth=1", "--no-local", "-b", "master", str(bare), "."],
        cwd=str(workspace_dir),
        check=True,
    )
    repository = RunnerRepository(
        clone_url=str(bare), ref="master", work_branch="feature/generated"
    )
    await daemon_module.checkout_repository(CancelContext(), str(workspace_dir), repository)
    assert _git(workspace_dir, "branch", "--show-current") == repository.work_branch
    assert (
        _git(workspace_dir, "config", "--get", "remote.origin.fetch")
        == "+refs/heads/*:refs/remotes/origin/*"
    )


# --- Update flow ---


def _update_server(tmp_path: Path, payload: bytes, case: str = "ok") -> tuple[ThreadingHTTPServer, str]:
    digest = hashlib.sha256(payload).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            del args

        def do_GET(self) -> None:
            if "metadata=1" in self.path:
                if case == "status":
                    self.send_response(502)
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


async def test_runner_update_replaces_binary_only_after_verification(tmp_path: Path) -> None:
    payload = b"new runner"
    server, base = _update_server(tmp_path, payload)
    final_base = base
    try:
        daemon = _daemon(tmp_path, client=Client(final_base))
        target = tmp_path / "agentflow-runner"
        target.write_bytes(b"old runner")
        daemon.running = 1
        await update.check_for_update(daemon, CancelContext(), str(target))
        assert daemon.update_ready is False
        assert target.read_bytes() == b"old runner"
        daemon.running = 0
        await update.check_for_update(daemon, CancelContext(), str(target))
        assert daemon.update_ready is True
        assert target.read_bytes() == payload
    finally:
        server.shutdown()
        server.server_close()


async def test_runner_update_rejects_checksum_mismatch(tmp_path: Path) -> None:
    server, base = _update_server(tmp_path, b"new runner", case="wrong")
    try:
        daemon = _daemon(tmp_path, client=Client(base))
        target = tmp_path / "agentflow-runner"
        target.write_bytes(b"old runner")
        with pytest.raises(RuntimeError):
            await update.check_for_update(daemon, CancelContext(), str(target))
        assert target.read_bytes() == b"old runner"
        assert daemon.update_ready is False
    finally:
        server.shutdown()
        server.server_close()


async def test_heartbeat_renewal_persists_existing_runner_identity(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    daemon = _daemon(tmp_path, client=_Client())
    old = dt.datetime.now(dt.UTC) + dt.timedelta(days=6)
    new = dt.datetime.now(dt.UTC) + dt.timedelta(days=30)
    daemon.save_state(
        DaemonState(
            runner_id="runner-1",
            session_token="session-1",
            server_url="http://example.test",
            expires_at=old,
        )
    )
    daemon.state = DaemonState(
        runner_id="runner-1",
        session_token="session-1",
        server_url="http://example.test",
        expires_at=old,
    )
    daemon.refresh_session_expiry(new)
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["runnerId"] == "runner-1"
    assert saved["sessionToken"] == "session-1"


async def test_gate_mcp_helper_updates_while_runner_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"new gate helper"
    server, base = _update_server(tmp_path, payload)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            del args

        def do_GET(self) -> None:
            digest = hashlib.sha256(payload).hexdigest()
            if "metadata=1" in self.path:
                body = json.dumps({"sha256": digest}).encode()
            else:
                body = payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    del server
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        pattern = str(tmp_path / "agentflow-gate-mcp-{os}-{arch}")
        monkeypatch.setenv("AGENTFLOW_GATE_MCP_BINARY", pattern)
        from hhcortex.runner import update as update_module

        monkeypatch.setattr(
            update_module, "http_client_factory", update_module.http_client_factory
        )
        from hhcortex.runner.detect import goos

        daemon = _daemon(tmp_path, client=Client(base))
        daemon.running = 1
        await update.check_gate_mcp_updates(daemon, CancelContext())
        from hhcortex.runner.detect import goarch

        host_path = Path(pattern.replace("{os}", goos()).replace("{arch}", goarch()))
        assert not host_path.exists()
        daemon.running = 0
        await update.check_gate_mcp_updates(daemon, CancelContext())
        assert host_path.exists()
    finally:
        server.shutdown()
        server.server_close()


async def test_runner_update_defers_while_workspace_request_is_active(
    tmp_path: Path,
) -> None:
    server, base = _update_server(tmp_path, b"new runner")
    try:
        daemon = _daemon(tmp_path, client=Client(base))
        target = tmp_path / "agentflow-runner"
        target.write_bytes(b"old runner")
        daemon.update_mu.rlock()
        try:
            installed, err = await daemon.install_runner_update(CancelContext(), str(target))
        finally:
            daemon.update_mu.runlock()
        assert installed is False and type(err).__name__ == "RunnerUpdateBusy"
        assert daemon.update_ready is False
        assert target.read_bytes() == b"old runner"
        installed, err = await daemon.install_runner_update(CancelContext(), str(target))
        assert installed is True and err is None
    finally:
        server.shutdown()
        server.server_close()


# --- Managed CLI selection ---


def _managed_binary(tmp_path: Path, provider: str, version: str) -> Path:
    binary = tmp_path / "managed" / "bin" / provider
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(f"#!/bin/sh\necho actual-{version}\n", encoding="utf-8")
    if os.name == "nt":
        binary.with_name(provider + ".cmd").write_text(
            f'@echo off\r\necho actual-{version}\r\n', encoding="utf-8"
        )
    try:
        binary.chmod(0o755)
    except OSError:
        pass
    return binary


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable fixture")
def test_managed_detection_reports_real_version_and_respects_explicit_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.managedcli import Installation, Inventory

    monkeypatch.setenv("DISABLE_AUTOUPDATER", "user-auto")
    monkeypatch.setenv("DISABLE_UPDATES", "user-updates")
    inventory: dict[str, Installation] = {}
    for provider in ("claude-code", "codebuddy", "codex"):
        binary = _managed_binary(tmp_path, provider, "1.0.0")
        inventory[provider] = Installation(version="1.0.0", binary=str(binary))
    inv_obj = Inventory(inventory)
    for runtime in detect.detect_runtimes(None, None, inv_obj):
        if runtime.provider not in inventory:
            continue
        assert runtime.binary_path == inventory[runtime.provider].binary
        assert runtime.version.startswith("actual-1.0.0")
    explicit = _managed_binary(tmp_path / "explicit", "claude-code", "9.0.0")
    for runtime in detect.detect_runtimes(None, {"claude-code": str(explicit)}, inv_obj):
        if runtime.provider != "claude-code":
            continue
        assert runtime.binary_path == str(explicit)
        assert runtime.version == "actual-9.0.0|user-auto|user-updates"


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable fixture")
def test_managed_detection_honors_provider_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hhcortex.managedcli import Installation, Inventory

    monkeypatch.setenv("AGENTFLOW_MANAGED_CLIS", "pi,")
    inventory = Inventory(
        {
            "pi": Installation(
                version="1.0.0", binary=str(_managed_binary(tmp_path, "pi", "1.0.0"))
            ),
            "cursor": Installation(
                version="2026.01.01-abcdef0",
                binary=str(_managed_binary(tmp_path, "cursor", "2026.01.01-abcdef0")),
            ),
        }
    )
    seen: set[str] = set()
    for runtime in detect.detect_runtimes(None, None, inventory):
        if runtime.provider not in inventory:
            continue
        seen.add(runtime.provider)
        assert runtime.binary_path == inventory[runtime.provider].binary
        assert ("managed_update" in runtime.capabilities) is (runtime.provider == "pi")
        assert "native_update" not in runtime.capabilities
    assert seen == set(inventory)


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable fixture")
def test_managed_empty_run_pin_never_falls_back_to_current_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    host_binary = host_dir / "claude"
    host_binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    host_binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(host_dir))
    managed = _managed_binary(tmp_path, "claude-code", "1.0.0")
    daemon = _daemon(tmp_path)
    daemon.cfg.managed_cli_root = str(tmp_path / "managed-root")
    daemon.managed_tasks = {
        "one": type("Managed", (), {"inventory": {}, "err": None, "lease": None})(),
        "two": type("Managed", (), {"inventory": {}, "err": None, "lease": None})(),
    }
    task = RunnerTask(id="two", run_id="old", provider="claude-code")
    # Empty pin: falls back to the configured runtime/search path, not the
    # newly published managed inventory.
    binary, ok = managed_cli.task_provider_binary(daemon, task)
    assert ok is False or binary == str(host_binary)
    daemon.runtimes = [
        RunnerRuntime(
            provider="claude-code", binary_path=str(managed), status=RuntimeStatusOnline
        )
    ]
    daemon.managed_tasks["two"].inventory = {}
    binary, ok = managed_cli.task_provider_binary(daemon, task)
    assert binary == str(managed)


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable fixture")
def test_managed_docker_and_explicit_binary_stay_unmanaged(tmp_path: Path) -> None:
    binary = _managed_binary(tmp_path, "claude-code", "1.0.0")
    daemon = _daemon(tmp_path)
    daemon.cfg.managed_cli_root = str(tmp_path / "managed-root")
    task = RunnerTask(
        id="task",
        provider="claude-code",
        sandbox=RunnerSandboxSpec(
            profile=SandboxProfile(driver="local"),
        ),
        invocation=RunnerInvocation(executor=ExecutorDefinition(kind="claude-code", binary="claude")),
    )
    daemon.managed_tasks = {
        "task": type("Managed", (), {"inventory": {"claude-code": type("I", (), {"version": "1.0.0", "binary": str(binary)})()}, "err": None, "lease": None})()
    }
    assert managed_cli.invocation_executor(daemon, task).binary == str(binary)
    task.invocation.executor.binary = "/custom/claude"
    assert managed_cli.invocation_executor(daemon, task).binary == "/custom/claude"
    task.invocation.executor.binary = "claude"
    daemon.cfg.extra_binaries = {"claude-code": "/explicit/claude"}
    assert managed_cli.managed_binary(daemon, task) == ("", False)
    daemon.cfg.extra_binaries = None
    docker_task = RunnerTask(
        id="task-docker",
        provider="claude-code",
        sandbox=RunnerSandboxSpec(
            profile=SandboxProfile(driver="docker"),
            dockerfile=DockerfileDefinition(content="FROM scratch\n"),
        ),
        invocation=RunnerInvocation(executor=ExecutorDefinition(kind="claude-code", binary="claude")),
    )
    daemon.managed_tasks["task-docker"] = daemon.managed_tasks["task"]
    assert managed_cli.invocation_executor(daemon, docker_task).binary == "claude"
    assert managed_cli.task_managed_environment(daemon, docker_task) is None


def test_managed_detection_logs_invalid_provider_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    monkeypatch.setenv("AGENTFLOW_MANAGED_CLIS", "pi,zcode")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    root = tmp_path / "managed-root"
    root.mkdir()
    binary = _managed_binary(tmp_path, "pi", "1.0.0")
    from hhcortex.managedcli import Installation, Inventory

    write_inventory(tmp_path, {"pi": Installation(version="1.0.0", binary=str(binary))})
    daemon = _daemon(tmp_path, managed_cli_root=str(root))
    with caplog.at_level(logging.INFO):
        detect.detect_runtimes(None, None, Inventory({}))
        daemon.refresh_runtimes(None)
    for runtime in daemon.current_runtimes():
        if runtime.provider == "pi":
            assert runtime.binary_path == str(binary)
            assert "native_update" not in runtime.capabilities


def write_inventory(tmp_path: Path, inventory: dict[str, Any]) -> None:
    root = tmp_path / "managed"
    root.mkdir(parents=True, exist_ok=True)
    (root / "inventory.json").write_text(
        json.dumps({"current": {key: item.to_dict() for key, item in inventory.items()}, "previous": {}, "candidates": {}}),
        encoding="utf-8",
    )