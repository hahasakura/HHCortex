"""Core engine tests."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from hhcortex import repo as repo_mod
from hhcortex.domain.models import (
    AgentDefinition,
    ArtifactContract,
    NodeRun,
    RepositoryContext,
    Run,
    TelemetryContext,
    TelemetryEvent,
    TokenUsage,
    WorkflowCondition,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from hhcortex.engine import (
    ERR_EXECUTION_DISABLED,
    Engine,
    ExecutionDisabledError,
    New,
    create_engine,
    new,
    new_engine,
    prompt_repository_line,
    upstream_node_outputs,
)
from hhcortex.engine.engine import _package_modules
from hhcortex.engine.execution_scope import (
    EXECUTION_SCOPE_REPOSITORIES,
    EXECUTION_SCOPE_RUN,
    execution_target_sink,
    execution_targets,
    normalize_execution_scope,
    shell_single_quote,
)
from hhcortex.engine.lifecycle import (
    continuing_interrupted_attempt,
    orphan_settle_status,
    reset_in_flight_nodes_for_resume,
    reset_node_for_resume,
    settle_status_for_completed_graph,
)
from hhcortex.engine.node_outcome import should_commit_node_outcome
from hhcortex.engine.observability import (
    apply_message_usage,
    apply_usage,
    billed_tokens,
    clamp_non_neg,
    clarify_process_log,
    message_usage_key,
    should_self_correct,
    sub_usage,
)
from hhcortex.engine.workflow_graph import ready_nodes, validate
from hhcortex.engine.workflow_routing import (
    normalize_workflow_routing_edge_ids,
    validate_join_rule,
    validate_workflow_routing_with_store,
)

# --- Engine facade, composition and lifecycle wiring ---


def test_engine_composes_every_sibling_mixin() -> None:
    import importlib

    mixin_names: list[str] = []
    for mod_name in _package_modules():
        module = importlib.import_module(f"hhcortex.engine.{mod_name}")
        for attr_name, value in vars(module).items():
            if (
                attr_name.endswith("Mixin")
                and isinstance(value, type)
                and value is not object
                and value.__name__ not in mixin_names
            ):
                mixin_names.append(value.__name__)
    assert len(mixin_names) >= 40
    engine_mro = set(Engine.__mro__)
    # Every mixin class found on sibling modules must be a base of Engine.
    for mod_name in _package_modules():
        module = importlib.import_module(f"hhcortex.engine.{mod_name}")
        for attr_name, value in vars(module).items():
            if attr_name.endswith("Mixin") and isinstance(value, type) and value is not object:
                assert value in engine_mro, f"{mod_name}.{attr_name} is not composed into Engine"


def test_engine_defaults_and_attribute_aliases(tmp_path: object) -> None:
    store = object()
    _ = store  # store is only compared by identity
    engine = Engine(store, "sandboxes-obj")
    try:
        assert engine.repo is store
        assert engine.store is store
        assert engine.sandboxes == "sandboxes-obj"
        assert isinstance(engine.mu, type(engine.run_env_mu))
        assert isinstance(engine.state_mu, asyncio.Lock)
        assert engine.running == {}
        assert engine.run_envs == {}
        assert engine.workspace_facts == {}
        assert engine.subs == {}
        assert engine.runner_task_subs == {}
        assert engine.node_execs == {}
        assert engine.obs_pending == []
        assert engine.execute_runs is True
        assert engine.draining is False
        assert engine.lease_ttl == dt.timedelta(seconds=30)
        assert engine.instance_id.startswith(engine.workspace_host + "-")
        assert engine.platform_mcp_base == ""
        assert engine.platform_mcp_token == ""
        assert engine.preview is None
        assert engine.control_role == ""
        assert engine.control_url == ""
        assert engine.workspace_control_base == ""
        assert engine.fallback_worker_url == ""
        engine.repo = "changed"
        assert engine.store == "changed"
        engine.store = store
        assert engine.repo is store
    finally:
        pass


def test_engine_factories_construct_engine() -> None:
    for factory in (new, new_engine, New, create_engine):
        engine = factory(None, None)
        assert isinstance(engine, Engine)
        assert engine.repo is None
        assert engine.sandboxes is None


def test_execution_disabled_error_message() -> None:
    err = ExecutionDisabledError()
    assert isinstance(err, Exception)
    assert str(err) == ERR_EXECUTION_DISABLED == "run execution is disabled on this instance"
    assert str(ExecutionDisabledError("custom")) == "custom"


def test_configure_knowledge_and_executor_cache() -> None:
    engine = Engine(None, None)
    marker = object()
    engine.configure_knowledge(marker)
    assert engine.knowledge is marker
    assert engine.knowledge_executor() is marker
    # no store and no executor -> None
    empty = Engine(None, None)
    assert empty.knowledge_executor() is None


def test_configure_execution_trims_and_normalizes_ttl() -> None:
    engine = Engine(None, None)
    engine.configure_execution("  inst-1  ", "  host-a ", 12.5, False)
    assert engine.instance_id == "inst-1"
    assert engine.workspace_host == "host-a"
    assert engine.lease_ttl == dt.timedelta(seconds=12.5)
    assert engine.execute_runs is False
    engine.configure_execution("", "", dt.timedelta(seconds=45), True)
    assert engine.instance_id == "inst-1"
    assert engine.workspace_host == "host-a"
    assert engine.lease_ttl == dt.timedelta(seconds=45)
    assert engine.execute_runs is True
    engine.configure_execution("", "", 0, True)
    assert engine.lease_ttl == dt.timedelta(seconds=45)


def test_configure_platform_mcp_strips_values() -> None:
    engine = Engine(None, None)
    engine.configure_platform_mcp("  https://platform.example/mcp///  ", "  tok  ")
    assert engine.platform_mcp_base == "https://platform.example/mcp"
    assert engine.platform_mcp_token == "tok"


async def test_set_preview_and_runner_task_completed() -> None:
    class FakePreview:
        def __init__(self) -> None:
            self.host: object = None
            self.tasks: list[object] = []

        def set_host(self, host: object) -> None:
            self.host = host

        async def on_archive_task_completed(self, task: object) -> None:
            self.tasks.append(task)

    engine = Engine()
    svc = FakePreview()
    engine.set_preview(svc)
    assert engine.Preview() is svc
    assert svc.host is engine
    await engine.on_runner_task_completed("task-1")
    assert svc.tasks == ["task-1"]


def test_go_style_callback_aliases_roundtrip() -> None:
    engine = Engine()
    pairs = [
        ("merge_into_branch", "MergeIntoBranch"),
        ("find_branch_mr", "FindBranchMR"),
        ("find_branch_mrs_into", "FindBranchMRsInto"),
        ("workspace_active", "WorkspaceActive"),
        ("workspace_checkpoint_transport", "WorkspaceCheckpointTransport"),
        ("select_sop_sandbox", "SelectSOPSandbox"),
        ("generate_sop_work_branch", "GenerateSOPWorkBranch"),
        ("resolve_git_commit_identity", "ResolveGitCommitIdentity"),
    ]
    for index, (snake, camel) in enumerate(pairs):
        fn_a = lambda value=index: value
        fn_b = lambda value=index + 100: value
        setattr(engine, snake, fn_a)
        assert getattr(engine, camel) is fn_a
        setattr(engine, camel, fn_b)
        assert getattr(engine, snake) is fn_b


async def test_start_maintenance_runs_once_and_tolerates_missing_methods() -> None:
    engine = Engine()
    calls = {"reclaim": 0, "sweep": 0, "obs": 0}

    async def reclaim(_ctx: object = None) -> None:
        calls["reclaim"] += 1

    async def sweep(_ctx: object = None) -> None:
        calls["sweep"] += 1

    async def obs(_ctx: object = None) -> None:
        calls["obs"] += 1

    engine.reclaim_sandboxes = reclaim  # type: ignore[attr-defined]
    engine.sandbox_sweep = sweep  # type: ignore[attr-defined]
    engine.observation_flush_loop = obs  # type: ignore[attr-defined]
    await engine.start_maintenance()
    await engine.start_maintenance()
    await asyncio.sleep(0)
    assert calls == {"reclaim": 1, "sweep": 1, "obs": 1}

    empty = Engine()
    empty.reclaim_sandboxes = None  # type: ignore[attr-defined]
    empty.sandbox_sweep = None  # type: ignore[attr-defined]
    empty.observation_flush_loop = None  # type: ignore[attr-defined]
    await empty.start_maintenance()


# --- Lifecycle helpers ---


def test_continuing_interrupted_attempt() -> None:
    assert continuing_interrupted_attempt(None) is False
    assert continuing_interrupted_attempt(NodeRun(status="pending")) is False
    retry = NodeRun(status="running", attempt=2, error="exit status 1")
    assert continuing_interrupted_attempt(retry) is False
    parked = NodeRun(status="running", attempt=4, activity="execution exited, \u7b49\u5f85\u6062\u590d")
    assert continuing_interrupted_attempt(parked)
    rework = NodeRun(status="pending", attempt=1, feedback="needs changes")
    assert continuing_interrupted_attempt(rework) is False


def test_reset_in_flight_nodes_for_resume() -> None:
    wf = WorkflowDefinition(
        id="wf",
        sandbox_profile_id="test-native",
        nodes=[
            WorkflowNode(id="script", type="script"),
            WorkflowNode(id="agent", type="agent"),
        ],
    )
    run = Run(
        id="life",
        status="running",
        workflow_snapshot=wf,
        nodes={
            "script": NodeRun(node_id="script", status="running", attempt=2, session_id="script-session"),
            "agent": NodeRun(node_id="agent", status="pending_input", attempt=1, session_id="agent-session"),
            "done": NodeRun(node_id="done", status="succeeded"),
        },
    )
    reset_in_flight_nodes_for_resume(run, "\u7b49\u5f85\u6062\u590d")
    assert run.nodes["script"].status == "pending"
    assert run.nodes["script"].resume_session_id == ""
    assert run.nodes["agent"].status == "pending"
    assert run.nodes["agent"].resume_session_id == "agent-session"
    assert run.nodes["done"].status == "succeeded"
    reset_node_for_resume(run, None, "x")
    reset_node_for_resume(run, run.nodes["done"], "x")
    assert run.nodes["done"].status == "succeeded"


def test_settle_status_for_completed_graph() -> None:
    wf = WorkflowDefinition(
        id="wf",
        sandbox_profile_id="test-native",
        nodes=[
            WorkflowNode(id="script", type="script"),
            WorkflowNode(id="agent", type="agent"),
        ],
    )
    run = Run(
        id="r",
        status="running",
        workflow_snapshot=wf,
        nodes={
            "script": NodeRun(node_id="script", status="succeeded"),
            "agent": NodeRun(node_id="agent", status="succeeded"),
        },
    )
    status, msg, reason, ok = settle_status_for_completed_graph(wf, run)
    assert ok and status == "succeeded" and msg != ""
    run.nodes["agent"].status = "waiting_approval"
    assert settle_status_for_completed_graph(wf, run)[3] is False
    run.nodes["agent"].status = "failed"
    status, _msg, reason, ok = settle_status_for_completed_graph(wf, run)
    assert ok and status == "failed" and reason != 0
    group_wf = WorkflowDefinition(
        id="wf",
        collaboration_mode="group",
        sandbox_profile_id="test-native",
        nodes=wf.nodes,
    )
    assert settle_status_for_completed_graph(group_wf, run)[3] is False


def test_orphan_settle_status_maps_cancel_reasons() -> None:
    assert orphan_settle_status("\u624b\u52a8\u7ec8\u6b62") == "cancelled"
    assert orphan_settle_status("\u5df2\u53d6\u6d88") == "cancelled"
    assert orphan_settle_status("instance lost") == "failed"


# --- Prompt helpers ---


def test_prompt_repository_line() -> None:
    unbound = Run(execution_context=TelemetryContext(language="en"))
    assert prompt_repository_line(unbound) == "No repository is bound"
    gongfeng = Run(
        execution_context=TelemetryContext(language="en"),
        repository=RepositoryContext(
            repository_id="r1",
            name="demo",
            gongfeng_project_id="123",
            base_branch="main",
            work_branch="feat/x",
        ),
    )
    assert prompt_repository_line(gongfeng) == "demo (123), current remote base main, work branch feat/x"
    ssh = Run(
        execution_context=TelemetryContext(language="en"),
        repository=RepositoryContext(
            repository_id="r2",
            name="infra",
            provider="ssh",
            gongfeng_project_id="ignored",
            base_branch="dev",
            work_branch="w",
        ),
    )
    assert prompt_repository_line(ssh) == "infra (Git SSH), current remote base dev, work branch w"


def test_upstream_node_outputs() -> None:
    node = WorkflowNode(id="target")
    wf = WorkflowDefinition(
        edges=[
            WorkflowEdge(source="b", target="target"),
            WorkflowEdge(source="empty", target="target"),
            WorkflowEdge(source="missing", target="target"),
            WorkflowEdge(source="a", target="other"),
            WorkflowEdge(source="a", target="target"),
        ]
    )
    run = Run(
        nodes={
            "a": NodeRun(node_id="a", output="out-a"),
            "b": NodeRun(node_id="b", output="out-b"),
            "empty": NodeRun(node_id="empty"),
        }
    )
    assert upstream_node_outputs(wf, node, run) == ["[b]\nout-b", "[a]\nout-a"]
    empty = upstream_node_outputs(WorkflowDefinition(), node, run)
    assert empty is not None and len(empty) == 0


# --- Execution scope ---


def test_normalize_execution_scope_and_targets() -> None:
    assert normalize_execution_scope("") == EXECUTION_SCOPE_RUN
    assert normalize_execution_scope("bogus") == EXECUTION_SCOPE_RUN
    assert normalize_execution_scope(" REPOSITORIES ") == EXECUTION_SCOPE_REPOSITORIES
    run = Run(
        id="r1",
        repositories=[
            RepositoryContext(repository_id="frontend", name="frontend", workspace_dir="/w/frontend"),
            RepositoryContext(repository_id="backend", name="backend", workspace_dir="/w/backend"),
        ],
    )
    targets = execution_targets(run, EXECUTION_SCOPE_REPOSITORIES)
    assert [t.label() for t in targets] == ["frontend", "backend"]
    assert all(t.scope == EXECUTION_SCOPE_REPOSITORIES for t in targets)
    assert all(t.repository is not None for t in targets)
    run_targets = execution_targets(run, EXECUTION_SCOPE_RUN)
    assert len(run_targets) == 1
    assert run_targets[0].scope == EXECUTION_SCOPE_RUN
    assert len(run_targets[0].repositories) == 2


def test_repository_execution_scope_requires_repository() -> None:
    with pytest.raises(ValueError):
        execution_targets(Run(), EXECUTION_SCOPE_REPOSITORIES)


def test_shell_single_quote() -> None:
    assert shell_single_quote("plain") == "'plain'"
    assert shell_single_quote("it's") == "'it'\"'\"'s'"


def test_execution_target_sink_injects_repository_attributes() -> None:
    seen: list[dict[str, object]] = []

    def sink(event: object) -> object:
        seen.append(dict(getattr(event, "attributes", {})))
        return "ok"

    target = execution_targets(
        Run(repositories=[RepositoryContext(repository_id="r1", name="Repo", workspace_dir="/w/repo")]),
        EXECUTION_SCOPE_REPOSITORIES,
    )[0]
    wrapped = execution_target_sink(sink, target)
    assert wrapped is not None
    event = TelemetryEvent(attributes={"existing": "1"})
    assert wrapped(event) == "ok"
    assert seen[0]["existing"] == "1"
    assert seen[0]["repositoryId"] == "r1"
    assert seen[0]["repositoryName"] == "Repo"
    assert seen[0]["repositoryDir"] == "/w/repo"
    assert execution_target_sink(sink, execution_targets(Run(), EXECUTION_SCOPE_RUN)[0]) is sink


# --- Observability usage accounting ---


def test_usage_key_and_arithmetic_helpers() -> None:
    assert message_usage_key("s1", "p1") == "s1\x00p1"
    assert billed_tokens(TokenUsage(input_tokens=10, output_tokens=5)) == 15
    assert clamp_non_neg(-3) == 0
    assert clamp_non_neg(4) == 4
    delta = sub_usage(TokenUsage(input_tokens=10, output_tokens=8), TokenUsage(input_tokens=3, output_tokens=9))
    assert delta.input_tokens == 7
    assert delta.output_tokens == 0
    assert should_self_correct("loop") is True
    assert should_self_correct("fail") is False


def test_apply_usage_deduplicates_repeated_snapshots() -> None:
    run = Run(id="r", usage=TokenUsage())
    nr = NodeRun(node_id="n", usage=TokenUsage())
    snap = TokenUsage(input_tokens=10, output_tokens=5)
    apply_usage(run, nr, "s1", snap)
    apply_usage(run, nr, "s1", snap)
    assert run.usage.input_tokens == 10
    assert run.usage.output_tokens == 5
    assert nr.usage.input_tokens == 10
    assert nr.usage.output_tokens == 5
    bigger = TokenUsage(input_tokens=20, output_tokens=7)
    apply_usage(run, nr, "s1", bigger)
    assert run.usage.input_tokens == 20
    assert run.usage.output_tokens == 7
    assert nr.usage.input_tokens == 20
    assert nr.usage.output_tokens == 7


def test_apply_message_usage_tracks_cumulative_stream_cursor() -> None:
    run = Run(id="r", usage=TokenUsage())
    nr = NodeRun(node_id="n", usage=TokenUsage(), session_id="s1")
    apply_message_usage(run, nr, "s1", "", TokenUsage(input_tokens=120, output_tokens=0))
    apply_message_usage(run, nr, "s1", "", TokenUsage(input_tokens=120, output_tokens=13))
    assert run.usage.input_tokens == 120
    assert run.usage.output_tokens == 13
    assert run.usage.total_tokens == 133
    assert nr.usage.input_tokens == 120
    assert nr.usage.output_tokens == 13
    assert nr.usage.total_tokens == 133
    # Duplicate snapshot does not bill twice.
    apply_message_usage(run, nr, "s1", "", TokenUsage(input_tokens=120, output_tokens=13))
    assert run.usage.input_tokens == 120
    assert run.usage.output_tokens == 13


def test_clarify_process_log_translates_success_and_failure() -> None:
    success = TelemetryEvent(category="process", name="process.finished", message="process exited successfully")
    clarify_process_log(success)
    assert success.message == "\u6267\u884c\u5668\u9000\u51fa 0"
    failed = TelemetryEvent(category="process", name="process.finished", level="error", message="boom")
    clarify_process_log(failed)
    assert failed.message == "\u6267\u884c\u5668\u5931\u8d25\uff1aboom"
    ignored = TelemetryEvent(category="verification", name="process.finished", message="x")
    clarify_process_log(ignored)
    assert ignored.message == "x"


# --- Workflow graph and routing ---


def test_normalize_workflow_routing_edge_ids() -> None:
    wf = WorkflowDefinition(
        edges=[
            WorkflowEdge(source="a", target="b"),
            WorkflowEdge(source="a", target="c"),
            WorkflowEdge(source="a", target="d", id="keep"),
            WorkflowEdge(source="a", target="e", id="keep"),
        ]
    )
    normalize_workflow_routing_edge_ids(wf)
    assert wf.edges[2].id == "keep"
    assert wf.edges[0].id != ""
    assert wf.edges[1].id != ""
    assert wf.edges[0].id != wf.edges[1].id
    assert wf.edges[2].id != wf.edges[3].id
    normalize_workflow_routing_edge_ids(None)


def test_validate_join_rule() -> None:
    validate_join_rule(WorkflowNode(id="n1", join_rule=""))
    validate_join_rule(WorkflowNode(id="n1", join_rule="all_success"))
    validate_join_rule(WorkflowNode(id="n1", join_rule="none_failed_min_one_success"))
    with pytest.raises(ValueError):
        validate_join_rule(WorkflowNode(id="n1", join_rule="bogus"))


def test_workflow_graph_validate_and_ready_nodes() -> None:
    wf = WorkflowDefinition(
        id="wf",
        sandbox_profile_id="test-native",
        nodes=[
            WorkflowNode(id="n1", type="script", script="echo 1"),
            WorkflowNode(id="n2", type="script", script="echo 2"),
        ],
        edges=[WorkflowEdge(id="e1", source="n1", target="n2")],
    )
    validate(wf)
    run = Run(
        id="r",
        workflow_snapshot=wf,
        nodes={
            "n1": NodeRun(node_id="n1", status="pending"),
            "n2": NodeRun(node_id="n2", status="pending"),
        },
    )
    assert [n.id for n in ready_nodes(wf, run)] == ["n1"]
    run.nodes["n1"].status = "succeeded"
    assert [n.id for n in ready_nodes(wf, run)] == ["n2"]


async def test_validate_workflow_routing_with_store() -> None:
    store = await repo_mod.open_test()
    try:
        role = AgentDefinition(
            id="classifier-role",
            name="classifier",
            artifact_outputs=[ArtifactContract(name="classification", path="classification.json")],
        )
        await store.catalog.put_agent(role)
        wf = WorkflowDefinition(
            id="role-routing",
            nodes=[
                WorkflowNode(id="classify", type="agent", agent_id=role.id),
                WorkflowNode(id="small", type="script", script="echo small"),
            ],
            edges=[
                WorkflowEdge(
                    id="route-small",
                    source="classify",
                    target="small",
                    condition=WorkflowCondition(
                        type="artifact", artifact="classification", pointer="/size", equals="small"
                    ),
                )
            ],
        )
        await validate_workflow_routing_with_store(store, wf)
        wf.edges[0].condition.artifact = "missing"
        with pytest.raises(ValueError):
            await validate_workflow_routing_with_store(store, wf)
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# run state / lease helpers with SQLite store
# ---------------------------------------------------------------------------


async def test_update_run_helpers_report_stored_writes() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        engine.configure_execution("self", "self-host", 60, True)
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-ok",
            status="waiting",
            generation=1,
            nodes={"node": NodeRun(node_id="node", status="pending")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)
        err = await engine.update_run_err("run-ok", lambda r: setattr(r.nodes["node"], "activity", "a"))
        assert err is None
        updated = await engine.update_run_at(
            "run-ok", False, lambda r: setattr(r.nodes["node"], "activity", r.nodes["node"].activity + "b")
        )
        assert updated is True
        assert await engine.update_run("run-ok", lambda r: setattr(r.nodes["node"], "activity", r.nodes["node"].activity + "c"))
        stored = await store.runs.run_state("run-ok")
        assert stored is not None
        assert stored.nodes["node"].activity == "abc"

        ran = {"missing": False}

        def fail_missing(_r: Run) -> None:
            ran["missing"] = True

        assert await engine.update_run_at("missing", False, fail_missing) is False
        assert await engine.update_run_err("missing", fail_missing) is None
        assert ran["missing"] is False
    finally:
        await store.close()


async def test_update_run_respects_foreign_lease() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        engine.configure_execution("self", "self-host", 60, True)
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-foreign",
            status="running",
            generation=1,
            nodes={"node": NodeRun(node_id="node", status="running")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)
        await store.runs.try_acquire_run_lease("run-foreign", "other", 1, dt.timedelta(minutes=1))
        before = await store.runs.run_state("run-foreign")
        assert before is not None and before.owner_instance_id == "other"

        def mutate(r: Run) -> None:
            r.nodes["node"].activity = "self wrote"

        err = await engine.update_run_err("run-foreign", mutate)
        assert err is None
        assert await engine.update_run_at("run-foreign", False, mutate) is False
        after = await store.runs.run_state("run-foreign")
        assert after is not None
        assert after.nodes["node"].activity == ""
    finally:
        await store.close()


async def test_acquire_lease_disabled_and_enabled() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        engine.configure_execution("owner", "owner-host", 60, False)
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-lease",
            status="waiting",
            generation=1,
            nodes={"node": NodeRun(node_id="node", status="pending")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)
        with pytest.raises(ExecutionDisabledError):
            await engine.acquire_lease(run)
        engine.configure_execution("owner", "owner-host", 60, True)
        leased = await engine.acquire_lease(run)
        assert leased.owner_instance_id == "owner"
        assert engine.owns_run(leased) is True
    finally:
        await store.close()


async def test_observe_queues_and_skips_terminal_runs() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-obs",
            status="running",
            generation=1,
            nodes={"node": NodeRun(node_id="node", status="running")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)
        await engine.observe("run-obs", "node", TelemetryEvent(category="tool", name="tool.call", message="hi"))
        assert engine.pending_observation_run_ids() == ["run-obs"]
        taken = engine.take_pending_observations("run-obs")
        assert len(taken) == 1 and taken[0].node_id == "node"
        assert engine.pending_observation_run_ids() == []

        terminal = Run(
            id="run-terminal",
            status="failed",
            nodes={"a": NodeRun(node_id="a", status="failed")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(terminal)
        await engine.observe("run-terminal", "a", TelemetryEvent(category="tool", name="tool.call", message="ghost"))
        assert engine.pending_observation_run_ids() == []
    finally:
        await store.close()


def test_should_commit_node_outcome_guards() -> None:
    run = Run(generation=1)
    running = NodeRun(status="running", attempt=8)
    assert should_commit_node_outcome(run, running, 1, 1, True)
    assert not should_commit_node_outcome(run, running, 2, 1, True)
    assert should_commit_node_outcome(run, running, 1, 8, False)
    assert not should_commit_node_outcome(run, running, 1, 1, False)
    succeeded = NodeRun(status="succeeded", attempt=1)
    assert not should_commit_node_outcome(run, succeeded, 1, 8, False)
    assert not should_commit_node_outcome(run, succeeded, 1, 1, True)