"""Conversation workspace checkpoint tests."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import os
import sys
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import text

from hhcortex import repo as repo_mod
from hhcortex.domain.constants import (
    ConversationWorkspaceWorkflowID,
    ExecutionModeRunner,
    RunKindWorkspace,
    RunnerStatusOnline,
    RunnerVersionConversationWorkspace,
    RunnerWorkspaceLayoutShared,
    RunnerWorkspaceOperationPrepare,
)
from hhcortex.domain.models import (
    BrowserRequest,
    NodeRun,
    RepositoryContext,
    Run,
    Runner,
    RunnerWorkspaceRequest,
    RunnerWorkspaceResponse,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from hhcortex.engine import Engine
from hhcortex.engine._common import is_zero_time
from hhcortex.engine.conversation_workspace import (
    ConversationWorkspaceBoundError,
    ConversationWorkspaceLostError,
)
from hhcortex.engine.run_environment import RunEnvironment
from hhcortex.repo import EngineInstance
from hhcortex.repo._db import time_ptr
from hhcortex.repo.errors import WorkspaceInUseError
from hhcortex.runtime.browser_view import handle_browser
from hhcortex.runtime.sandbox_manager import new_manager_with_limit
from hhcortex.runtime.workspace_checkpoint import create_workspace_checkpoint
from hhcortex.runtime.workspace_preparation import WorkspacePreparationStatus


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _is_cleaned(run: Run) -> bool:
    return not is_zero_time(getattr(run, "workspace_cleaned_at", None))


@asynccontextmanager
async def _checkpoint_engine() -> AsyncIterator[tuple[Engine, Any]]:
    root = tempfile.mkdtemp(prefix="hhcortex-checkpoint-")
    store = await repo_mod.open_test()
    engine = Engine(store, new_manager_with_limit(root, 1))
    try:
        yield engine, store
    finally:
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(engine.drain(), timeout=2)
        await store.close()


async def _checkpoint_fixture(engine: Engine, store: Any) -> str:
    run = Run(
        id="checkpoint-run",
        status="succeeded",
        execution_context=TelemetryContext(project_id="platform"),
        nodes={},
    )
    await store.runs.put_run(run)
    root = await engine.run_workspace(run.id)
    os.makedirs(root, mode=0o700, exist_ok=True)
    with open(os.path.join(root, "README.md"), "w", encoding="utf-8") as handle:
        handle.write("uncommitted")
    return run.id


async def _bind_conversation_workspace_host(
    store: Any, run_id: str, host: str, root: str
) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE runs SET status = :status, workspace_host = :host, "
                "workspace_root = :root WHERE id = :id"
            ),
            {"id": run_id, "status": "waiting", "host": host, "root": root},
        )


async def _read(root: str, name: str = "README.md") -> str:
    with open(os.path.join(root, name), encoding="utf-8") as handle:
        return handle.read()


async def _write(root: str, name: str, content: str) -> None:
    with open(os.path.join(root, name), "w", encoding="utf-8") as handle:
        handle.write(content)


@asynccontextmanager
async def _checkpoint_http_server(worker: Engine) -> AsyncIterator[str]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_header = await reader.readuntil(b"\r\n\r\n")
            lines = raw_header.decode("latin-1").split("\r\n")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            length = int(headers.get("content-length", "0") or "0")
            raw_body = await reader.readexactly(length) if length > 0 else b""
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            try:
                ws_request: Any = RunnerWorkspaceRequest.from_wire(payload)
            except Exception:
                ws_request = payload
            status, result = await worker.handle_workspace_checkpoint(
                ws_request, headers.get("x-agentflow-control-token", "")
            )
            body = b""
            content_type = "text/plain; charset=utf-8"
            if status == 200:
                content_type = "application/json"
                if hasattr(result, "to_wire"):
                    result = result.to_wire()
                if isinstance(result, (dict, list)):
                    body = (
                        json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                        + "\n"
                    ).encode("utf-8")
                elif isinstance(result, str):
                    body = result.encode("utf-8")
            else:
                message = result if isinstance(result, str) else str(result or "")
                body = message.encode("utf-8")
            reason = "OK" if status == 200 else "Error"
            writer.write(
                f"HTTP/1.1 {status} {reason}\r\n"
                f"Content-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n".encode("latin-1")
                + body
            )
            await writer.drain()
        except Exception:
            with contextlib.suppress(Exception):
                writer.write(
                    b"HTTP/1.1 500 Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    sockets = server.sockets or []
    port = int(sockets[0].getsockname()[1])
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.close()
        await server.wait_closed()


async def test_conversation_workspace_reuses_checkpoint_during_preview_hold() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        await engine.release_conversation_workspace(ident)
        now = _utc_now()
        await store.previews.set_run_workspace_cleanup_hold(
            ident, now + dt.timedelta(hours=1)
        )

        async def sweep(at: dt.datetime) -> None:
            run = await store.runs.run_state(ident)
            assert run is not None
            await engine.cleanup_workspace(run, at)

        await sweep(now)
        before = await store.runs.workspace_checkpoint(ident)
        assert before is not None
        assert before.saved_at is not None and before.sha256 != ""
        elapsed = 20
        while elapsed <= 60:
            await sweep(now + dt.timedelta(seconds=elapsed))
            elapsed += 20
        after = await store.runs.workspace_checkpoint(ident)
        assert after is not None
        assert after.saved_at is not None
        assert before.saved_at == after.saved_at
        assert before.sha256 == after.sha256
        assert before.archive_id == after.archive_id

        root = await engine.run_workspace(ident)
        await _write(root, "README.md", "last preview edit")
        await store.previews.clear_run_workspace_cleanup_hold(ident)
        await sweep(now + dt.timedelta(hours=1))
        assert not os.path.exists(os.path.join(root, "README.md"))
        token = await engine.begin_conversation_workspace_use(ident)
        await engine.ensure_conversation_workspace(None, ident, token)
        assert await _read(root) == "last preview edit"


async def test_conversation_workspace_reclaims_original_and_restores_then_expires_after_one_hour() -> (
    None
):
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        await engine.reconcile_terminal_workspace_cleanup()
        run = await store.runs.run_state(ident)
        assert _is_cleaned(run)
        assert not os.path.exists(await engine.run_workspace(ident))
        token = await engine.begin_conversation_workspace_use(ident)
        await engine.ensure_conversation_workspace(None, ident, token)
        root = await engine.run_workspace(ident)
        assert await _read(root) == "uncommitted"
        await _write(root, "README.md", "follow-up")
        assert await engine.end_conversation_workspace_use(None, ident, token) is None
        meta = await store.runs.workspace_checkpoint(ident)
        run = await store.runs.run_state(ident)
        assert meta is not None and run is not None
        assert run.status == "succeeded"
        await engine.cleanup_workspace(run, meta.last_used_at + dt.timedelta(minutes=59))
        run = await store.runs.run_state(ident)
        assert not _is_cleaned(run)
        token = await engine.begin_conversation_workspace_use(ident)
        await engine.ensure_conversation_workspace(None, ident, token)
        assert await engine.end_conversation_workspace_use(None, ident, token) is None
        meta = await store.runs.workspace_checkpoint(ident)
        run = await store.runs.run_state(ident)
        assert meta is not None and run is not None
        restarted = Engine(store, engine.sandboxes)
        await restarted.cleanup_workspace(run, meta.last_used_at + dt.timedelta(hours=1))
        run = await store.runs.run_state(ident)
        assert _is_cleaned(run)
        token = await engine.begin_conversation_workspace_use(ident)
        await engine.ensure_conversation_workspace(None, ident, token)
        try:
            assert await _read(root) == "follow-up"
        finally:
            await engine.end_conversation_workspace_use(None, ident, token)


async def test_conversation_workspace_preserves_on_save_failure_and_while_active() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        root = await engine.run_workspace(ident)
        await _write(root, ".git", "gitdir: /outside\n")
        await engine.reconcile_terminal_workspace_cleanup()
        run = await store.runs.run_state(ident)
        meta = await store.runs.workspace_checkpoint(ident)
        assert not _is_cleaned(run)
        assert meta is not None and meta.error != ""
        assert ident in await engine.live_sandbox_run_ids()
        os.remove(os.path.join(root, ".git"))

        engine.WorkspaceActive = lambda _run: True
        await engine.reconcile_terminal_workspace_cleanup()
        run = await store.runs.run_state(ident)
        assert not _is_cleaned(run)
        engine.WorkspaceActive = None
        token = await engine.begin_conversation_workspace_use(ident)
        await engine.reconcile_terminal_workspace_cleanup()
        run = await store.runs.run_state(ident)
        assert not _is_cleaned(run)
        assert await engine.end_conversation_workspace_use(None, ident, token) is None
        await engine.reconcile_terminal_workspace_cleanup()
        run = await store.runs.run_state(ident)
        assert _is_cleaned(run)


async def test_idle_sandbox_reclaimed_while_workspace_checkpoint_retries() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        run = await store.runs.run_state(ident)
        root = await engine.run_workspace(ident)
        gitfile = os.path.join(root, ".git")
        await _write(root, ".git", "gitdir: /outside\n")

        class RecordingSandbox:
            def __init__(self, workspace: str) -> None:
                self.workspace = workspace
                self.closed = False

            async def close(self, ctx: Any = None) -> None:
                del ctx
                self.closed = True

        sandbox = RecordingSandbox(root)
        engine.run_envs[ident] = RunEnvironment(sandbox=sandbox)
        now = run.updated_at + dt.timedelta(hours=3)
        await engine.cleanup_workspace(run, now)
        meta = await store.runs.workspace_checkpoint(ident)
        assert meta is not None
        assert meta.error != ""
        assert meta.save_retry_at is not None and meta.save_retry_at > now

        token = await store.runs.begin_workspace_use(ident, now)
        assert await engine.discard_idle_run_containers(None, now) == 0
        assert not sandbox.closed
        await store.runs.finish_workspace_use(ident, token, now, None, "")
        assert await engine.discard_idle_run_containers(None, now) == 1
        assert sandbox.closed
        run = await store.runs.run_state(ident)
        after = await store.runs.workspace_checkpoint(ident)
        assert not _is_cleaned(run)
        assert after is not None
        assert after.error == meta.error
        assert after.save_retry_at == meta.save_retry_at
        assert await _read(root) == "uncommitted"

        os.remove(gitfile)
        await engine.cleanup_workspace(run, after.save_retry_at)
        cleaned = await store.runs.run_state(ident)
        saved = await store.runs.workspace_checkpoint(ident)
        assert _is_cleaned(cleaned)
        assert saved is not None and saved.saved_at is not None and saved.error == ""


async def test_conversation_workspace_cannot_reclaim_running_nodes() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        run = await store.runs.run_state(ident)
        run.nodes = {"agent": NodeRun(node_id="agent", status="running")}
        await store.runs.put_run(run)
        await engine.cleanup_workspace(run, _utc_now() + dt.timedelta(hours=2))
        run = await store.runs.run_state(ident)
        assert not _is_cleaned(run)


async def test_workspace_checkpoint_service_requires_token_and_bound_idle_run() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        body = RunnerWorkspaceRequest(
            run_id=ident, operation="checkpoint"
        ).to_wire()

        async def call(token: str, raw_body: str) -> int:
            payload = json.loads(raw_body)
            status, _ = await engine.handle_workspace_checkpoint(payload, token)
            return int(status)

        assert await call("", json.dumps(body)) == 401
        engine.control_token = "test-token"
        assert await call("wrong", json.dumps(body)) == 401
        assert await call("test-token", '{"runId":"missing","operation":"checkpoint"}') == 404
        assert (
            await call("test-token", '{"runId":"checkpoint-run","operation":"terminal"}')
            == 400
        )
        assert await call("test-token", json.dumps(body)) == 200
        engine.WorkspaceActive = lambda _run: True
        assert await call("test-token", json.dumps(body)) == 409


async def test_conversation_workspace_split_worker_saves_reclaims_and_restores_on_owner() -> (
    None
):
    async with _checkpoint_engine() as (worker, store):
        ident = await _checkpoint_fixture(worker, store)
        worker.workspace_host = "checkpoint-worker"
        worker.control_token = "shared-test-token"
        run = await store.runs.run_state(ident)
        assert run is not None
        worker_root = worker.sandboxes.root
        run_root = await worker.run_workspace(ident)
        async with store.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_host = :host, workspace_root = :root "
                    "WHERE id = :id"
                ),
                {"id": ident, "host": worker.workspace_host, "root": worker_root},
            )
        async with _checkpoint_http_server(worker) as url:
            await store.engine_instances.heartbeat_engine_instance(
                EngineInstance(
                    instance_id="checkpoint-worker",
                    role="worker",
                    workspace_host=worker.workspace_host,
                    control_url=url,
                ),
                dt.timedelta(minutes=1),
            )
            controller_root = tempfile.mkdtemp(prefix="hhcortex-checkpoint-controller-")
            controller = Engine(store, new_manager_with_limit(controller_root, 1))
            controller.workspace_host = "checkpoint-controller"
            controller.control_token = worker.control_token
            await controller.reconcile_terminal_workspace_cleanup()
            run = await store.runs.run_state(ident)
            assert _is_cleaned(run)
            assert not os.path.exists(run_root)
            token = await controller.begin_conversation_workspace_use(ident)
            await controller.ensure_conversation_workspace(None, ident, token)
            assert await controller.end_conversation_workspace_use(None, ident, token) is None
            assert await _read(run_root) == "uncommitted"
            run = await store.runs.run_state(ident)
            assert run is not None
            assert run.workspace_host == worker.workspace_host
            assert run.status == "succeeded"


async def test_idle_workspace_without_shared_chat_gets_one_hour() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        run = await store.runs.run_state(ident)
        run.status = "waiting"
        run.kind = RunKindWorkspace
        await store.runs.put_run(run)
        run = await store.runs.run_state(ident)
        await engine.cleanup_workspace(run, run.updated_at + dt.timedelta(minutes=59))
        run = await store.runs.run_state(ident)
        meta = await store.runs.workspace_checkpoint(ident)
        assert not _is_cleaned(run)
        assert meta is not None and meta.follow_up
        await engine.cleanup_workspace(run, meta.last_used_at + dt.timedelta(hours=1))
        run = await store.runs.run_state(ident)
        assert _is_cleaned(run)


async def test_released_conversation_workspace_skips_idle_hour_until_used_again() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        run = await store.runs.run_state(ident)
        run.status = "waiting"
        run.kind = RunKindWorkspace
        await store.runs.put_run(run)
        token = await engine.begin_conversation_workspace_use(ident)
        await engine.ensure_conversation_workspace(None, ident, token)
        assert await engine.end_conversation_workspace_use(None, ident, token) is None
        run = await store.runs.run_state(ident)
        await engine.cleanup_workspace(run, _utc_now())
        run = await store.runs.run_state(ident)
        assert not _is_cleaned(run)

        now = _utc_now()
        await store.runs.release_workspace(ident, now + dt.timedelta(seconds=1))
        await store.runs.touch_workspace_use(ident, now + dt.timedelta(seconds=2))
        await engine.cleanup_workspace(run, now + dt.timedelta(seconds=3))
        run = await store.runs.run_state(ident)
        assert not _is_cleaned(run)

        await store.runs.release_workspace(ident, now + dt.timedelta(seconds=4))
        await engine.cleanup_workspace(run, now + dt.timedelta(seconds=5))
        run = await store.runs.run_state(ident)
        assert _is_cleaned(run)
        token = await engine.begin_conversation_workspace_use(ident)
        try:
            await engine.ensure_conversation_workspace(None, ident, token)
            root = await engine.run_workspace(ident)
            assert await _read(root) == "uncommitted"
        finally:
            await engine.end_conversation_workspace_use(None, ident, token)


async def test_child_workspace_checkpoint_belongs_to_parent() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        parent = await store.runs.run_state(ident)
        parent.status = "running"
        await store.runs.put_run(parent)
        child = Run(
            id="checkpoint-child",
            status="succeeded",
            execution_context=TelemetryContext(
                parent_run_id=ident, workspace_run_id=ident
            ),
            nodes={},
        )
        await store.runs.put_run(child)
        await engine.cleanup_workspace(child, _utc_now())
        assert await store.runs.workspace_checkpoint(child.id) is None
        root = await engine.run_workspace(ident)
        assert await _read(root) == "uncommitted"
        token = await engine.begin_conversation_workspace_use(child.id)
        try:
            with pytest.raises(RuntimeError):
                await engine.ensure_conversation_workspace(None, child.id, token)
        finally:
            await engine.end_conversation_workspace_use(None, child.id, token)


async def test_legacy_workspace_replay_after_main_bot_created_empty_checkpoint() -> None:
    async with _checkpoint_engine() as (engine, store):
        engine.configure_execution("test", "test", dt.timedelta(minutes=1), False)
        wf = WorkflowDefinition(
            id="legacy-replay",
            sandbox_profile_id="test-native",
            nodes=[
                WorkflowNode(id="first", type="command", command="true"),
                WorkflowNode(id="second", type="command", command="true"),
            ],
            edges=[WorkflowEdge(source="first", target="second", when="success")],
        )
        run = Run(
            id="legacy-replay",
            status="succeeded",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            workspace_cleaned_at=_utc_now(),
            nodes={
                "first": NodeRun(
                    node_id="first",
                    status="succeeded",
                    attempt=1,
                    output="archived output",
                ),
                "second": NodeRun(node_id="second", status="succeeded", attempt=1),
            },
        )
        await store.runs.put_run(run)
        token = await engine.begin_conversation_workspace_use(run.id)
        with pytest.raises(ValueError):
            await engine.ensure_conversation_workspace(None, run.id, token)
        with pytest.raises(WorkspaceInUseError):
            await engine.restore_conversation_workspace_if_needed(None, run.id)
        assert await engine.end_conversation_workspace_use(None, run.id, token) is None
        meta = await store.runs.workspace_checkpoint(run.id)
        assert meta is not None and meta.saved_at is None
        await engine.restore_conversation_workspace_if_needed(None, run.id)
        await engine.retry(run.id, "second", "重新执行", "")
        got = await store.runs.run_state(run.id)
        assert got is not None
        assert got.status == "running"
        assert not _is_cleaned(got)
        assert got.nodes["first"].attempt == 1
        assert got.nodes["first"].output == "archived output"
        assert got.nodes["second"].status == "pending"
        assert not os.path.exists(await engine.run_workspace(run.id))


async def test_execution_restore_does_not_ignore_corrupt_saved_checkpoint() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        await engine.reconcile_terminal_workspace_cleanup()
        async with store.engine.begin() as conn:
            await conn.execute(
                text("UPDATE run_workspace_checkpoints SET sha256 = :sha WHERE run_id = :id"),
                {"id": ident, "sha": "invalid"},
            )
        with pytest.raises(Exception) as excinfo:
            await engine.restore_conversation_workspace_if_needed(None, ident)
        assert "校验失败" in str(excinfo.value)
        run = await store.runs.run_state(ident)
        assert _is_cleaned(run) and run.status == "succeeded"


async def test_materialize_runner_conversation_workspace_requests_checkout() -> None:
    async with _checkpoint_engine() as (engine, store):
        await store.runners.put_runner(
            Runner(
                id="chat-runner",
                runner_version=RunnerVersionConversationWorkspace,
                status=RunnerStatusOnline,
            )
        )
        run = Run(
            id="chat-workspace",
            kind=RunKindWorkspace,
            status="waiting",
            nodes={},
            workflow_snapshot=WorkflowDefinition(
                id=ConversationWorkspaceWorkflowID, sandbox_profile_id="test-native"
            ),
            execution_context=TelemetryContext(
                project_id="platform",
                execution_mode=ExecutionModeRunner,
                execution_runner_id="chat-runner",
                runner_workspace_layout=RunnerWorkspaceLayoutShared,
            ),
            repositories=[
                RepositoryContext(
                    repository_id="web",
                    name="web",
                    clone_url="https://git.example.com/team/web.git",
                    base_branch="main",
                    work_branch="feature/chat",
                    workspace_dir="web",
                )
            ],
        )
        await store.runs.put_run(run)
        requests: list[RunnerWorkspaceRequest] = []
        busy = [1]

        async def transport(_ctx: Any, _run: Run, request: RunnerWorkspaceRequest) -> Any:
            requests.append(request)
            if busy[0] > 0:
                busy[0] -= 1
                return (
                    RunnerWorkspaceResponse(
                        status=409,
                        error="workspace is in use; preparation waits for active execution or terminal to finish",
                    ),
                    None,
                )
            wire = WorkspacePreparationStatus(status="ready", steps=[]).to_wire()
            return RunnerWorkspaceResponse(payload=wire), None

        engine.WorkspaceCheckpointTransport = transport
        await engine.materialize_conversation_workspace(None, run.id)
        assert len(requests) == 2
        got = requests[1]
        assert got.operation == RunnerWorkspaceOperationPrepare
        assert got.refresh_clean_repositories is False
        assert got.preparation_invocation is not None
        assert len(got.preparation_invocation.repositories) == 1
        assert got.preparation_invocation.repositories[0].work_branch == "feature/chat"
        assert got.sandbox is not None
        assert got.workflow is not None

        async def auth_failure(_ctx: Any, _run: Run, _request: RunnerWorkspaceRequest) -> Any:
            return (
                RunnerWorkspaceResponse(
                    status=400,
                    error=(
                        "prepare workspace repositories: git clone "
                        "https://git.example.com/team/web.git: exit status 128 "
                        "(fatal: Authentication failed)"
                    ),
                ),
                None,
            )

        engine.WorkspaceCheckpointTransport = auth_failure
        with pytest.raises(Exception) as excinfo:
            await engine.materialize_conversation_workspace(None, run.id)
        assert "Git Token" in str(excinfo.value)

        saved = _utc_now()
        async with store.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO run_workspace_checkpoints "
                    "(run_id, last_used_at, saved_at) VALUES (:id, :now, :now)"
                ),
                {"id": run.id, "now": time_ptr(saved)},
            )

        async def should_not_call(
            _ctx: Any, _run: Run, request: RunnerWorkspaceRequest
        ) -> Any:
            raise AssertionError(f"saved workspace re-prepared: {request.operation}")

        engine.WorkspaceCheckpointTransport = should_not_call
        await engine.materialize_conversation_workspace(None, run.id)


async def test_conversation_workspace_retries_failed_save_before_idle_reclamation() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        now = _utc_now()
        token = await store.runs.begin_workspace_use(ident, now)
        await store.runs.mark_workspace_follow_up(ident, token, now)
        await store.runs.finish_workspace_use(
            ident, token, now, None, "cancelled checkpoint"
        )
        meta = await store.runs.workspace_checkpoint(ident)
        assert meta is not None and meta.save_retry_at is not None
        run = await store.runs.run_state(ident)
        managed, claimed, _finish, err = await engine.claim_idle_conversation_workspace(
            run, meta.save_retry_at + dt.timedelta(seconds=1)
        )
        assert err is None
        assert managed and not claimed
        meta = await store.runs.workspace_checkpoint(ident)
        assert meta is not None
        assert meta.saved_at is not None and meta.error == "" and meta.lease_token == ""
        root = await engine.run_workspace(ident)
        assert os.path.exists(os.path.join(root, "README.md"))


@pytest.mark.parametrize("mode", ["empty", "agentflow-only"])
async def test_conversation_workspace_restores_over_precreated_empty_and_agentflow_directory(
    mode: str,
) -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        await engine.reconcile_terminal_workspace_cleanup()
        run = await store.runs.run_state(ident)
        assert _is_cleaned(run)
        root = await engine.run_workspace(ident)
        os.makedirs(root, mode=0o700, exist_ok=True)
        if mode == "agentflow-only":
            hooks = os.path.join(root, ".agentflow", "hooks")
            os.makedirs(hooks, mode=0o700, exist_ok=True)
            await _write(hooks, "pre.json", "{}")
        token = await engine.begin_conversation_workspace_use(ident)
        try:
            await engine.ensure_conversation_workspace(None, ident, token)
            assert await _read(root) == "uncommitted"
            run = await store.runs.run_state(ident)
            assert not _is_cleaned(run)
        finally:
            await engine.end_conversation_workspace_use(None, ident, token)


async def test_acquire_conversation_environment_refuses_unrestored_reclaimed_workspace() -> (
    None
):
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        await engine.reconcile_terminal_workspace_cleanup()
        root = await engine.run_workspace(ident)
        assert not os.path.lexists(root)
        _status, err = await engine.ensure_workspace_ready(None, ident)
        assert err is not None
        assert not os.path.lexists(root)


@pytest.mark.skipif(
    sys.platform == "win32", reason="uses a POSIX fake chromium script"
)
async def test_ensure_run_browser_restores_reclaimed_workspace_with_stale_run(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    chromium = bin_dir / "chromium"
    chromium.write_text(
        """#!/bin/sh
profile=
for arg in "$@"; do
  case "$arg" in --user-data-dir=*) profile="${arg#*=}";; esac
done
mkdir -p "$profile"
printf '9224\\n/devtools/browser/stale\\n' > "$profile/DevToolsActivePort"
exec sleep 30
""",
        encoding="utf-8",
    )
    os.chmod(chromium, 0o755)
    playwright = bin_dir / "playwright-mcp"
    playwright.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(playwright, 0o755)
    monkeypatch.setenv("AGENTFLOW_CHROMIUM", str(chromium))
    monkeypatch.setenv(
        "PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    )

    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        try:
            await engine.reconcile_terminal_workspace_cleanup()
            stale_run = await store.runs.run_state(ident)
            assert stale_run is not None and _is_cleaned(stale_run)
            await engine.ensure_run_browser(None, stale_run)
            root = await engine.run_workspace(ident)
            assert await _read(root) == "uncommitted"
            fresh = await store.runs.run_state(ident)
            assert not _is_cleaned(fresh)
        finally:
            with contextlib.suppress(Exception):
                await handle_browser(None, ident, BrowserRequest(operation="stop"))
            with contextlib.suppress(Exception):
                await engine.release_run_environment(ident, True)


async def test_conversation_workspace_keeps_checkout_when_bound_host_is_gone() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        root = await engine.run_workspace(ident)
        await _bind_conversation_workspace_host(
            store, ident, "dead-host", engine.sandboxes.root
        )
        token = await engine.begin_conversation_workspace_use(ident)
        await engine.ensure_conversation_workspace(None, ident, token)
        run = await store.runs.run_state(ident)
        assert run.workspace_host == engine.workspace_host
        assert run.workspace_root == engine.sandboxes.root
        assert await _read(root) == "uncommitted"


async def test_conversation_workspace_refuses_live_foreign_bind() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        root = await engine.run_workspace(ident)
        await _bind_conversation_workspace_host(
            store, ident, "live-host", engine.sandboxes.root
        )
        await store.engine_instances.heartbeat_engine_instance(
            EngineInstance(
                instance_id="live-host",
                role="worker",
                workspace_host="live-host",
                control_url="http://127.0.0.1:9",
            ),
            dt.timedelta(minutes=1),
        )
        token = await engine.begin_conversation_workspace_use(ident)
        with pytest.raises(ConversationWorkspaceBoundError):
            await engine.ensure_conversation_workspace(None, ident, token)
        run = await store.runs.run_state(ident)
        assert run.workspace_host == "live-host"
        assert await _read(root) == "uncommitted"


@pytest.mark.parametrize("same_root", [False, True], ids=["different root", "same root with empty checkout"])
async def test_conversation_workspace_restores_snapshot_when_bound_host_is_gone(
    same_root: bool,
) -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        token = await engine.begin_conversation_workspace_use(ident)
        root = await engine.run_workspace(ident)
        archive = await create_workspace_checkpoint(root)
        await store.runs.save_workspace_checkpoint(
            ident, token, _utc_now(), archive
        )
        import shutil

        shutil.rmtree(root)
        if same_root:
            bound_root = engine.sandboxes.root
            os.makedirs(os.path.join(root, ".agentflow"), mode=0o700, exist_ok=True)
        else:
            bound_root = "/gone"
        await _bind_conversation_workspace_host(store, ident, "dead-host", bound_root)
        await engine.ensure_conversation_workspace(None, ident, token)
        assert await _read(root) == "uncommitted"
        run = await store.runs.run_state(ident)
        assert run.workspace_host == engine.workspace_host
        assert run.workspace_root == engine.sandboxes.root


async def test_conversation_workspace_reports_loss_when_nothing_survived() -> None:
    async with _checkpoint_engine() as (engine, store):
        ident = await _checkpoint_fixture(engine, store)
        root = await engine.run_workspace(ident)
        import shutil

        shutil.rmtree(root)
        await _bind_conversation_workspace_host(store, ident, "dead-host", "/gone")
        token = await engine.begin_conversation_workspace_use(ident)
        with pytest.raises(ConversationWorkspaceLostError):
            await engine.ensure_conversation_workspace(None, ident, token)
        run = await store.runs.run_state(ident)
        assert run.workspace_host == engine.workspace_host
        assert run.workspace_root == engine.sandboxes.root
        assert os.path.exists(root)
        await engine.ensure_conversation_workspace(None, ident, token)
