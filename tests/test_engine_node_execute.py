"""Tests for node execution helpers and Engine.executeNode."""

from __future__ import annotations

import asyncio
import datetime as dt
import time

import pytest

from hhcortex import repo as repo_mod
from hhcortex.domain import constants as domain_constants
from hhcortex.domain import models
from hhcortex.engine import Engine
from hhcortex.engine import node_execute as ne
from hhcortex.engine.align import BaselineAlignWorkflowID
from hhcortex.runtime import sandbox_docker


def _wire(*args: object) -> str:
    out = ""
    for art in args or []:
        path = (getattr(art, "path", "") or "").strip()
        if path:
            out += path
    return out


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_script_route_file_is_safe_and_unique() -> None:
    run = models.Run()
    a = ne.script_route_file(run, "..", 1)
    b = ne.script_route_file(run, "../", 1)
    assert a != b
    assert ".." not in a
    assert ".." not in b
    assert a.startswith(".agentflow/routes/")
    assert a.endswith("/attempt-1.json")
    assert ne.ScriptRouteFile is ne.script_route_file


def test_script_route_file_keys_workspace_child_run() -> None:
    child = models.Run(id="child", execution_context=models.TelemetryContext(workspace_run_id="parent"))
    own = models.Run(id="child")
    assert ne.node_control_key(child, "build") == "child--build"
    assert ne.node_control_key(own, "build") == "build"
    assert ne.script_route_file(child, "build", 2) != ne.script_route_file(own, "build", 2)


async def test_wait_group_with_grace_returns_false_when_wedged() -> None:
    async def quick() -> None:
        return None

    done_task = asyncio.create_task(quick())
    await done_task
    assert await ne.wait_group_with_grace([done_task], 0.04) is True

    release = asyncio.Event()

    async def wedged() -> None:
        await release.wait()

    stuck = asyncio.create_task(wedged())
    started = time.monotonic()
    ok = await ne.wait_group_with_grace([stuck], 0.04)
    elapsed = time.monotonic() - started
    assert ok is False
    assert elapsed < 1.0
    release.set()
    await ne.wait_group_with_grace([stuck], 0)


def test_docker_labels_and_elapsed_formatting() -> None:
    assert ne.docker_image_build_label(None) == "沙箱镜像"
    snap = models.RunnerSandboxSpec(dockerfile=models.DockerfileDefinition(id="id", name=" Name "))
    assert ne.docker_image_build_label(snap) == "Name"
    assert ne.dockerfile_id(snap) == "id"
    snap.dockerfile.name = ""
    assert ne.docker_image_build_label(snap) == "id"
    assert ne.dockerfile_id(None) == ""
    assert ne.format_elapsed_cn(-1) == "0 秒"
    assert ne.format_elapsed_cn(5) == "5 秒"
    assert ne.format_elapsed_cn(60) == "1 分钟"
    assert ne.format_elapsed_cn(61) == "1 分 1 秒"
    assert ne.format_elapsed_cn(135) == "2 分 15 秒"
    assert ne.FormatElapsedCN is ne.format_elapsed_cn


def test_script_language_label_and_lost_cli_session() -> None:
    assert ne.script_language_label("python") == "Python"
    assert ne.script_language_label("shell") == "Shell"
    assert ne.lost_cli_session("", None) is False
    assert ne.lost_cli_session("", RuntimeError("Session not found")) is True
    assert ne.lost_cli_session("No conversation found", None) is True
    assert ne.lost_cli_session("conversation does not exist", None) is True
    assert ne.lost_cli_session("no such session", None) is True
    assert ne.LostCLISession is ne.lost_cli_session


def test_clip_human_gate_detail_and_join_gate_commands() -> None:
    clipped = ne.clip_human_gate_detail("x " * 400)
    assert clipped.endswith("…")
    assert len(clipped) <= 303
    assert ne.clip_human_gate_detail(" a \n b ") == "a b"
    assert ne.clip_human_gate_detail("") == ""
    assert ne.join_gate_commands([" ", "echo one"], None) == "echo one"
    joined = ne.join_gate_commands(["echo one", "echo two"], None)
    assert joined == "set -e\necho one\necho two"
    assert ne.join_gate_commands([], None) == ""


def test_agent_loop_messages_describe_executor_failures() -> None:
    skip_failed = ne.agent_loop_skip_message("zh", "")
    assert "策略为 ，" not in skip_failed
    assert "不是门禁未通过" in skip_failed
    assert ne.agent_loop_skip_message("zh", "human") == "门禁失败策略为 human，跳过自修正"
    early_failed = ne.agent_loop_human_message("zh", 1, 3, "")
    assert "耗尽" not in early_failed
    assert "第 1 轮执行失败" in early_failed
    early_gate = ne.agent_loop_human_message("zh", 1, 3, "fail")
    assert "执行失败" not in early_gate
    assert "第 1 轮门禁未通过（失败策略为 fail）" in early_gate
    assert ne.agent_loop_human_message("zh", 3, 3, "loop") == "Agent 自修正次数已耗尽，转人工判断："
    assert "The gate failure policy is human" in ne.agent_loop_skip_message("en", "human")
    assert "The agent reached its self-correction limit" in ne.agent_loop_human_message("en", 2, 2, "")


def test_mark_knowledge_reads_cited_only_matching_attempt_and_sources() -> None:
    reads = [
        models.KnowledgeRead(id="r-out", attempt=2, status="已返回"),
        models.KnowledgeRead(id="r-art", attempt=2, status="已返回"),
        models.KnowledgeRead(id="r-unused", attempt=2, status="已返回"),
        models.KnowledgeRead(id="r-nomatch", attempt=2, status="无匹配"),
        models.KnowledgeRead(id="r-old", attempt=1, status="已返回"),
    ]
    artifacts = [
        models.Artifact(
            name="report.md",
            content="参考 [[knowledge:r-art]] 和 [[knowledge:r-nomatch]] 与 [[knowledge:r-old]]",
        )
    ]
    ne.mark_knowledge_reads_cited(reads, 2, "结论见 [[knowledge:r-out]]", artifacts)
    assert reads[0].cited is True
    assert reads[1].cited is True
    assert reads[2].cited is False
    assert reads[3].cited is False
    assert reads[4].cited is False


def test_mark_knowledge_reads_cited_evidence_granularity() -> None:
    evs = [models.KnowledgeEvidence(id=f"ev_{i + 1}", title="doc") for i in range(10)]
    reads = [
        models.KnowledgeRead(id="kr_hit", attempt=1, status=domain_constants.KnowledgeStatusHit, evidences=evs),
        models.KnowledgeRead(id="kr_partial", attempt=1, status=domain_constants.KnowledgeStatusPartial),
        models.KnowledgeRead(id="kr_unstructured", attempt=1, status=domain_constants.KnowledgeStatusUnstructured),
        models.KnowledgeRead(id="kr_empty", attempt=1, status=domain_constants.KnowledgeStatusEmpty),
        models.KnowledgeRead(id="kr_unavail", attempt=1, status=domain_constants.KnowledgeStatusUnavailable),
    ]
    artifacts = [
        models.Artifact(
            name="notes.md",
            content="补充 [[knowledge:kr_partial]] 与 [[knowledge:kr_empty]] 与 [[knowledge:kr_unavail]]",
        )
    ]
    ne.mark_knowledge_reads_cited(
        reads, 1, "核心结论见 [[knowledge:ev_2]] 和 [[knowledge:kr_unstructured]]", artifacts
    )
    assert reads[0].cited is True
    for index, ev in enumerate(reads[0].evidences):
        assert ev.cited is (index == 1)
    assert reads[1].cited is True
    assert reads[2].cited is True
    assert reads[3].cited is False
    assert reads[4].cited is False


# ---------------------------------------------------------------------------
# Docker helpers
# ---------------------------------------------------------------------------


class _FakeSandboxes:
    def __init__(self, cached: bool = False) -> None:
        self.cached = cached
        self.calls: list[object] = []

    def root(self) -> str:
        return "/tmp/sandboxes"

    async def docker_image_cached(self, ctx: object, dockerfile: object) -> bool:
        self.calls.append(dockerfile)
        return self.cached


async def test_docker_image_needs_build_distinguishes_preloaded_runtime_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-platform:tested")
    sandboxes = _FakeSandboxes(cached=False)
    engine = Engine(None, sandboxes)
    assert await engine.docker_image_needs_build(None, None) is True

    isolated = models.RunnerSandboxSpec(
        dockerfile=models.DockerfileDefinition(id="isolated", content=sandbox_docker.ISOLATED_DOCKERFILE)
    )
    assert await engine.docker_image_needs_build(None, isolated) is False
    assert sandboxes.calls == []

    custom = models.RunnerSandboxSpec(
        dockerfile=models.DockerfileDefinition(id="custom", content="FROM debian:bookworm\n")
    )
    assert await engine.docker_image_needs_build(None, custom) is True
    assert len(sandboxes.calls) == 1

    monkeypatch.setattr(sandboxes, "cached", True)
    assert await engine.docker_image_needs_build(None, custom) is False
    assert ne.DockerfileID is ne.dockerfile_id


class _FakeBindSandbox:
    def __init__(self, active: int = 0, bind_error: Exception | None = None) -> None:
        self.active_executions = active
        self.bind_error = bind_error
        self.binds = 0

    async def bind_workspace(self, ctx: object) -> None:
        self.binds += 1
        if self.bind_error is not None:
            raise self.bind_error


async def test_bind_docker_workspace_builds_and_reports_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    store = await repo_mod.open_test()
    try:
        now = dt.datetime.now(dt.UTC)
        run = models.Run(
            id="run-bind",
            status="running",
            nodes={"review": models.NodeRun(node_id="review", status="pending")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)
        sandboxes = _FakeSandboxes(cached=False)
        sandboxes.cached = False  # type: ignore[assignment]
        engine = Engine(store, sandboxes)

        refreshed: list[object] = []

        async def fake_refresh(ctx: object, sb: object) -> None:
            refreshed.append(sb)

        monkeypatch.setattr(ne, "refresh_workspace_git_tools", fake_refresh)
        snap = models.RunnerSandboxSpec(
            dockerfile=models.DockerfileDefinition(id="custom", content="FROM debian:bookworm\n")
        )
        running = _FakeBindSandbox(active=1)
        err = await engine.bind_docker_workspace(None, "run-bind", "review", snap, running)
        assert err is None
        assert running.binds == 1
        assert refreshed == []

        starting = _FakeBindSandbox(active=0)
        err = await engine.bind_docker_workspace(None, "run-bind", "review", snap, starting)
        assert err is None
        assert starting.binds == 1
        assert refreshed == [starting]

        boom = RuntimeError("boom")
        failing = _FakeBindSandbox(active=1, bind_error=boom)
        err = await engine.bind_docker_workspace(None, "run-bind", "review", snap, failing)
        assert err is boom
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Store-backed helpers
# ---------------------------------------------------------------------------


async def test_resolve_node_executor_prefers_agent_model_and_maps_legacy() -> None:
    store = await repo_mod.open_test()
    try:
        agent = models.AgentDefinition(id="analyst", name="Analyst", executor_id="codebuddy", model="agent-model")
        got = await ne.resolve_node_executor(
            store, models.WorkflowNode(agent_id="analyst", executor_id="mock"), agent
        )
        assert got.id == "codebuddy"
        assert got.model == "agent-model"

        effort_agent = models.AgentDefinition(id="analyst", name="Analyst", executor_id="codex", effort="xhigh")
        with_effort = await ne.resolve_node_executor(
            store, models.WorkflowNode(agent_id="analyst"), effort_agent
        )
        assert with_effort.effort == "xhigh"

        await store.catalog.put_executor(
            models.ExecutorDefinition(
                id="legacy-codex",
                name="Legacy Codex",
                kind="codex",
                binary="custom-codex",
                args=["unsafe"],
                model="legacy-model",
            )
        )
        legacy = await ne.resolve_node_executor(
            store, models.WorkflowNode(executor_id="legacy-codex"), models.AgentDefinition(id="legacy")
        )
        assert legacy.id == "codex"
        assert legacy.binary == "codex"
        assert legacy.model == "legacy-model"

        with pytest.raises(ValueError, match="not found"):
            await ne.resolve_node_executor(
                store, models.WorkflowNode(executor_id="custom"), models.AgentDefinition(id="legacy")
            )
    finally:
        await store.close()


async def test_workflow_sandbox_requirements_resolves_agents_and_skips_scripts() -> None:
    store = await repo_mod.open_test()
    try:
        developer = await store.catalog.agent("developer")
        assert developer is not None
        developer.executor_id = "codex"
        await store.catalog.put_agent(developer)
        wf = models.WorkflowDefinition(
            id="wf-req",
            nodes=[
                models.WorkflowNode(id="script", type="script", script="echo hi"),
                models.WorkflowNode(id="agent", type="agent", agent_id="developer"),
            ],
        )
        reqs = await ne.workflow_sandbox_requirements(store, wf)
        assert reqs is not None
        missing = models.WorkflowDefinition(
            id="wf-missing",
            nodes=[models.WorkflowNode(id="agent", type="agent", agent_id="nobody")],
        )
        with pytest.raises(ValueError, match='agent "nobody" not found'):
            await ne.workflow_sandbox_requirements(store, missing)
    finally:
        await store.close()


async def test_archive_preview_after_build_and_skipped_preview_completion() -> None:
    store = await repo_mod.open_test()
    try:
        now = dt.datetime.now(dt.UTC)

        class FakePreview:
            def __init__(self) -> None:
                self.archived: list[object] = []
                self.skipped: list[tuple[object, str]] = []

            def archive_built_preview(self, run: object) -> None:
                self.archived.append(run)

            def skip(self, run: object, reason: str) -> None:
                self.skipped.append((run, reason))

        engine = Engine(store, None)
        preview = FakePreview()
        engine.set_preview(preview)

        await engine.archive_preview_after_build("missing")
        assert preview.archived == []

        static_wf = models.WorkflowDefinition(
            id="wf-preview",
            preview=models.PreviewContract(enabled=True, kind="static"),
        )
        run = models.Run(
            id="preview-helper",
            workflow_id="wf-preview",
            status="running",
            generation=1,
            workflow_snapshot=static_wf,
            nodes={
                domain_constants.PreviewBuildNodeID: models.NodeRun(
                    node_id=domain_constants.PreviewBuildNodeID, status="running", attempt=1
                ),
            },
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)
        await engine.archive_preview_after_build(run.id)
        assert preview.archived == []

        run.nodes[domain_constants.PreviewBuildNodeID].status = "succeeded"
        await store.runs.put_run(run)
        await engine.archive_preview_after_build(run.id)
        assert len(preview.archived) == 1

        node = models.WorkflowNode(id=domain_constants.PreviewBuildNodeID, name="Preview")
        assert run.nodes[node.id].status == "succeeded"
        run.nodes[node.id].status = "running"
        await store.runs.put_run(run)
        await engine.complete_skipped_preview_build(run.id, node, 1, 1, run, "no package.json")
        got = await store.runs.run_state(run.id)
        assert got is not None
        assert got.nodes[node.id].status == "succeeded"
        assert "no package.json" in got.nodes[node.id].output
        assert preview.skipped and "no package.json" in preview.skipped[-1][1]
    finally:
        await store.close()


async def test_drop_lost_cli_session_clears_ids_only_when_present() -> None:
    store = await repo_mod.open_test()
    try:
        now = dt.datetime.now(dt.UTC)
        run = models.Run(
            id="run-session",
            status="running",
            generation=1,
            nodes={
                "agent": models.NodeRun(
                    node_id="agent",
                    status="running",
                    attempt=1,
                    session_id="sess-1",
                    resume_session_id="resume-1",
                )
            },
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)
        engine = Engine(store, None)
        assert await engine.drop_lost_cli_session("zh", run.id, "agent", "all good", None) is False
        dropped = await engine.drop_lost_cli_session(
            "zh", run.id, "agent", "", RuntimeError("No conversation found")
        )
        assert dropped is True
        got = await store.runs.run_state(run.id)
        assert got is not None
        assert got.nodes["agent"].session_id == ""
        assert got.nodes["agent"].resume_session_id == ""
        assert await engine.drop_lost_cli_session("zh", run.id, "agent", "session not found", None) is False
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Engine.executeNode / execute orchestration
# ---------------------------------------------------------------------------


async def _owned_run(
    store: repo_mod.MysqlStore,
    engine: Engine,
    run_id: str,
    wf: models.WorkflowDefinition,
    node: models.WorkflowNode,
    *,
    align_only: bool = False,
) -> models.Run:
    now = dt.datetime.now(dt.UTC)
    run = models.Run(
        id=run_id,
        workflow_id=wf.id,
        status="running",
        owner_instance_id=engine.instance_id,
        generation=1,
        lease_until=now + dt.timedelta(minutes=5),
        workflow_snapshot=wf,
        nodes={node.id: models.NodeRun(node_id=node.id, status="pending")},
        created_at=now,
        updated_at=now,
        repository=models.RepositoryContext(align_only=align_only),
    )
    await store.runs.put_run(run)
    return run


async def test_execute_node_approval_auto_approves_baseline_align() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        node = models.WorkflowNode(id="approve", name="Approve", type="approval")
        wf = models.WorkflowDefinition(id=BaselineAlignWorkflowID, sandbox_profile_id="test-native", nodes=[node])
        await _owned_run(store, engine, "run-approve", wf, node)
        await engine.execute_node(None, "run-approve", wf, node)
        got = await store.runs.run_state("run-approve")
        assert got is not None
        assert got.nodes["approve"].status == "succeeded"
        assert got.nodes["approve"].attempt == 1
        assert any(ev.type == "gate.auto_approved" for ev in got.events or [])
        assert any(ev.type == "node.started" for ev in got.events or [])
    finally:
        await store.close()


async def test_execute_node_approval_waits_for_manual_decision() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        node = models.WorkflowNode(id="approve", name="Approve", type="approval")
        wf = models.WorkflowDefinition(id="wf-approve-wait", sandbox_profile_id="test-native", nodes=[node])
        await _owned_run(store, engine, "run-wait", wf, node)
        await engine.execute_node(None, "run-wait", wf, node)
        got = await store.runs.run_state("run-wait")
        assert got is not None
        assert got.nodes["approve"].status == "waiting_approval"
        waiting_events = [ev for ev in got.events or [] if ev.type == "gate.waiting"]
        assert waiting_events and "等待人工批准" in waiting_events[-1].message
    finally:
        await store.close()


async def test_execute_node_returns_when_run_not_owned_or_node_not_pending() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        node = models.WorkflowNode(id="approve", name="Approve", type="approval")
        wf = models.WorkflowDefinition(id="wf-owner", sandbox_profile_id="test-native", nodes=[node])
        await _owned_run(store, engine, "run-foreign-lease", wf, node)
        engine.instance_id = "someone-else"
        await engine.execute_node(None, "run-foreign-lease", wf, node)
        got = await store.runs.run_state("run-foreign-lease")
        assert got is not None
        assert got.nodes["approve"].status == "pending"

        engine2 = Engine(store, None)
        run2 = await _owned_run(store, engine2, "run-done-node", wf, node)
        run2.nodes["approve"].status = "succeeded"
        await store.runs.put_run(run2)
        await engine2.execute_node(None, "run-done-node", wf, node)
        got2 = await store.runs.run_state("run-done-node")
        assert got2 is not None
        assert got2.nodes["approve"].status == "succeeded"
    finally:
        await store.close()


async def test_execute_node_cwd_mount_failure_marks_failed_without_running() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        node = models.WorkflowNode(id="approve", name="Approve", type="approval")
        wf = models.WorkflowDefinition(id="wf-cwd", sandbox_profile_id="test-native", nodes=[node])
        run = await _owned_run(store, engine, "run-cwd", wf, node)
        run.nodes["approve"].error = "OCI runtime exec failed: working dir is outside of container mount"
        await store.runs.put_run(run)
        assert sandbox_docker.is_cwd_mount_failure(RuntimeError(run.nodes["approve"].error)) is True
        await engine.execute_node(None, "run-cwd", wf, node)
        got = await store.runs.run_state("run-cwd")
        assert got is not None
        assert got.nodes["approve"].status == "failed"
        assert got.nodes["approve"].attempt == 0
    finally:
        await store.close()


async def test_execute_scheduler_clears_missing_or_queued_runs() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        engine.running["run-missing"] = True
        await engine.execute(None, "run-missing")
        assert "run-missing" not in engine.running

        now = dt.datetime.now(dt.UTC)
        queued = models.Run(
            id="run-queued",
            status="queued",
            nodes={"node": models.NodeRun(node_id="node", status="pending")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(queued)
        engine.running["run-queued"] = True
        await engine.execute(None, "run-queued")
        assert "run-queued" not in engine.running
    finally:
        await store.close()


async def test_execute_cancel_requested_finishes_cancelled() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        node = models.WorkflowNode(id="approve", name="Approve", type="approval")
        wf = models.WorkflowDefinition(id="wf-cancel", sandbox_profile_id="test-native", nodes=[node])
        await _owned_run(store, engine, "run-cancel", wf, node)
        await store.runs.request_run_cancel("run-cancel")
        await engine.execute(None, "run-cancel")
        got = await store.runs.run_state("run-cancel")
        assert got is not None
        assert got.status == "cancelled"
        assert got.nodes["approve"].status == "pending"
    finally:
        await store.close()


async def test_execute_all_succeeded_finishes_run() -> None:
    store = await repo_mod.open_test()
    try:
        engine = Engine(store, None)
        node = models.WorkflowNode(id="approve", name="Approve", type="approval")
        wf = models.WorkflowDefinition(id="wf-done", sandbox_profile_id="test-native", nodes=[node])
        run = await _owned_run(store, engine, "run-done", wf, node)
        run.nodes["approve"].status = "succeeded"
        await store.runs.put_run(run)
        await engine.execute(None, "run-done")
        got = await store.runs.run_state("run-done")
        assert got is not None
        assert got.status == "succeeded"
        events = [ev for ev in got.events or [] if ev.type == "run.succeeded"]
        assert events or any("流水线执行完成" in (ev.message or "") for ev in got.events or [])

        node2 = models.WorkflowNode(id="approve", name="Approve", type="approval")
        wf2 = models.WorkflowDefinition(id="wf-failed", sandbox_profile_id="test-native", nodes=[node2])
        run2 = await _owned_run(store, engine, "run-failed", wf2, node2)
        run2.nodes["approve"].status = "failed"
        await store.runs.put_run(run2)
        await engine.execute(None, "run-failed")
        got2 = await store.runs.run_state("run-failed")
        assert got2 is not None
        assert got2.status == "failed"
    finally:
        await store.close()