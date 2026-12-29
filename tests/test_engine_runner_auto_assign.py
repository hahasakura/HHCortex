"""Project auto-assignment tests."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import datetime as dt
import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import text

from hhcortex import repo as repo_mod
from hhcortex.domain import constants
from hhcortex.domain.models import (
    AgentDefinition,
    NodeRun,
    Project,
    ProjectMember,
    Repository,
    RepositoryContext,
    Run,
    Runner,
    RunnerHeartbeat,
    RunnerLoad,
    RunnerRuntime,
    RunnerWorkspaceResponse,
    TelemetryContext,
    WorkBranchNaming,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.run import run_is_workspace, run_uses_conversation_workspace
from hhcortex.engine import Engine
from hhcortex.engine._common import is_zero_time
from hhcortex.engine.cloud_pool import CloudRunnerPool
from hhcortex.engine.conversation_workspace import ConversationWorkspaceIdleTTL
from hhcortex.engine.run_control import ControlConfig
from hhcortex.engine.runner_auto_assign import (
    AUTO_ASSIGN_OFFLINE_GRACE,
    autoAssignCandidate,
    rank_auto_assign_candidates,
)
from hhcortex.engine.sop_executors import sop_runner_auth_mode
from hhcortex.repo import EngineInstance
from hhcortex.repo import users as users_repo
from hhcortex.repo._db import time_ptr
from hhcortex.repo.catalog import DEFAULT_SANDBOX_PROFILE_ID
from hhcortex.repo.opentest import TEST_NATIVE_SANDBOX_ID
from hhcortex.repo.run_admission import PlatformAdmissionBucketKey
from hhcortex.runtime.sandbox_manager import new_manager_with_limit
from hhcortex.runtime.sandbox_process import NativeSandboxAvailable
from hhcortex.runtime.workspace_checkpoint_transfer import CheckpointTransfers


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _wait_scheduler_tasks(engine: Engine, timeout: float = 15.0) -> None:
    tasks = [
        task
        for task in list(getattr(engine, "_scheduler_tasks", ()) or ())
        if not task.done()
    ]
    if tasks:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
        )


class _AutoAssignFixture:
    def __init__(self, engine: Engine, store: Any) -> None:
        self.t = None
        self.engine = engine
        self.store = store
        self.ec = TelemetryContext(
            project_id="auto-project",
            responsible_user_id=1,
        )
        self.wf = WorkflowDefinition(
            id="auto-work",
            name="Auto work",
            sandbox_profile_id=DEFAULT_SANDBOX_PROFILE_ID,
            nodes=[
                WorkflowNode(
                    id="work",
                    name="Work",
                    type="script",
                    script="printf test",
                )
            ],
        )

    async def project(self, ident: str) -> None:
        await self.store.projects.put_project(
            Project(
                id=ident,
                name=ident,
                owner_id=1,
                members=[ProjectMember(user_id=2, role="member")],
            )
        )
        await self.store.runners.set_project_runner_preference(
            1, ident, "", constants.RunnerSelectionModeAuto
        )

    async def put_workflow(self, wf: WorkflowDefinition) -> None:
        await self.store.catalog.put_workflow(wf)

    async def machine(self, ident: str, owner: int, native: bool) -> Runner:
        runner = Runner(
            id=ident,
            name=ident,
            owner_user_id=owner,
            runner_version="99.0.0",
            status=constants.RunnerStatusOnline,
            os="linux",
            native_sandbox_available=native,
            runtimes=[
                RunnerRuntime(
                    provider="terminal", status=constants.RuntimeStatusOnline
                ),
                RunnerRuntime(
                    provider="codex",
                    status=constants.RuntimeStatusOnline,
                    auth_mode=constants.RuntimeAuthLocal,
                ),
            ],
        )
        if owner == 0:
            runner.labels = ["auto-pool"]
        await self.store.runners.put_runner(runner)
        if owner != 0:
            await self.store.runners.set_runner_shared_projects(
                runner.id, owner, [self.ec.project_id]
            )
        return runner

    async def limit(self, runner_id: str, limit: int) -> None:
        if runner_id == "":
            await self.store.runners.set_platform_runner_run_limit(limit, 1)
        else:
            await self.store.runners.set_runner_run_limit(runner_id, limit)

    async def start(self, workflow_id: str, ec: TelemetryContext) -> Run:
        return await self.engine.start_with_repositories_context(
            workflow_id, "test automatic execution", None, ec
        )

    async def fixed(self, ident: str, runner_id: str) -> None:
        ec = copy.deepcopy(self.ec)
        ec.execution_runner_id = runner_id
        await self.store.runs.put_run(
            Run(
                id=ident,
                status="running",
                execution_context=ec,
                created_at=_utc_now(),
            )
        )

    async def state(self, ident: str, want: str) -> Run:
        run = await self.store.runs.run_state(ident)
        assert run is not None and run.status == want, (
            f"run {ident} status = {getattr(run, 'status', '')}, want {want}"
        )
        return run

    async def release(self, ident: str) -> None:
        run = await self.state(ident, "running")
        run.status = "succeeded"
        await self.store.runs.put_run(run)

    async def heartbeat(self, runner: Runner, at: dt.datetime) -> None:
        await self.store.runners.runner_heartbeat(
            runner.id,
            RunnerHeartbeat(
                runtimes=runner.runtimes,
                version=runner.runner_version,
                native_sandbox_available=runner.native_sandbox_available,
            ),
            at,
            at + dt.timedelta(hours=1),
        )

    async def set_queue_entered_at(self, ident: str, at: dt.datetime) -> None:
        async with self.store.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET queue_entered_at = :at WHERE id = :id"),
                {"at": time_ptr(at), "id": ident},
            )

    async def set_updated_at(self, ident: str, at: dt.datetime) -> None:
        async with self.store.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET updated_at = :at WHERE id = :id"),
                {"at": time_ptr(at), "id": ident},
            )

    async def sweep_at(self, at: dt.datetime) -> None:
        evaluator = self.engine.auto_assign_evaluator()
        evaluator.check_auto_run_reachable = (
            lambda run, _now: self.engine.check_auto_run_reachable(run, at)
        )
        await self.store.runs.promote_queued_runs_with_auto(evaluator)


@asynccontextmanager
async def _auto_assign_fixture() -> AsyncIterator[_AutoAssignFixture]:
    root = tempfile.mkdtemp(prefix="hhcortex-auto-assign-")
    store = await repo_mod.open_test()
    engine = Engine(store, new_manager_with_limit(root, 1))
    engine.configure_execution("auto-api", "auto-host", dt.timedelta(minutes=1), False)
    engine.configure_cloud_runner_pool(
        CloudRunnerPool(label="auto-pool", projects=["*"], required=True)
    )
    fixture = _AutoAssignFixture(engine, store)
    try:
        await fixture.project(fixture.ec.project_id)
        await fixture.put_workflow(fixture.wf)
        yield fixture
    finally:
        await _wait_scheduler_tasks(engine)
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(engine.drain(), timeout=2)
        await store.close()


def test_auto_assign_ranks_running_then_occupied_with_random_ties() -> None:
    platform = autoAssignCandidate()
    owner = autoAssignCandidate(
        shared=True,
        runner=Runner(id="owner", owner_user_id=1, run_limit=5),
    )
    other = autoAssignCandidate(
        shared=True,
        runner=Runner(id="other", owner_user_id=2, run_limit=5),
    )
    queued = autoAssignCandidate(
        shared=True,
        runner=Runner(id="queued", run_limit=5),
    )
    full = autoAssignCandidate(
        shared=True,
        runner=Runner(id="full", run_limit=1),
    )
    loads = {
        platform.bucket(): RunnerLoad(running_runs=2, occupied_runs=2),
        owner.bucket(): RunnerLoad(running_runs=1, occupied_runs=4),
        other.bucket(): RunnerLoad(running_runs=1, occupied_runs=2),
        queued.bucket(): RunnerLoad(queued_runs=1),
        full.bucket(): RunnerLoad(occupied_runs=1),
    }
    candidates = [platform, owner, other, queued, full]
    ranking = rank_auto_assign_candidates(candidates, loads, 5)
    assert [candidate.bucket() for candidate in ranking] == [
        other.bucket(),
        owner.bucket(),
        platform.bucket(),
    ]
    for candidate in candidates[:3]:
        loads[candidate.bucket()] = RunnerLoad(running_runs=1, occupied_runs=1)
    winners: set[str] = set()
    for _ in range(100):
        winners.add(rank_auto_assign_candidates(candidates, loads, 5)[0].bucket())
    assert len(winners) == 3
    assert len(rank_auto_assign_candidates([platform], loads, 0)) == 1


async def test_auto_assign_unlimited_platform_and_scope() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        pool = await fixture.machine("cloud-pool", 0, False)
        await fixture.limit("", 0)
        assert await engine.platform_runner_online(fixture.ec.project_id)
        await fixture.project("another")
        for i in range(12):
            ec = copy.deepcopy(fixture.ec)
            if i % 2 == 0:
                ec.project_id = "another"
            run = await fixture.start(fixture.wf.id, ec)
            assert run.status == "running"
            assert not run.concurrency_exempt
            assert run.execution_context.execution_runner_id == pool.id
            assert (
                run.execution_context.execution_pool
                == constants.ExecutionPoolProjectAuto
            )
            assert run.admission_state == "held"

        conversation_ec = replace(fixture.ec, execution_pinned=True)
        workspace = await engine.start_conversation_workspace(
            "Borrow a workspace", conversation_ec, TEST_NATIVE_SANDBOX_ID
        )
        assert run_is_workspace(workspace)
        assert (
            workspace.execution_context.execution_pool
            != constants.ExecutionPoolProjectAuto
        )
        borrowed_ec = replace(fixture.ec, workspace_run_id=workspace.id)
        borrowed = await fixture.start(fixture.wf.id, borrowed_ec)
        assert run_uses_conversation_workspace(borrowed)
        assert (
            borrowed.execution_context.execution_pool
            != constants.ExecutionPoolProjectAuto
        )
        assert borrowed.execution_context.execution_runner_id == ""
        assert borrowed.execution_context.execution_pinned

        unscoped = replace(fixture.ec, project_id="")
        personal = await fixture.start(fixture.wf.id, unscoped)
        assert (
            personal.execution_context.execution_pool
            != constants.ExecutionPoolProjectAuto
        )
        loads = await store.runs.load_snapshots([])
        assert loads[PlatformAdmissionBucketKey] == RunnerLoad(
            running_runs=14, occupied_runs=14
        )


@pytest.mark.parametrize("target", ["platform", "shared"])
async def test_auto_assign_elastic_promotion_merges_fixed_fifo(target: str) -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        if target == "shared":
            runner = await fixture.machine("shared-only", 2, False)
            fixed_runner = runner.id
            want_runner = runner.id
        else:
            fixed_runner = ""
            want_runner = (await fixture.machine("pool-only", 0, False)).id
        await fixture.limit(fixed_runner, 1)
        await fixture.fixed("holder", fixed_runner)
        await fixture.fixed("fixed-first", fixed_runner)
        auto = await fixture.start(fixture.wf.id, fixture.ec)
        await fixture.fixed("fixed-last", fixed_runner)
        assert auto.status == "queued"
        assert auto.admission_state == "queued"
        assert auto.owner_instance_id == ""
        assert auto.execution_context.execution_runner_id == ""
        assert auto.execution_context.execution_mode == ""
        assert auto.workflow_snapshot.sandbox_snapshot is not None
        assert len(auto.events) == 1
        assert auto.events[0].type == "run.queued"

        await fixture.release("holder")
        await engine.promote_queued_runs()
        await fixture.state("fixed-first", "running")
        await fixture.state(auto.id, "queued")
        await fixture.release("fixed-first")
        await engine.promote_queued_runs()
        bound = await fixture.state(auto.id, "running")
        await fixture.state("fixed-last", "queued")
        assert bound.execution_context.execution_runner_id == want_runner
        assert bound.concurrency_exempt == (target == "shared")
        assert len(bound.events) == 3
        assert bound.events[1].type == "execution.bound"
        assert bound.events[2].type == "run.started"
        await fixture.release(auto.id)
        await engine.promote_queued_runs()
        await fixture.state("fixed-last", "running")


async def test_auto_assign_freezes_automatic_sandbox_and_skips_incompatible_head() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        pool = await fixture.machine("docker-platform", 0, False)
        shared = await fixture.machine("native-shared", 2, True)
        await fixture.limit("", 1)
        await fixture.limit(shared.id, 1)
        await fixture.fixed("pool-holder", "")
        await fixture.fixed("native-holder", shared.id)

        wf = replace(fixture.wf, id="auto-sandbox", auto_select_sandbox=True)
        await fixture.put_workflow(wf)
        calls = 0

        def selector(_ctx: Any, selection: Any) -> str:
            nonlocal calls
            calls += 1
            ids = {candidate.id for candidate in selection.candidates}
            assert TEST_NATIVE_SANDBOX_ID in ids
            assert DEFAULT_SANDBOX_PROFILE_ID in ids
            return TEST_NATIVE_SANDBOX_ID

        engine.SelectSOPSandbox = selector
        head = await fixture.start(wf.id, fixture.ec)
        tail = await fixture.start(fixture.wf.id, fixture.ec)
        assert head.status == "queued"
        assert tail.status == "queued"
        assert calls == 1
        assert head.workflow_snapshot.sandbox_profile_id == TEST_NATIVE_SANDBOX_ID
        assert any(
            event.type == constants.RunEventSandboxSelected
            for event in head.events or []
        )
        await fixture.release("pool-holder")
        await engine.promote_queued_runs()
        await fixture.state(head.id, "queued")
        got_tail = await fixture.state(tail.id, "running")
        assert got_tail.execution_context.execution_runner_id == pool.id
        await fixture.release("native-holder")
        await engine.promote_queued_runs()
        got = await fixture.state(head.id, "running")
        assert got.execution_context.execution_runner_id == shared.id
        assert (
            got.workflow_snapshot.sandbox_snapshot.profile.driver
            == constants.SandboxDriverNative
        )
        assert calls == 1


async def test_auto_assign_freezes_generated_work_branch_and_skips_older_runners(
    tmp_path: Any,
) -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        older = await fixture.machine("older-pool", 0, False)
        older.runner_version = constants.RunnerVersionDefaultSelection
        await store.runners.put_runner(older)
        compatible = await fixture.machine(
            "compatible-owner", fixture.ec.responsible_user_id, False
        )
        await fixture.limit(compatible.id, 1)
        await fixture.fixed("holder", compatible.id)

        repository = Repository(
            id="auto-branch",
            project_id=fixture.ec.project_id,
            name="Auto branch",
            default_branch="main",
            local_path=str(tmp_path),
            work_branch_naming=WorkBranchNaming(
                mode=constants.WorkBranchNamingAI,
                executor_id="codex",
                model="branch-model",
            ),
        )
        await store.catalog.put_repository(repository)
        calls = 0

        def generate(_ctx: Any, request: Any) -> str:
            nonlocal calls
            calls += 1
            assert request.execution.execution_runner_id == compatible.id
            assert request.executor.executor == "codex"
            assert request.executor.model == "branch-model"
            return "topic/approved-branch"

        engine.GenerateSOPWorkBranch = generate
        run = await engine.start_with_repositories_context(
            fixture.wf.id,
            "Name the task branch",
            [
                RepositoryContext(
                    repository_id=repository.id,
                    name=repository.name,
                    base_branch=repository.default_branch,
                    local_path=repository.local_path,
                )
            ],
            fixture.ec,
        )
        assert run.status == "queued"
        assert run.execution_context.execution_runner_id == ""
        assert run.repository.work_branch == "topic/approved-branch"
        assert run.repository.create_new_work_branch
        await fixture.release("holder")
        await engine.promote_queued_runs()
        bound = await fixture.state(run.id, "running")
        assert bound.execution_context.execution_runner_id == compatible.id
        assert bound.repository == run.repository
        assert calls == 1


async def test_auto_assign_requires_responsible_users_credentials() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        pool = await fixture.machine("pool-local-login", 0, False)
        other = await fixture.machine("shared-local-login", 2, False)
        await store.catalog.put_agent(
            AgentDefinition(
                id="auto-agent",
                name="Auto role",
                project_id=fixture.ec.project_id,
            )
        )
        wf = replace(
            fixture.wf,
            id="auto-with-agent",
            project_id=fixture.ec.project_id,
            nodes=[
                WorkflowNode(
                    id="work",
                    name="Agent work",
                    type="agent",
                    agent_id="auto-agent",
                )
            ],
        )
        await fixture.put_workflow(wf)
        with pytest.raises(Exception) as excinfo:
            await engine.start_with_repositories_context(wf.id, "", None, fixture.ec)
        assert "执行器凭据" in str(excinfo.value)
        await store.users.update_user_credentials(
            1,
            users_repo.UserCredentialUpdate(codex_api_key="auto-assign-fixture-key"),
        )
        for candidate in [
            autoAssignCandidate(runner=pool),
            autoAssignCandidate(runner=other, shared=True),
        ]:
            error = await engine.plan_auto_assign_candidate(
                candidate, wf, fixture.ec, None
            )
            assert error is None
            assert candidate.executor_defaults["work"].executor == "codex"
            assert (
                sop_runner_auth_mode(candidate.bind(fixture.ec), candidate.runner, "codex")
                == constants.RuntimeAuthPersonal
            )
        run = await fixture.start(wf.id, fixture.ec)
        assert run.workflow_snapshot.executor_defaults["work"].executor == "codex"
        requirements = await engine.sop_executor_requirements(
            wf, 1, fixture.ec.project_id
        )
        assert len(requirements) == 1
        assert requirements[0].configured


async def test_auto_assign_offline_grace_and_revocation() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        runner = await fixture.machine("only-shared", 2, False)
        await fixture.limit(runner.id, 1)
        await fixture.fixed("hold", runner.id)
        older = await fixture.start(fixture.wf.id, fixture.ec)
        offline_at = _utc_now() - AUTO_ASSIGN_OFFLINE_GRACE - dt.timedelta(seconds=1)
        await fixture.set_queue_entered_at(
            older.id, offline_at - dt.timedelta(minutes=1)
        )
        await fixture.heartbeat(runner, offline_at - dt.timedelta(seconds=1))
        await store.runners.mark_runner_offline(runner.id, offline_at)

        owned = await fixture.machine(
            "owner-shared", fixture.ec.responsible_user_id, False
        )
        await fixture.limit(owned.id, 1)
        await fixture.fixed("owner-hold", owned.id)
        recent = await fixture.start(fixture.wf.id, fixture.ec)
        await store.runners.set_runner_shared_projects(
            owned.id, owned.owner_user_id, []
        )
        await engine.promote_queued_runs()
        await fixture.state(recent.id, "queued")
        failed = await fixture.state(older.id, "failed")
        assert failed.admission_state == "unstarted"
        assert "2 分钟" in failed.events[-1].message
        await store.runners.set_runner_shared_projects(
            runner.id, runner.owner_user_id, []
        )
        await engine.promote_queued_runs()
        revoked = await fixture.state(recent.id, "failed")
        assert "已无兼容" in revoked.events[-1].message
        defaults = await store.runners.resolve_runner_defaults(
            fixture.ec.responsible_user_id, fixture.ec.project_id
        )
        assert defaults.project_runner_mode == constants.RunnerSelectionModeAuto


@pytest.mark.parametrize("reconnects", [True, False], ids=["reconnects", "stays-offline"])
async def test_auto_assign_offline_grace_starts_when_busy_runner_disconnects(
    reconnects: bool,
) -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        runner = await fixture.machine("busy-shared", 2, False)
        await fixture.limit(runner.id, 1)
        holder = await fixture.start(fixture.wf.id, fixture.ec)
        waiting = await fixture.start(fixture.wf.id, fixture.ec)
        await fixture.state(holder.id, "running")
        await fixture.state(waiting.id, "queued")

        disconnected_at = (
            _utc_now().replace(microsecond=0)
            - AUTO_ASSIGN_OFFLINE_GRACE
            - dt.timedelta(seconds=1)
        )
        queued_at = disconnected_at - dt.timedelta(minutes=3)
        await fixture.set_queue_entered_at(waiting.id, queued_at)
        other = await fixture.machine("long-offline", 2, False)
        await store.runners.mark_runner_offline(
            other.id, queued_at - dt.timedelta(minutes=1)
        )
        await fixture.heartbeat(runner, disconnected_at - dt.timedelta(seconds=1))
        await fixture.sweep_at(disconnected_at - dt.timedelta(seconds=1))
        await fixture.state(waiting.id, "queued")

        await store.runners.mark_runner_offline(runner.id, disconnected_at)
        await fixture.sweep_at(disconnected_at + dt.timedelta(seconds=1))
        await fixture.state(waiting.id, "queued")

        if reconnects:
            await fixture.heartbeat(runner, disconnected_at + dt.timedelta(seconds=10))
            await fixture.release(holder.id)
            await engine.promote_queued_runs()
            got = await fixture.state(waiting.id, "running")
            assert got.execution_context.execution_runner_id == runner.id
            return
        await fixture.sweep_at(disconnected_at + AUTO_ASSIGN_OFFLINE_GRACE)
        await fixture.state(waiting.id, "queued")
        await fixture.sweep_at(
            disconnected_at + AUTO_ASSIGN_OFFLINE_GRACE + dt.timedelta(seconds=1)
        )
        failed = await fixture.state(waiting.id, "failed")
        event = failed.events[-1]
        assert event.type == constants.RunEventFailed
        assert "离线超过 2 分钟" in event.message


async def test_auto_assign_platform_pool_binding_and_compatibility() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        older = await fixture.machine("older-pool", 0, False)
        older.runner_version = constants.RunnerVersionDefaultSelection
        await store.runners.put_runner(older)
        repositories = [
            RepositoryContext(
                repository_id="origin",
                provider=constants.RepositoryProviderSSH,
            )
        ]
        with pytest.raises(Exception) as excinfo:
            await engine.start_with_repositories_context(
                fixture.wf.id, "", repositories, fixture.ec
            )
        assert "Git SSH" in str(excinfo.value)
        compatible = await fixture.machine("compatible-pool", 0, False)
        run = await engine.start_with_repositories_context(
            fixture.wf.id, "", repositories, fixture.ec
        )
        assert run.execution_context.execution_runner_id == compatible.id
        compatible.status = constants.RunnerStatusOffline
        await store.runners.put_runner(compatible)
        await fixture.machine("replacement-pool", 0, False)
        with pytest.raises(ValueError):
            await engine.bind_pool_runner(None, run, "work")
        stored = await store.runs.run_state(run.id)
        assert stored is not None
        assert stored.execution_context.execution_runner_id == compatible.id


@pytest.mark.skipif(
    not NativeSandboxAvailable(constants.SandboxDriverNative),
    reason="native sandbox unavailable",
)
async def test_auto_assign_can_run_on_local_platform() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        engine.configure_cloud_runner_pool(CloudRunnerPool())
        engine.configure_execution(
            "auto-worker", "auto-host", dt.timedelta(minutes=1), True
        )
        wf = replace(
            fixture.wf,
            id="local-auto",
            sandbox_profile_id=TEST_NATIVE_SANDBOX_ID,
            nodes=[WorkflowNode(id="gate", name="Gate", type="approval")],
        )
        await fixture.put_workflow(wf)
        run = await fixture.start(wf.id, fixture.ec)
        assert run.execution_context.execution_mode == constants.ExecutionModeCloud
        assert run.execution_context.execution_runner_id == ""
        assert (
            run.execution_context.execution_pool == constants.ExecutionPoolProjectAuto
        )
        assert not run.concurrency_exempt
        deadline = asyncio.get_running_loop().time() + 5.0
        got = None
        while asyncio.get_running_loop().time() < deadline:
            got = await store.runs.run_state(run.id)
            if got is not None and got.status == "waiting":
                break
            await asyncio.sleep(0.02)
        assert got is not None and got.status == "waiting"
        await _wait_scheduler_tasks(engine)


async def test_auto_assign_promotion_wake_across_processes() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        worker = Engine(
            store, new_manager_with_limit(tempfile.mkdtemp(prefix="hhcortex-worker-"), 1)
        )
        token = "promotion-fixture-token"
        worker.configure_control(ControlConfig(token=token))

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                header_token = ""
                for line in head.split("\r\n"):
                    if line.lower().startswith("x-agentflow-control-token:"):
                        header_token = line.split(":", 1)[1].strip()
                        break
                status, body = worker.handle_queued_run_promotion(header_token)
                payload = body.encode("utf-8")
                reason = "No Content" if status == 204 else "Unauthorized"
                writer.write(
                    f"HTTP/1.1 {status} {reason}\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    "Connection: close\r\n\r\n".encode("latin-1")
                    + payload
                )
                await writer.drain()
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            server_url = f"http://127.0.0.1:{port}"
            status, _ = worker.handle_queued_run_promotion("")
            assert status == 401
            engine.configure_control(
                ControlConfig(token=token, fallback_url=server_url)
            )
            await engine.promote_queued_runs_async()
            await asyncio.wait_for(worker.claim_kick.get(), timeout=1.0)
        finally:
            server.close()
            await server.wait_closed()


async def test_auto_assign_sop_idle_reclaim_promotes_and_retry_keeps_machine(
    tmp_path: Any,
) -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        runner = await fixture.machine("first-machine", 1, False)
        await fixture.limit(runner.id, 1)
        parent = await fixture.start(fixture.wf.id, fixture.ec)
        assert parent.execution_context.execution_runner_id == runner.id
        assert parent.concurrency_exempt
        child_ec = replace(
            fixture.ec,
            parent_run_id=parent.id,
            workspace_run_id=parent.id,
        )
        child = await fixture.start(fixture.wf.id, child_ec)
        assert child.status == "running"
        assert child.execution_context.execution_runner_id == runner.id
        assert child.concurrency_exempt
        await fixture.release(child.id)
        parent.status = "failed"
        work_node = (parent.nodes or {}).get("work")
        if work_node is None:
            work_node = NodeRun(node_id="work")
            parent.nodes["work"] = work_node
        work_node.status = "failed"
        await store.runs.put_run(parent)
        waiting = await fixture.start(fixture.wf.id, fixture.ec)
        await fixture.state(waiting.id, "queued")

        root = os.path.join(str(tmp_path), "target-checkout")
        os.makedirs(root, mode=0o700, exist_ok=True)
        with open(os.path.join(root, "kept.txt"), "w", encoding="utf-8") as handle:
            handle.write("from before reclaim")
        transfers = CheckpointTransfers()

        async def transport(_ctx: Any, run: Any, request: Any) -> Any:
            if run.execution_context.execution_runner_id != runner.id:
                return RunnerWorkspaceResponse(), RuntimeError(
                    "checkpoint was routed to "
                    + str(run.execution_context.execution_runner_id)
                )
            response = await transfers.handle(_ctx, root, request)
            return response, None

        engine.WorkspaceCheckpointTransport = transport
        try:
            now = _utc_now()
            idle_at = now - ConversationWorkspaceIdleTTL - dt.timedelta(minutes=1)
            await fixture.set_updated_at(parent.id, idle_at)
            parent = await fixture.state(parent.id, "failed")
            await engine.cleanup_workspace(parent, now)
            reclaimed = await store.runs.run_state(parent.id)
            loaded_parent = await store.runs.run_state(parent.id)
            meta = await store.runs.workspace_checkpoint(parent.id)
            assert reclaimed is not None
            assert not is_zero_time(reclaimed.workspace_cleaned_at)
            assert reclaimed.admission_state == "released"
            assert meta is not None
            assert meta.saved_at is not None
            assert meta.error == ""
            assert any(
                event.type == "workspace.reclaimed"
                for event in loaded_parent.events or []
            )
            await engine.promote_queued_runs()
            await fixture.state(waiting.id, "running")

            other = await fixture.machine("new-default", 1, False)
            await store.runners.set_project_default_runner(
                fixture.ec.responsible_user_id, fixture.ec.project_id, other.id
            )
            await engine.retry(parent.id, "", "", "")
            queued = await fixture.state(parent.id, "queued")
            assert queued.execution_context.execution_runner_id == runner.id
            assert queued.concurrency_exempt
            assert not is_zero_time(queued.workspace_cleaned_at)
            await engine.promote_queued_runs()
            await fixture.state(parent.id, "queued")
            await fixture.release(waiting.id)
            await engine.promote_queued_runs()
            got = await fixture.state(parent.id, "running")
            assert got.execution_context.execution_runner_id == runner.id
            assert (
                got.execution_context.execution_pool
                == constants.ExecutionPoolProjectAuto
            )
            assert not is_zero_time(got.workspace_cleaned_at)
            assert got.concurrency_exempt
        finally:
            transfers.close()


async def test_auto_assign_split_api_worker_sees_platform_online() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        engine.configure_cloud_runner_pool(CloudRunnerPool())
        assert not await engine.platform_runner_online(fixture.ec.project_id)
        await store.engine_instances.heartbeat_engine_instance(
            EngineInstance(
                instance_id="worker-live",
                role="worker",
                workspace_host="worker-host",
                control_url="http://127.0.0.1:18081",
            ),
            dt.timedelta(minutes=1),
        )
        assert await engine.platform_runner_online(fixture.ec.project_id)
        run = await fixture.start(fixture.wf.id, fixture.ec)
        assert run.status == "running"
        assert not run.concurrency_exempt
        assert run.execution_context.execution_mode == constants.ExecutionModeCloud
        assert run.execution_context.execution_runner_id == ""
        assert (
            run.execution_context.execution_pool == constants.ExecutionPoolProjectAuto
        )
        await store.engine_instances.delete_engine_instance("worker-live")
        assert not await engine.platform_runner_online(fixture.ec.project_id)


async def test_auto_assign_offline_cloud_pool_grace_publishes_failure_and_retries() -> None:
    async with _auto_assign_fixture() as fixture:
        engine = fixture.engine
        store = fixture.store
        pool = await fixture.machine("pool-only", 0, False)
        await fixture.limit("", 1)
        holder = await fixture.start(fixture.wf.id, fixture.ec)
        await fixture.state(holder.id, "running")
        waiting = await fixture.start(fixture.wf.id, fixture.ec)
        await fixture.state(waiting.id, "queued")

        queue, unsub = await engine.subscribe(waiting.id)
        try:
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
            offline_at = (
                _utc_now().replace(microsecond=0)
                - AUTO_ASSIGN_OFFLINE_GRACE
                - dt.timedelta(seconds=1)
            )
            heartbeat_timeout = dt.timedelta(seconds=90)
            await fixture.set_queue_entered_at(
                waiting.id, offline_at - dt.timedelta(minutes=2)
            )
            await fixture.heartbeat(
                pool,
                offline_at - heartbeat_timeout - dt.timedelta(seconds=1),
            )
            await store.runners.mark_offline_runners(heartbeat_timeout, offline_at)
            await fixture.sweep_at(offline_at + dt.timedelta(seconds=30))
            await fixture.state(waiting.id, "queued")

            await fixture.sweep_at(
                offline_at + AUTO_ASSIGN_OFFLINE_GRACE + dt.timedelta(seconds=1)
            )
            failed = await fixture.state(waiting.id, "failed")
            assert failed.admission_state == "unstarted"
            published = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert published.status == "failed"
        finally:
            unsub()

        await fixture.heartbeat(pool, _utc_now())
        await fixture.release(holder.id)
        await engine.retry(waiting.id, "", "", "")
        await fixture.state(waiting.id, "queued")
        await engine.promote_queued_runs()
        got = await fixture.state(waiting.id, "running")
        assert got.execution_context.execution_runner_id == pool.id
        assert not got.concurrency_exempt
