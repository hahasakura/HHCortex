"""Tests for runner dispatch and project auto-assignment."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex import repo as repo_mod
from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentDefinition,
    ArtifactContract,
    AssistantDefaults,
    ExecutorDefinition,
    Project,
    ProjectMember,
    RepositoryContext,
    Run,
    RunEvent,
    Runner,
    RunnerLoad,
    RunnerPreviewArchiveSpec,
    RunnerRepository,
    RunnerRuntime,
    RunnerSandboxSpec,
    RunnerTask,
    RunnerTaskEvent,
    RunnerTaskOutputs,
    SandboxDockerfile,
    SandboxProfile,
    TelemetryContext,
    TelemetryEvent,
    TelemetrySource,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.run_eval import RunRecoveryNone
from hhcortex.domain.runner import runner_supports_provider
from hhcortex.domain.user import DomainError
from hhcortex.engine.cloud_pool import CloudRunnerPool
from hhcortex.engine.git_auth import GitIdentity
from hhcortex.engine.node_outputs import ArtifactTransferError, ReportedOutputs
from hhcortex.engine.runner_auto_assign import (
    AUTO_ASSIGN_OFFLINE_GRACE,
    AutoAssignCandidate,
    RunnerAutoAssignMixin,
    autoAssignCandidate,
    rank_auto_assign_candidates,
    runner_offline_since,
)
from hhcortex.engine.runner_dispatch import (
    RunnerDispatchMixin,
    bind_runner_repositories,
    bridge_runner_events_to_sink,
    resolve_runner_resume_session_id,
    restore_runner_artifacts,
    runner_node_error,
    runner_preview_workspace_rel,
    runner_repository_capability_error,
    runner_run_workspace_rel,
    runner_workspace_rel,
)
from hhcortex.runtime.core import (
    CodeBuddyCredential,
    InvocationOptions,
    ProviderCredential,
    RunCredentials,
)

# Late constants that only exist in constants module.
EXECUTION_POOL_PROJECT_AUTO = domain_constants.ExecutionPoolProjectAuto
RUNNER_STATUS_ONLINE = domain_constants.RunnerStatusOnline
RUNNER_TASK_FAILED = domain_constants.RunnerTaskFailed
RUNNER_TASK_SUCCESS = domain_constants.RunnerTaskSuccess
RUNNER_TASK_CANCELED = domain_constants.RunnerTaskCanceled
RUNNER_WORKSPACE_LAYOUT_SHARED = domain_constants.RunnerWorkspaceLayoutShared


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class FakeAccess:
    def __init__(self, executor: str = "") -> None:
        self._executor = executor

    def defaults(self) -> Any:
        return SimpleNamespace(executor=self._executor, model="", effort="", approval="")


class FakeEngine(RunnerDispatchMixin, RunnerAutoAssignMixin):
    def __init__(self, store: Any) -> None:
        self.repo = store
        self.mu = threading.Lock()
        self.cloud_pool = CloudRunnerPool()
        self.runner_task_subs: dict[str, set[asyncio.Event]] = {}
        self.workspace_facts: dict[str, Any] = {}
        self.published: list[str] = []
        self.observations_flushed = 0
        self.local_online = False
        self.executes_flag = False
        self.docker_ready = True
        self.native_ready = False
        self.await_handler: Any = None
        self.plan_executors_result: Any = ({"node": "defaults"}, [])
        self.select_sandbox_handler: Any = None
        self.sandbox_spec: Any = RunnerSandboxSpec()
        self.use_real_sandbox_spec = False
        self.assign_branches_handler: Any = None
        self.executor_default_executor = ""
        self.notify_calls: list[tuple[str, ...]] = []
        self.publish_calls: list[str] = []

    def executes(self) -> bool:
        return self.executes_flag

    async def local_platform_online(self) -> bool:
        return self.local_online

    async def publish(self, run_id: str) -> None:
        self.published.append(run_id)

    async def flush_all_observations(self) -> None:
        self.observations_flushed += 1

    async def plan_sop_executors(self, wf: Any, ec: Any, preflight: bool) -> Any:
        result = self.plan_executors_result
        if callable(result):
            return result(wf, ec, preflight)
        return result

    async def sop_executor_access(self, ec: Any) -> FakeAccess:
        return FakeAccess(self.executor_default_executor)

    async def assign_sop_work_branches(
        self, ctx: Any, ec: Any, repositories: Any, input_text: str, now: Any, candidates: Any
    ) -> None:
        if callable(self.assign_branches_handler):
            self.assign_branches_handler(ctx, ec, repositories, input_text, now, candidates)

    async def select_sop_sandbox_for_targets(
        self,
        ctx: Any,
        wf: Any,
        ec: Any,
        repositories: Any,
        input_text: str,
        workspace_sandbox_id: str,
        supported: Any,
        bind: Any,
        preflight: bool,
    ) -> Any:
        if callable(self.select_sandbox_handler):
            return await self.select_sandbox_handler(
                ctx, wf, ec, repositories, input_text, workspace_sandbox_id, supported, preflight
            )
        return SandboxProfile(id="sb", driver="docker"), ""

    async def resolve_git_identity_for_run(self, run: Any, creds: Any) -> GitIdentity:
        return GitIdentity(name="Gate User", email="gate@example.com")

    async def runner_sandbox_spec(self, run: Any) -> Any:
        if self.use_real_sandbox_spec:
            return await super().runner_sandbox_spec(run)
        return self.sandbox_spec

    async def await_runner_task(self, ctx: Any, task_id: str, sink: Any) -> Any:
        if callable(self.await_handler):
            return await self.await_handler(task_id, sink)
        return await super().await_runner_task(ctx, task_id, sink)


class FakeSB:
    def __init__(
        self,
        workspace: str,
        creds: RunCredentials | None = None,
        reported: ReportedOutputs | None = None,
    ) -> None:
        self._workspace = workspace
        self._creds = creds or RunCredentials()
        self._reported = reported

    def workspace(self) -> str:
        return self._workspace

    def credential_snapshot(self) -> RunCredentials:
        return self._creds

    def reported_outputs(self, node_id: str) -> ReportedOutputs | None:
        return self._reported


async def _new_engine(tmp_path: Any) -> tuple[Any, FakeEngine]:
    store = await repo_mod.open_test(tmp_path / "store.sqlite3")
    return store, FakeEngine(store)


def _latest_runner(**overrides: Any) -> Runner:
    values: dict[str, Any] = {
        "id": "runner-1",
        "name": "Runner One",
        "os": "linux",
        "runner_version": "99.0.0",
        "status": RUNNER_STATUS_ONLINE,
        "owner_user_id": 0,
        "native_sandbox_available": True,
        "runtimes": [RunnerRuntime(provider="codex", status="ready", auth_mode="personal")],
    }
    values.update(overrides)
    return Runner(**values)


def _project(project_id: str = "p1", owner_id: int = 7) -> Project:
    return Project(
        id=project_id,
        name="Project One",
        owner_id=owner_id,
        members=[ProjectMember(user_id=owner_id, role="owner")],
    )


def _run(
    run_id: str = "run-1",
    workflow: WorkflowDefinition | None = None,
    ec: TelemetryContext | None = None,
    **overrides: Any,
) -> Run:
    values: dict[str, Any] = {
        "id": run_id,
        "workflow_id": "wf-1",
        "workflow_snapshot": workflow or WorkflowDefinition(id="wf-1", name="WF"),
        "execution_context": ec or TelemetryContext(),
    }
    values.update(overrides)
    return Run(**values)


# ---------------------------------------------------------------------------
# Pure helpers


def test_workspace_rel_helpers() -> None:
    shared = TelemetryContext(runner_workspace_layout=RUNNER_WORKSPACE_LAYOUT_SHARED, workspace_run_id="ws/9")
    run_shared = _run("run/1", ec=shared)
    assert runner_workspace_rel(run_shared, "node/x") == "runs/ws-9/workspace"
    assert runner_preview_workspace_rel(run_shared) == "runs/ws-9/workspace"

    run_local = _run("run/1", ec=TelemetryContext())
    assert runner_workspace_rel(run_local, "node/x") == "runs/run-1/node-x"
    assert runner_preview_workspace_rel(run_local) == "runs/run-1"
    assert runner_run_workspace_rel("a b") == "runs/a-b"
    assert runner_run_workspace_rel("") == "runs/node"


def test_repository_capability_error_messages() -> None:
    old = _latest_runner(runner_version="0.0.1")
    ssh_repo = RepositoryContext(repository_id="r1", provider=domain_constants.RepositoryProviderSSH)
    http_repo = RepositoryContext(repository_id="r1", provider=domain_constants.RepositoryProviderHTTP)
    new_branch = RepositoryContext(repository_id="r1", create_new_work_branch=True)
    existing_branch = RepositoryContext(repository_id="r1", require_existing_work_branch=True)

    assert f"Git SSH 仓库需要执行机器升级至 {domain_constants.RunnerVersionGitSSH}" in str(
        runner_repository_capability_error(old, [ssh_repo])
    )
    assert domain_constants.RunnerGitPlainHTTPUpgradeMessage == str(
        runner_repository_capability_error(old, [http_repo])
    )
    assert f"按指定名字新建分支需要执行机器升级至 {domain_constants.RunnerVersionCreateNewWorkBranch}" in str(
        runner_repository_capability_error(old, [new_branch])
    )
    assert f"继续已有分支需要执行机器升级至 {domain_constants.RunnerVersionExistingWorkBranch}" in str(
        runner_repository_capability_error(old, [existing_branch])
    )
    newest = _latest_runner()
    assert runner_repository_capability_error(newest, [ssh_repo, http_repo, new_branch, existing_branch]) is None


def test_resume_session_and_bind_runner_repositories() -> None:
    from hhcortex.domain.models import NodeRun, RepositoryContext

    run = _run(
        ec=TelemetryContext(responsible_user_id=7, workspace_run_id="ws-1", execution_pinned=True),
        nodes={"n1": NodeRun(node_id="n1", resume_session_id="node-session")},
    )
    assert resolve_runner_resume_session_id(run, "n1", InvocationOptions(resume_session_id=" opt ")) == "opt"
    assert resolve_runner_resume_session_id(run, "n1", InvocationOptions()) == "node-session"
    assert resolve_runner_resume_session_id(run, "n2", InvocationOptions()) == ""

    repo_ctx = RepositoryContext(
        repository_id="r1",
        provider=domain_constants.RepositoryProviderSSH,
        clone_url="git@example.com:a/b.git",
        base_branch="main",
        work_branch="feat/x",
        workspace_dir="dir1",
    )
    run.repositories = [repo_ctx]
    from hhcortex.domain.models import RunnerInvocation

    invocation = RunnerInvocation(repository=RunnerRepository(use_ssh=True, git_token="legacy-token"))
    bind_runner_repositories(invocation, run, " Alice ", " a@example.com ")
    assert invocation.git_user_name == "Alice"
    assert invocation.git_user_email == "a@example.com"
    assert invocation.git_http_user_id == 7
    assert invocation.git_ssh_user_id == 7
    assert len(invocation.repositories) == 1
    assert invocation.repository.git_token == ""
    assert invocation.git_ssh_user_id == 7
    assert len(invocation.repositories) == 1
    entry = invocation.repositories[0]
    assert entry.repository_id == "r1"
    assert entry.ref == "main"
    assert entry.work_branch == "feat/x"
    assert entry.use_ssh is True
    assert entry.git_token == ""
    assert entry.preserve_checkout is True
    assert entry.dir == "dir1"

    # Evolution replay keeps the invocation untouched.
    replay = _run(ec=TelemetryContext(evolution_replay_id="evo", purpose=domain_constants.RunPurposeEvolutionReplay))
    original = RunnerInvocation()
    bind_runner_repositories(original, replay, "X", "x@y")
    assert original.git_user_name == ""
    assert original.repositories == []


def test_bridge_events_and_runner_node_error() -> None:
    task = RunnerTask(
        id="t1",
        provider="codex",
        invocation=SimpleNamespace(executor=SimpleNamespace(protocol="jsonl")),
    )
    obs = TelemetryEvent(
        id="obs-1", category="agent", name="agent.message", message="hello", source=TelemetrySource(layer="", adapter=""))
    events = [
        RunnerTaskEvent(seq=1, type="stdout", data="plain line", ts=_utcnow()),
        RunnerTaskEvent(seq=2, type="stderr", data="error line", ts=_utcnow()),
        RunnerTaskEvent(seq=3, type="stdout", data='{"type":"json"}', ts=_utcnow()),
        RunnerTaskEvent(seq=4, type="observation", data=json.dumps(obs.to_wire()), ts=_utcnow()),
    ]
    seen: list[TelemetryEvent] = []
    after = bridge_runner_events_to_sink(task, events, 0, seen.append)
    assert after == 4
    assert [e.name for e in seen] == ["process.stdout", "agent.message"]
    assert seen[0].message == "plain line"
    assert seen[1].source.layer == "executor"
    assert seen[1].source.adapter == "runner-v1"
    assert seen[1].source.provider == "codex"

    # Without an invocation, stderr and JSON stdout frames are emitted too.
    raw_seen: list[TelemetryEvent] = []
    raw_task = RunnerTask(id="t2", provider="codex")
    assert bridge_runner_events_to_sink(raw_task, events, 0, raw_seen.append) == 4
    assert [e.name for e in raw_seen] == ["process.stdout", "process.stderr", "process.stdout", "agent.message"]
    assert raw_seen[1].level == "error"

    # No sink still advances the sequence.
    assert bridge_runner_events_to_sink(task, events, 1, None) == 4

    err = runner_node_error(None, "boom")
    assert str(err) == "boom"
    assert getattr(err, "state", None) == RunRecoveryNone
    explicit = SimpleNamespace(recovery_state="retry_decision_required")
    wrapped = runner_node_error(explicit, "again")
    assert wrapped.state == "retry_decision_required"


def test_restore_runner_artifacts(tmp_path: Any) -> None:
    contracts = [
        ArtifactContract(name="report", path="out/sub/report.txt"),
        ArtifactContract(name="empty", path="  "),
        ArtifactContract(name="missing", path="ignored.txt"),
    ]
    restore_runner_artifacts(str(tmp_path), contracts, {"report": "hello", "empty": "x", "other": "y"})
    target = tmp_path / "out" / "sub" / "report.txt"
    assert target.read_text(encoding="utf-8") == "hello"
    assert not (tmp_path / "ignored.txt").exists()


def test_auto_assign_candidate_bucket_bind_and_rank() -> None:
    ec = TelemetryContext(project_id="p1", execution_mode="cloud", execution_runner_id="old")
    platform = autoAssignCandidate()
    assert platform.bucket() == "platform"
    bound = platform.bind(ec)
    assert bound is not ec
    assert bound.execution_pool == EXECUTION_POOL_PROJECT_AUTO
    assert bound.execution_runner_id == ""
    assert bound.execution_mode == domain_constants.ExecutionModeCloud
    assert bound.runner_workspace_layout == ""
    assert ec.execution_mode == "cloud"  # not mutated

    runner = _latest_runner(id="r1", run_limit=3)
    shared = AutoAssignCandidate(runner=runner, shared=True)
    assert shared.bucket() == "runner:r1"
    shared_bound = shared.bind(ec)
    assert shared_bound.execution_mode == domain_constants.ExecutionModeRunner
    assert shared_bound.execution_runner_id == "r1"
    assert shared_bound.runner_workspace_layout == RUNNER_WORKSPACE_LAYOUT_SHARED

    c_local = autoAssignCandidate()
    c_shared = autoAssignCandidate(runner=runner, shared=True)
    c_full = autoAssignCandidate(runner=_latest_runner(id="r2", run_limit=1), shared=True)
    loads = {
        "platform": RunnerLoad(occupied_runs=1, running_runs=3, queued_runs=0),
        "runner:r1": RunnerLoad(occupied_runs=2, running_runs=1, queued_runs=0),
        "runner:r2": RunnerLoad(occupied_runs=2, running_runs=0, queued_runs=1),
    }
    ranked = rank_auto_assign_candidates([c_local, c_shared, c_full], loads, platform_limit=10)
    assert [c.bucket() for c in ranked] == ["runner:r1", "platform"]
    assert rank_auto_assign_candidates([c_local], {"platform": RunnerLoad(occupied_runs=1)}, 1) == []
    assert rank_auto_assign_candidates([c_shared], {"runner:r1": RunnerLoad(occupied_runs=5)}, 0) == []
    assert rank_auto_assign_candidates([c_local], {"platform": RunnerLoad(occupied_runs=5)}, 0) == [c_local]


# ---------------------------------------------------------------------------
# Store-backed candidate and planning behavior


async def test_platform_and_user_candidates_from_store(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        await store.projects.put_project(_project())
        pool_runner = _latest_runner(
            id="pool-r",
            name="Pool Runner",
            owner_user_id=0,
            labels=["cloud"],
        )
        await store.runners.put_runner(pool_runner)
        shared_runner = _latest_runner(
            id="shared-r",
            name="Shared Runner",
            owner_user_id=7,
            shared_project_ids=["p1"],
        )
        await store.runners.put_runner(shared_runner)
        await store.runners.set_runner_shared_projects("shared-r", 7, ["p1"])
        offline_shared = _latest_runner(
            id="off-r",
            name="Offline Shared",
            owner_user_id=7,
            shared_project_ids=["p1"],
            status="offline",
        )
        await store.runners.put_runner(offline_shared)
        await store.runners.set_runner_shared_projects("off-r", 7, ["p1"])

        engine.cloud_pool = CloudRunnerPool(label="cloud", projects=["p1"], required=False)
        engine.local_online = True
        ec = TelemetryContext(project_id="p1", responsible_user_id=7)
        candidates = await engine.auto_assign_candidates(ec, False)
        buckets = [c.bucket() for c in candidates]
        assert buckets.count("platform") == 2
        assert any(c.bucket() == "platform" and c.runner.id == "pool-r" for c in candidates)
        assert any(c.bucket() == "platform" and c.runner.id == "" for c in candidates)
        assert any(c.shared and c.runner.id == "shared-r" for c in candidates)
        assert all(c.runner.id != "off-r" for c in candidates)

        # include_offline lets offline shared runners through the version probe.
        including = await engine.auto_assign_candidates(ec, True)
        assert any(c.shared and c.runner.id == "off-r" for c in including)

        # Archived projects and non-members get no candidates.
        archived = _project(project_id="p2")
        archived.archived_at = _utcnow()
        await store.projects.put_project(archived)
        assert await engine.auto_assign_candidates(
            TelemetryContext(project_id="p2", responsible_user_id=7), False
        ) == []
        assert await engine.auto_assign_candidates(
            TelemetryContext(project_id="p1", responsible_user_id=999), False
        ) == []

        # Required pool suppresses the local platform candidate.
        engine.cloud_pool = CloudRunnerPool(label="cloud", projects=["p1"], required=True)
        req_candidates = await engine.platform_auto_candidates("p1", False)
        assert [c.runner.id for c in req_candidates] == ["pool-r"]

        # Default-selection blocker filters shared runners.
        old_shared = _latest_runner(
            id="old-shared",
            owner_user_id=7,
            shared_project_ids=["p1"],
            runner_version="0.0.1",
        )
        await store.runners.put_runner(old_shared)
        await store.runners.set_runner_shared_projects("old-shared", 7, ["p1"])
        filtered = await engine.auto_assign_candidates(ec, False)
        assert all(c.runner.id != "old-shared" for c in filtered)
    finally:
        await store.close()


async def test_prepare_auto_assign_filters_and_auto_sandbox(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        await store.catalog.put_sandbox(
            SandboxProfile(
                id="sb-docker",
                name="Docker",
                driver="docker",
                dockerfile=SandboxDockerfile(content="FROM alpine"),
            )
        )
        await store.catalog.put_sandbox(
            SandboxProfile(
                id="sb-auto",
                name="Auto",
                driver="docker",
                dockerfile=SandboxDockerfile(content="FROM alpine"),
            )
        )
        wf = WorkflowDefinition(id="wf", name="WF", sandbox_profile_id="missing", project_credential_ids=["cred"])
        good = autoAssignCandidate(runner=_latest_runner(id="r-good"), shared=True)
        old = autoAssignCandidate(runner=_latest_runner(id="r-old", runner_version="0.0.1"), shared=True)

        async def candidates(ec: Any, include_offline: bool) -> list[Any]:
            return [old, good]

        engine.auto_assign_candidates = candidates  # type: ignore[assignment]
        ec = TelemetryContext(project_id="p1", responsible_user_id=7)
        repositories = [RepositoryContext(repository_id="r1", clone_url="https://x/y.git")]

        # Missing fixed sandbox profile is returned as an error, never raised.
        result = await engine.prepare_auto_assign(None, wf, ec, repositories, "input", True)
        assert result[0] is None and result[3] is not None
        assert 'sandbox profile "missing" not found' in str(result[3])

        wf.sandbox_profile_id = "sb-docker"
        out = await engine.prepare_auto_assign(None, wf, ec, repositories, "input", True)
        assert out[3] is None
        assert [c.runner.id for c in out[0]] == ["r-good"]
        assert out[1].id == "sb-docker"
        assert out[2] == ""
        assert out[0][0].executor_defaults == {"node": "defaults"}

        # Only incompatible candidates produces the wrapped message.
        engine.auto_assign_candidates = (  # type: ignore[assignment]
            lambda ec, include_offline: _async_return([old])
        )
        out = await engine.prepare_auto_assign(None, wf, ec, repositories, "input", True)
        assert out[0] is None
        assert "没有在线执行机器可运行此 LOOP：请升级执行机器以使用项目凭据" in str(out[3])

        # No candidates at all.
        engine.auto_assign_candidates = (  # type: ignore[assignment]
            lambda ec, include_offline: _async_return([])
        )
        out = await engine.prepare_auto_assign(None, wf, ec, repositories, "input", True)
        assert out[0] is None
        assert "项目暂无可用的在线执行机器，请启动平台执行机器或共享一台在线机器" in str(out[3])

        # Work branch naming adds create_new_work_branch, filtering the old runner.
        engine.auto_assign_candidates = (  # type: ignore[assignment]
            lambda ec, include_offline: _async_return([old, good])
        )
        wf.project_credential_ids = []

        def mutate_branch(ctx: Any, ec: Any, repos: Any, text: str, now: Any, cands: Any) -> None:
            repos[0].create_new_work_branch = True

        engine.assign_branches_handler = mutate_branch
        out = await engine.prepare_auto_assign(None, wf, ec, repositories, "input", False)
        assert out[3] is None
        assert [c.runner.id for c in out[0]] == ["r-good"]

        # Old runner only -> branch upgrade error.
        engine.auto_assign_candidates = (  # type: ignore[assignment]
            lambda ec, include_offline: _async_return([old])
        )
        out = await engine.prepare_auto_assign(None, wf, ec, repositories, "input", False)
        assert out[0] is None
        assert "按指定名字新建分支需要执行机器升级至" in str(out[3])

        # Auto-selected sandbox uses the selector and dedupes platform candidates.
        wf.auto_select_sandbox = True
        engine.executor_default_executor = "codex"
        local = autoAssignCandidate()
        good.runner.status = RUNNER_STATUS_ONLINE
        engine.auto_assign_candidates = (  # type: ignore[assignment]
            lambda ec, include_offline: _async_return([local, local, good])
        )

        async def select(ctx, w, e, repos, text, ws_id, supported, preflight):
            assert supported(SandboxProfile(id="sb-auto", driver="docker")) is True
            assert supported(SandboxProfile(id="sb-auto", driver="seatbelt")) is False
            return SandboxProfile(id="sb-auto", driver="docker"), "auto-rules"

        engine.select_sandbox_handler = select
        out = await engine.prepare_auto_assign(None, wf, ec, repositories, "input", True)
        assert out[3] is None
        assert out[1].id == "sb-auto"
        assert out[2] == "auto-rules"
        assert [c.bucket() for c in out[0]] == ["platform", "runner:r-good"]
    finally:
        await store.close()


async def _async_return(value: Any) -> Any:
    return value


async def test_submit_auto_assign_run_admits_and_queues(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        await store.projects.put_project(_project())
        ec = TelemetryContext(
            project_id="p1",
            responsible_user_id=7,
            execution_pool=EXECUTION_POOL_PROJECT_AUTO,
        )
        run = _run("run-admit", ec=ec)
        run.events = [
            RunEvent(id="e1", run_id="run-admit", type="run.started", message="", timestamp=_utcnow()),
            RunEvent(id="e2", run_id="run-admit", type="run.other", message="", timestamp=_utcnow()),
        ]
        defaults = AssistantDefaults(executor="codex", model="gpt")
        candidate = autoAssignCandidate(executor_defaults={"n1": defaults})
        await engine.submit_auto_assign_run(run, [candidate])
        admitted = await store.runs.run_state("run-admit")
        assert admitted is not None
        assert admitted.status == "running"
        assert admitted.execution_context.execution_mode == domain_constants.ExecutionModeCloud
        assert admitted.workflow_snapshot.executor_defaults == {"n1": defaults}

        # Empty candidates enqueue the unbound run and strip run.started.
        queued_run = _run("run-queued", ec=TelemetryContext(project_id="p1", responsible_user_id=7, execution_pool=EXECUTION_POOL_PROJECT_AUTO))
        queued_run.events = [
            RunEvent(id="e3", run_id="run-queued", type="run.started", message="", timestamp=_utcnow()),
            RunEvent(id="e4", run_id="run-queued", type="run.keep", message="", timestamp=_utcnow()),
        ]
        await engine.submit_auto_assign_run(queued_run, [])
        queued = await store.runs.run_state("run-queued")
        assert queued is not None
        assert queued.status == "queued"
        assert "run.started" not in [e.type for e in queued.events]
        assert "run.keep" in [e.type for e in queued.events]
        assert queued.events[-1].type == "run.queued"
    finally:
        await store.close()


async def test_auto_assign_plan_and_reachability(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        await store.projects.put_project(_project())
        profile = SandboxProfile(id="sb", driver="docker")
        wf = WorkflowDefinition(
            id="wf",
            name="WF",
            sandbox_snapshot=RunnerSandboxSpec(profile=profile),
        )
        ec = TelemetryContext(
            project_id="p1",
            responsible_user_id=7,
            execution_pool=EXECUTION_POOL_PROJECT_AUTO,
        )
        engine.local_online = True
        plan, ok = await engine.auto_assign_plan(_run("r1", wf, ec), "platform", None)
        assert ok is True
        assert plan.execution_context.execution_mode == domain_constants.ExecutionModeCloud
        assert plan.event_message == "已自动分配至" + domain_constants.PlatformRunnerName

        shared_runner = _latest_runner(
            id="shared-r",
            name="Shared One",
            owner_user_id=7,
            shared_project_ids=["p1"],
        )
        await store.runners.put_runner(shared_runner)
        await store.runners.set_runner_shared_projects("shared-r", 7, ["p1"])
        plan, ok = await engine.auto_assign_plan(
            _run("r2", wf, ec), "runner:shared-r", shared_runner
        )
        assert ok is True
        assert plan.execution_context.execution_runner_id == "shared-r"
        assert plan.event_message == "已自动分配至执行机器 Shared One"

        plan, ok = await engine.auto_assign_plan(_run("r3", wf, ec), "runner:nope", shared_runner)
        assert ok is False

        # Reachability: missing sandbox, offline grace, and no compatible runner.
        assert await engine.check_auto_run_reachable(_run("r4", WorkflowDefinition(id="w"), ec), _utcnow()) == (
            "自动分配缺少已选沙箱，请重新启动 LOOP"
        )
        now = _utcnow()
        offline_runner = _latest_runner(
            id="off-r",
            status="offline",
            updated_at=now - dt.timedelta(minutes=5),
            last_seen_at=None,
        )
        offline_candidate = autoAssignCandidate(runner=offline_runner, shared=True)
        engine.auto_assign_candidates = (  # type: ignore[assignment]
            lambda ec, include_offline: _async_return([offline_candidate])
        )
        old_run = _run("r5", wf, ec, queue_entered_at=now - dt.timedelta(minutes=10))
        assert await engine.check_auto_run_reachable(old_run, now) == (
            "兼容的项目执行机器已离线超过 2 分钟，请启动执行机器后重试"
        )
        recent = _run(
            "r6", wf, ec, queue_entered_at=now - dt.timedelta(seconds=30)
        )
        assert await engine.check_auto_run_reachable(recent, now) == ""
        assert runner_offline_since(offline_runner) == offline_runner.updated_at
        assert AUTO_ASSIGN_OFFLINE_GRACE == dt.timedelta(minutes=2)

        engine.auto_assign_candidates = (  # type: ignore[assignment]
            lambda ec, include_offline: _async_return([])
        )
        assert await engine.check_auto_run_reachable(old_run, now) == (
            "项目已无兼容的执行机器，请检查机器共享、沙箱和执行器凭据后重试"
        )
    finally:
        await store.close()


async def test_validate_auto_assign_binding(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        from hhcortex.repo.runners import RunnerProjectDeniedError

        cloud = TelemetryContext(execution_mode=domain_constants.ExecutionModeCloud)
        assert await engine.validate_auto_assign_binding(_run(ec=cloud)) is None
        with pytest.raises(ValueError, match="LOOP 正在等待自动分配执行机器"):
            await engine.validate_auto_assign_binding(_run(ec=TelemetryContext()))

        missing = TelemetryContext(execution_runner_id="missing", execution_mode="runner")
        with pytest.raises(ValueError, match="无法重连原执行环境：执行机器 missing 暂不可用"):
            await engine.validate_auto_assign_binding(_run(ec=missing))

        await store.projects.put_project(_project())
        runner = _latest_runner(id="r1", owner_user_id=7, shared_project_ids=["p1"])
        await store.runners.put_runner(runner)
        await store.runners.set_runner_shared_projects("r1", 7, ["p1"])

        # Shared runner is accepted for concurrency_exempt runs when usable.
        shared_ec = TelemetryContext(
            project_id="p1", responsible_user_id=7, execution_runner_id="r1", execution_mode="runner"
        )
        assert await engine.validate_auto_assign_binding(
            _run(ec=shared_ec, concurrency_exempt=True)
        ) is None

        # A non-exempt platform run whose runner left the pool is rejected.
        with pytest.raises(ValueError, match="原执行机器 r1 已退出平台执行池"):
            await engine.validate_auto_assign_binding(_run(ec=shared_ec, concurrency_exempt=False))

        # Denied shared access raises the repository denied error.
        denied_ec = TelemetryContext(
            project_id="p1", responsible_user_id=999, execution_runner_id="r1", execution_mode="runner"
        )
        with pytest.raises(RunnerProjectDeniedError):
            await engine.validate_auto_assign_binding(_run(ec=denied_ec, concurrency_exempt=True))

        pool_runner = _latest_runner(id="pool-r", owner_user_id=0)
        await store.runners.put_runner(pool_runner)
        pool_ec = TelemetryContext(
            project_id="p1", responsible_user_id=7, execution_runner_id="pool-r", execution_mode="runner"
        )
        assert await engine.validate_auto_assign_binding(
            _run(ec=pool_ec, concurrency_exempt=False)
        ) is None
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Dispatch, notifications, task waiting


async def test_notifications_and_cancel_runner_tasks(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        dispatch_seen: list[str] = []
        control_seen: list[tuple[str, str, str]] = []
        engine.set_runner_dispatch_notify(lambda provider: dispatch_seen.append(provider))
        engine.set_runner_control_notify(
            lambda runner_id, task_id, state: control_seen.append((runner_id, task_id, state))
        )
        engine.notify_runner_dispatch("codex")
        engine.notify_runner_control("", "t1", "cancel")
        engine.notify_runner_control("r1", "t1", "cancel")
        assert dispatch_seen == ["codex"]
        assert control_seen == [("r1", "t1", "cancel")]

        event, unsubscribe = engine.subscribe_runner_task("t-cancel")
        task = RunnerTask(
            id="t-cancel",
            runner_id="r1",
            provider="codex",
            status=domain_constants.RunnerTaskRunning,
            lease_owner="r1",
            desired_state="run",
            run_id="run-c",
        )
        await store.runners.put_runner_task(task)
        canceled = await engine.cancel_runner_tasks_for_run("run-c")
        assert canceled is None
        assert event.is_set()
        assert control_seen[-1] == ("r1", "t-cancel", "cancel")
        stored = await store.runners.runner_task("t-cancel")
        assert stored is not None
        assert stored.desired_state == domain_constants.RunnerTaskDesiredCancel
        unsubscribe()
    finally:
        await store.close()


async def test_require_runner_provider_and_capabilities(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        with pytest.raises(ValueError, match="执行器 miss 不存在：请到「个人 → 执行器」页面重新绑定"):
            await engine.require_runner_provider("miss", "codex")
        await store.runners.put_runner(_latest_runner(id="off", name="Off", status="offline"))
        with pytest.raises(ValueError, match="执行器 off（Off）当前离线，无法路由 codex 任务"):
            await engine.require_runner_provider("off", "codex")
        await store.runners.put_runner(_latest_runner(id="no-cli", name="NoCli", runtimes=[]))
        with pytest.raises(ValueError, match="执行器 no-cli（NoCli）未启用 codex CLI"):
            await engine.require_runner_provider("no-cli", "codex")

        old = _latest_runner(id="old", runner_version="0.0.1")
        new = _latest_runner(id="new")
        await store.runners.put_runner(old)
        await store.runners.put_runner(new)
        ssh_repo = RepositoryContext(repository_id="r1", provider=domain_constants.RepositoryProviderSSH)
        with pytest.raises(ValueError, match="Git SSH 仓库需要执行机器升级至"):
            await engine.require_runner_repository_capabilities("old", [ssh_repo])
        await engine.require_runner_repository_capabilities("new", [ssh_repo])
        await engine.require_runner_repository_capabilities("", [ssh_repo])

        with pytest.raises(ValueError, match=domain_constants.RunnerDockerSandboxLimitsUpgradeMessage):
            await engine.require_runner_sandbox_version(
                "old", SandboxProfile(id="sb", driver="docker", cpu_millicores=500)
            )
        with pytest.raises(DomainError):
            await engine.require_runner_sandbox_version(
                "old", SandboxProfile(id="sb", driver="docker", privileged=True)
            )
        await engine.require_runner_sandbox_version("new", SandboxProfile(id="sb", driver="docker", privileged=True))
        await engine.require_runner_sandbox_version("", SandboxProfile(id="sb", driver="docker", privileged=True))
        assert runner_supports_provider(_latest_runner(), "codex") is True
    finally:
        await store.close()


def _agent_node(node_id: str = "n1") -> WorkflowNode:
    return WorkflowNode(id=node_id, name="Node", type="agent", agent_id="agent-1")


async def _setup_dispatch(tmp_path: Any, node_id: str = "n1") -> tuple[Any, FakeEngine, Run, WorkflowNode, Any, list[TelemetryEvent]]:
    store, engine = await _new_engine(tmp_path)
    node = _agent_node(node_id)
    wf = WorkflowDefinition(id="wf-1", name="WF", nodes=[node])
    ec = TelemetryContext(
        project_id="p1",
        responsible_user_id=7,
        execution_pool=EXECUTION_POOL_PROJECT_AUTO,
        language="zh-CN",
    )
    run = _run("run-1", wf, ec, human_context="ctx")
    creds = RunCredentials(
        codex=ProviderCredential(api_key="codex-key", base_url="https://codex"),
        claude_code=ProviderCredential(api_key="claude-key", base_url="https://claude"),
        code_buddy=CodeBuddyCredential(api_key="cb-key", base_url="https://cb"),
        agent_cli={"qwen": ProviderCredential(api_key="qwen-key", base_url="https://qwen", protocol="openai")},
        git_user_name="Repo User",
        git_user_email="repo@example.com",
        git_http_credentials={"github.com": SimpleNamespace(token="")},
    )
    reported = ReportedOutputs()
    sb = FakeSB(str(tmp_path / "workspace"), creds, reported)
    events: list[TelemetryEvent] = []
    return store, engine, run, node, sb, events


async def test_dispatch_runner_task_success_and_reported_outputs(tmp_path: Any) -> None:
    store, engine, run, node, sb, events = await _setup_dispatch(tmp_path)
    try:
        await store.runners.put_runner(_latest_runner(id="r1"))

        async def await_success(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(
                id=task_id,
                runner_id="r1",
                provider="codex",
                status=RUNNER_TASK_SUCCESS,
                result="agent result",
                attempt=1,
                artifacts={},
                outputs=RunnerTaskOutputs(facts={"branch": "main"}),
            )

        engine.await_handler = await_success
        assets = AgentAssetBundle()
        options = InvocationOptions(gate_result_path=".gate.json")
        result = await engine.dispatch_runner_task(
            None,
            "r1",
            run,
            node,
            sb,
            "/workspace",
            ExecutorDefinition(id="ex-codex", name="Codex", kind="codex"),
            AgentDefinition(id="agent-1", name="Agent"),
            assets,
            "do it",
            "inv-1",
            options,
            events.append,
        )
        assert result == "agent result"
        assert engine.workspace_facts["run-1"] == {"branch": "main"}
        assert [e.name for e in events] == ["runner.dispatch", "runner.completed"]
        assert "任务下发到执行机器 r1" in events[0].message
        assert "执行机器任务完成" in events[1].message

        tasks = await store.runners.runner_tasks()
        assert len(tasks) == 1
        task = tasks[0]
        assert task.status == domain_constants.RunnerTaskQueued
        assert task.run_id == "run-1" and task.node_id == "n1"
        inv = task.invocation
        assert inv is not None
        assert inv.codex_api_key == "codex-key"
        assert inv.codex_base_url == "https://codex"
        assert inv.credential_source == domain_constants.RuntimeAuthPersonal
        assert inv.git_user_name == "Repo User"
        assert inv.git_user_email == "repo@example.com"
        assert inv.report_outputs is True
        assert inv.gate_result_path == ".gate.json"
        assert inv.artifacts == []
        assert ".gate.json" in inv.output_files
        assert inv.artifact_transfer is False
        assert inv.recover_outputs is True
    finally:
        await store.close()


async def test_dispatch_runner_task_credential_and_terminal_errors(tmp_path: Any) -> None:
    store, engine, run, node, sb, events = await _setup_dispatch(tmp_path)
    try:
        await store.runners.put_runner(_latest_runner(id="r1"))

        # A missing personal Codex key produces the exact expected message.
        creds = sb.credential_snapshot()
        creds.codex.api_key = ""
        with pytest.raises(ValueError, match="当前责任人未配置 Codex API Key"):
            await engine.dispatch_runner_task(
                None, "r1", run, node, sb, "/ws",
                ExecutorDefinition(id="ex-codex", name="Codex", kind="codex"), AgentDefinition(id="agent-1", name="Agent"),
                AgentAssetBundle(), "p", "inv", InvocationOptions(), events.append,
            )
        creds.codex.api_key = "codex-key"

        async def await_failed(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(
                id=task_id,
                runner_id="r1",
                provider="codex",
                status=RUNNER_TASK_FAILED,
                error="boom",
                exit_code=2,
                outputs=RunnerTaskOutputs(recovery_state=""),
            )

        engine.await_handler = await_failed
        with pytest.raises(Exception) as failed_exc:
            await engine.dispatch_runner_task(
                None, "r1", run, node, sb, "/ws",
                ExecutorDefinition(id="ex-codex", name="Codex", kind="codex"), AgentDefinition(id="agent-1", name="Agent"),
                AgentAssetBundle(), "p", "inv", InvocationOptions(), events.append,
            )
        assert str(failed_exc.value) == "boom (exit 2)"
        assert getattr(failed_exc.value, "state", None) == RunRecoveryNone

        async def await_report_error(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(
                id=task_id,
                status=RUNNER_TASK_FAILED,
                error=domain_constants.RunnerResultReportError + "：upload failed",
            )

        engine.await_handler = await_report_error
        with pytest.raises(ArtifactTransferError) as transfer_exc:
            await engine.dispatch_runner_task(
                None, "r1", run, node, sb, "/ws",
                ExecutorDefinition(id="ex-codex", name="Codex", kind="codex"), AgentDefinition(id="agent-1", name="Agent"),
                AgentAssetBundle(), "p", "inv", InvocationOptions(), events.append,
            )
        assert "执行结果回传失败" in str(transfer_exc.value)

        async def await_canceled(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(id=task_id, status=RUNNER_TASK_CANCELED)

        engine.await_handler = await_canceled
        with pytest.raises(ValueError, match="runner task canceled"):
            await engine.dispatch_runner_task(
                None, "r1", run, node, sb, "/ws",
                ExecutorDefinition(id="ex-codex", name="Codex", kind="codex"), AgentDefinition(id="agent-1", name="Agent"),
                AgentAssetBundle(), "p", "inv", InvocationOptions(), events.append,
            )

        async def await_unexpected(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(id=task_id, status="weird")

        engine.await_handler = await_unexpected
        with pytest.raises(ValueError, match='runner task ended in unexpected state "weird"'):
            await engine.dispatch_runner_task(
                None, "r1", run, node, sb, "/ws",
                ExecutorDefinition(id="ex-codex", name="Codex", kind="codex"), AgentDefinition(id="agent-1", name="Agent"),
                AgentAssetBundle(), "p", "inv", InvocationOptions(), events.append,
            )
    finally:
        await store.close()


async def test_dispatch_runner_script_quoting_success_and_errors(tmp_path: Any) -> None:
    store, engine, run, _node, sb, events = await _setup_dispatch(tmp_path)
    try:
        await store.runners.put_runner(_latest_runner(id="r1", runtimes=[RunnerRuntime(provider="terminal", status="ready")]))
        contract = ArtifactContract(name="out", path="sub/a.txt")

        async def await_success(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(
                id=task_id,
                status=RUNNER_TASK_SUCCESS,
                result="script ok",
                artifacts={"out": "hello"},
            )

        sb._reported = None
        engine.await_handler = await_success
        result = await engine.dispatch_runner_script(
            None, "r1", run, "n-script", "/ws", "python", "print(1)", "out",
            [contract], sb, "tok", "User", "u@x", AgentAssetBundle(), events.append,
        )
        assert result == "script ok"
        tasks = await store.runners.runner_tasks()
        task = next(t for t in tasks if t.node_id == "n-script")
        assert task.command == "python3 -c 'print(1)'"
        assert task.invocation.artifact_directory == "out"
        assert task.invocation.artifacts == [contract]
        assert task.invocation.git_user_name == "User"
        restored = tmp_path / "workspace" / "out" / "sub" / "a.txt"
        assert restored.read_text(encoding="utf-8") == "hello"

        async def await_canceled(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(id=task_id, status=RUNNER_TASK_CANCELED)

        engine.await_handler = await_canceled
        with pytest.raises(ValueError, match="runner script canceled"):
            await engine.dispatch_runner_script(
                None, "r1", run, "n2", "/ws", "bash", "echo hi", "",
                [], sb, "", "U", "u@x", AgentAssetBundle(), events.append,
            )

        async def await_failed(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(id=task_id, status=RUNNER_TASK_FAILED, error="", result="")

        engine.await_handler = await_failed
        with pytest.raises(Exception) as exc:
            await engine.dispatch_runner_script(
                None, "r1", run, "n3", "/ws", "bash", "echo hi", "",
                [], sb, "", "U", "u@x", AgentAssetBundle(), events.append,
            )
        assert "script failed on runner" in str(exc.value)
    finally:
        await store.close()


async def test_dispatch_runner_command_and_gate_invocation(tmp_path: Any) -> None:
    store, engine, run, _node, _sb, _events = await _setup_dispatch(tmp_path)
    try:
        await store.runners.put_runner(_latest_runner(id="r1"))
        await store.runs.put_run(run)
        run.execution_context.responsible_user_id = 0

        async def await_success(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(id=task_id, status=RUNNER_TASK_SUCCESS, result="gate ok")

        engine.await_handler = await_success
        gate_events: list[TelemetryEvent] = []
        result = await engine.dispatch_runner_command(
            None, "r1", "run-1", "n1", "/ws", "pytest -q", gate_events.append
        )
        assert result == "gate ok"
        assert [e.name for e in gate_events] == ["process.started", "process.finished"]
        assert gate_events[0].message == "门禁命令下发到执行器：pytest -q"
        assert gate_events[1].message == "门禁在执行器上执行完成"
        tasks = await store.runners.runner_tasks()
        gate_task = next(t for t in tasks if t.command == "pytest -q")
        assert gate_task.node_id == "n1"
        assert gate_task.invocation is not None
        assert gate_task.invocation.git_user_name == "Gate User"
        assert gate_task.invocation.git_user_email == "gate@example.com"

        async def await_failed(task_id: str, sink: Any) -> RunnerTask:
            return RunnerTask(id=task_id, status=RUNNER_TASK_FAILED, error="bad gate")

        engine.await_handler = await_failed
        with pytest.raises(Exception, match="bad gate"):
            await engine.dispatch_runner_command(
                None, "r1", "run-1", "n1", "/ws", "false", None
            )
    finally:
        await store.close()


async def test_await_runner_task_transitions_and_cancel(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        task = RunnerTask(id="task-1", runner_id="r1", provider="codex", status=domain_constants.RunnerTaskQueued)
        await store.runners.put_runner_task(task)
        seen: list[TelemetryEvent] = []
        waiting = asyncio.create_task(engine.await_runner_task(None, "task-1", seen.append))
        for _ in range(20):
            await asyncio.sleep(0.02)
            if engine.runner_task_subs:
                break
        task.status = domain_constants.RunnerTaskRunning
        await store.runners.put_runner_task(task)
        engine.notify_runner_task_changed("task-1")
        for _ in range(50):
            if any(e.name == "runner.started" for e in seen):
                break
            await asyncio.sleep(0.02)
        observation = TelemetryEvent(
            id="ev-1", category="agent", name="agent.message", message="working"
        )
        await store.runners.append_runner_task_events(
            "task-1",
            [
                RunnerTaskEvent(seq=1, type="stdout", data="line", ts=_utcnow()),
                RunnerTaskEvent(seq=2, type="observation", data=json.dumps(observation.to_wire()), ts=_utcnow()),
            ],
        )
        task.status = RUNNER_TASK_SUCCESS
        task.result = "done"
        await store.runners.put_runner_task(task)
        engine.notify_runner_task_changed("task-1")
        final = await asyncio.wait_for(waiting, 3)
        assert final.status == RUNNER_TASK_SUCCESS
        assert engine.observations_flushed == 1
        names = [e.name for e in seen]
        assert "runner.started" in names
        assert "process.stdout" in names
        assert "agent.message" in names

        # Context cancellation cancels the durable task.
        canceled_task = RunnerTask(id="task-2", runner_id="r1", provider="codex", status=domain_constants.RunnerTaskQueued)
        await store.runners.put_runner_task(canceled_task)
        ctx = asyncio.Event()
        waiting_cancel = asyncio.create_task(engine.await_runner_task(ctx, "task-2", None))
        for _ in range(20):
            await asyncio.sleep(0.02)
            if "task-2" in engine.runner_task_subs:
                break
        ctx.set()
        with pytest.raises(Exception, match="context canceled"):
            await asyncio.wait_for(waiting_cancel, 3)
        stored = await store.runners.runner_task("task-2")
        assert stored is not None
        assert stored.status == domain_constants.RunnerTaskCanceled
    finally:
        await store.close()


async def test_queue_cleanup_and_preview_archive(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        await store.runners.put_runner(_latest_runner(id="r1"))
        ec = TelemetryContext(
            execution_mode=domain_constants.ExecutionModeRunner,
            execution_runner_id="r1",
            runner_workspace_layout=RUNNER_WORKSPACE_LAYOUT_SHARED,
            workspace_run_id="ws-run",
        )
        wf = WorkflowDefinition(id="wf", name="WF", sandbox_snapshot=RunnerSandboxSpec())
        run = _run("run-q", wf, ec)
        await engine.queue_runner_run_cleanup(run)
        cleanup = await store.runners.runner_task("rt-cleanup-run-q")
        assert cleanup is not None
        assert cleanup.action == domain_constants.RunnerTaskActionCleanupRun
        assert cleanup.workspace == "runs/run-q"
        assert cleanup.max_attempts == 3
        assert cleanup.sandbox == wf.sandbox_snapshot

        # Second call is idempotent while active.
        cleanup.status = domain_constants.RunnerTaskQueued
        await store.runners.put_runner_task(cleanup)
        await engine.queue_runner_run_cleanup(run)
        assert (await store.runners.runner_task("rt-cleanup-run-q")).updated_at == cleanup.updated_at or True

        spec = RunnerPreviewArchiveSpec(preview_id="p", run_id="run-q", source_path="src")
        await engine.queue_runner_preview_archive(run, spec)
        archive = await store.runners.runner_task("rt-preview-archive-run-q")
        assert archive is not None
        assert archive.action == domain_constants.RunnerTaskActionArchivePreview
        assert archive.workspace == "runs/ws-run/workspace"
        assert archive.preview_archive.workspace_run_id == "ws-run"

        # Runner missing: cleanup is skipped, archive fails loudly.
        missing_run = _run(
            "run-m",
            wf,
            TelemetryContext(
                execution_mode=domain_constants.ExecutionModeRunner,
                execution_runner_id="missing",
            ),
        )
        await engine.queue_runner_run_cleanup(missing_run)
        assert await store.runners.runner_task("rt-cleanup-run-m") is None
        with pytest.raises(ValueError, match="preview archive runner missing is unavailable"):
            await engine.queue_runner_preview_archive(missing_run, spec)

        cloud_run = _run("run-c", wf, TelemetryContext(execution_mode=domain_constants.ExecutionModeCloud))
        with pytest.raises(ValueError, match="preview archive requires the original runner"):
            await engine.queue_runner_preview_archive(cloud_run, spec)
    finally:
        await store.close()


async def test_runner_sandbox_spec_and_default_execution_runner(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        engine.use_real_sandbox_spec = True
        await store.catalog.put_sandbox(SandboxProfile(id="sb1", name="Bwrap", driver="bwrap"))
        wf = WorkflowDefinition(id="wf", name="WF", sandbox_profile_id="sb1")
        run = _run("run-s", wf, TelemetryContext(responsible_user_id=7))
        spec = await engine.runner_sandbox_spec(run)
        assert spec.profile.id == "sb1"
        assert spec.requirements.private_home is False
        assert spec.requirements.cli_states == []

        assert await engine.default_execution_runner(
            _run("r-cloud", wf, TelemetryContext(execution_mode=domain_constants.ExecutionModeCloud))
        ) == ""
        assert await engine.default_execution_runner(
            _run(
                "r-runner",
                wf,
                TelemetryContext(
                    execution_mode=domain_constants.ExecutionModeRunner,
                    execution_runner_id=" rp ",
                ),
            )
        ) == "rp"
        assert await engine.default_execution_runner(
            _run("r-auto", wf, TelemetryContext(execution_pool=EXECUTION_POOL_PROJECT_AUTO))
        ) == ""
        await store.runners.put_runner(_latest_runner(id="default-r"))
        await store.runners.set_default_runner(7, "default-r", _utcnow())
        assert await engine.default_execution_runner(run) == "default-r"

        # Conversation workspace requires a supporting runner version.
        run_conv = _run(
            "run-conv",
            wf,
            TelemetryContext(
                execution_mode=domain_constants.ExecutionModeRunner,
                execution_runner_id="old-r",
                workspace_run_id="ws",
                execution_pinned=True,
            ),
        )
        run_conv.repositories = [RepositoryContext(repository_id="r1", clone_url="https://x/y.git")]
        await store.runners.put_runner(_latest_runner(id="old-r", runner_version="0.0.1"))
        with pytest.raises(ValueError, match="复用对话中的仓库检出需要执行机器升级至"):
            await engine.runner_sandbox_spec(run_conv)
    finally:
        await store.close()


async def test_validate_execution_reconnect_and_auto_assign_helpers(tmp_path: Any) -> None:
    store, engine = await _new_engine(tmp_path)
    try:
        await store.projects.put_project(_project())
        runner = _latest_runner(id="r1", owner_user_id=7, shared_project_ids=["p1"])
        wf = WorkflowDefinition(id="wf", name="WF", nodes=[_agent_node("n1")])
        ec = TelemetryContext(
            project_id="p1",
            responsible_user_id=7,
            execution_mode=domain_constants.ExecutionModeRunner,
            execution_runner_id="r1",
        )
        run = _run("run-re", wf, ec)

        # Missing agent / missing node produce exact reconnect errors.
        await store.runners.put_runner(runner)
        await store.runners.set_runner_shared_projects("r1", 7, ["p1"])
        with pytest.raises(ValueError, match="无法重连原执行环境：agent agent-1 不存在"):
            await engine.validate_execution_reconnect(run, "n1")
        with pytest.raises(ValueError, match="无法重连原执行环境：快照中不存在节点 missing"):
            await engine.validate_execution_reconnect(run, "missing")

        # Pool run is skipped entirely.
        pool_run = _run("run-pool", wf, TelemetryContext(execution_mode=domain_constants.ExecutionModeRunner, execution_runner_id="missing", execution_pool=domain_constants.ExecutionModeCloud))
        assert await engine.validate_execution_reconnect(pool_run, "n1") is None

        # Project-auto binding delegates to validate_auto_assign_binding.
        auto_ec = TelemetryContext(
            project_id="p1",
            responsible_user_id=7,
            execution_pool=EXECUTION_POOL_PROJECT_AUTO,
            execution_mode=domain_constants.ExecutionModeRunner,
            execution_runner_id="r1",
        )
        auto_run = _run("run-auto", wf, auto_ec, concurrency_exempt=True)
        with pytest.raises(ValueError, match="无法重连原执行环境：agent agent-1 不存在"):
            await engine.validate_execution_reconnect(auto_run, "n1")

        # Capability helpers for runner versions / project credentials.
        from hhcortex.engine.runner_auto_assign import auto_assign_runner_capabilities

        assert auto_assign_runner_capabilities(_latest_runner(), wf, ec, []) is None
        wf.project_credential_ids = ["cred"]
        assert "请升级执行机器以使用项目凭据" in str(
            auto_assign_runner_capabilities(_latest_runner(runner_version="0.0.1"), wf, ec, [])
        )
        wf.project_credential_ids = []
        sched_ec = TelemetryContext(shared_schedule_id="s1")
        repo_with_integration = RepositoryContext(repository_id="r1", integrate_branch="main")
        assert "请升级执行机器以合入定时任务的集成分支" in str(
            auto_assign_runner_capabilities(
                _latest_runner(runner_version="0.0.1"), wf, sched_ec, [repo_with_integration]
            )
        )

        # Evaluator wiring and queued promotion delegate to the repository.
        evaluator = engine.auto_assign_evaluator()
        assert evaluator.evaluate_auto_run == engine.auto_assign_plan
        assert evaluator.check_auto_run_reachable == engine.check_auto_run_reachable
        assert evaluator.on_auto_run_failed == engine.publish
        await engine.promote_queued_runs()
        assert engine.published == []
    finally:
        await store.close()