"""Covers requirement, binding, lane, assistant-task-stamp, duration and query-projection helpers; overlapping assistant runtime and issue dependency cases live in their dedicated modules.

Adaptations:
The Python repo layer intentionally clips run-view text and builds summary nodes in Python instead of using the SQL JSON projection (``run_summaries_for`` selects ``run_nodes.payload`` and filters in Python). ``test_query_summary_projection_and_scope`` therefore asserts the semantic projection and that node queries are batch-scoped with ``IN`` rather than requiring that projection in SQL. This is a performance parity gap, not a behaviour mismatch; huge strings are still omitted from returned summaries and views. ``test_live_sandbox_run_ids_skips_child_tables`` regression-covers the missing ``:now`` bind in ``live_sandbox_run_ids``.

Platform: no POSIX/network/Docker dependencies; MySQL-only subtests are
skipped/recorded. No platform-specific skips are needed on win32.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import time
from contextlib import contextmanager

from sqlalchemy import event

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.domain import workflow as workflow_domain
from hhcortex.domain.workflow import infer_sop_lane
from hhcortex.repo import requirement as requirement_repo
from hhcortex.repo.analytics import usage_cost_known
from hhcortex.repo.assistant import assistant_task_completion, stamp_assistant_task
from hhcortex.repo.bot_interactions import bot_conversation_id, bot_message_id
from hhcortex.repo.delivery import integration_lock_name
from hhcortex.repo.requirement import (
    _node_child_run,
    _requirement_lane_name,
    _resolved_requirement_workflow,
    _with_sop_binding,
    build_requirement_lanes,
    build_requirement_snapshot,
    order_nodes_by_edges,
)
from hhcortex.repo.runs import (
    run_active_duration,
    run_duration,
    run_execution_duration,
    run_wait_duration,
    summarize_node,
)
from hhcortex.repo.users import bot_identity_id, hex_sha256


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _ms(delta: dt.timedelta) -> int:
    return delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000


@contextmanager
def _record_sql(store):
    queries: list[str] = []

    def before_cursor_execute(
        conn, cursor, statement, parameters, context, executemany
    ) -> None:
        queries.append(statement)

    sync_engine = store.engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield queries
    finally:
        event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)


# --- Requirements ---


def test_build_requirement_snapshot_groups_lanes() -> None:
    now = _now()
    issue = models.Issue(id="iss-1", project_id="p1", kind="requirement", title="多泳道")
    product = models.WorkflowDefinition(
        id="wf-product",
        name="产品 LOOP",
        sop_lane="product",
        nodes=[models.WorkflowNode(id="prd", name="写 PRD")],
    )
    backend = models.WorkflowDefinition(
        id="wf-backend",
        name="后端 LOOP",
        sop_lane="backend",
        nodes=[models.WorkflowNode(id="code", name="实现")],
    )
    frontend = models.WorkflowDefinition(
        id="wf-frontend",
        name="前端 LOOP",
        sop_lane="frontend",
        nodes=[models.WorkflowNode(id="ui", name="页面")],
    )
    runs = [
        models.Run(
            id="run-p",
            workflow_id=product.id,
            workflow_snapshot=product,
            status="succeeded",
            usage=models.TokenUsage(total_tokens=10, cost_usd=0.1, cost_status="reported"),
            nodes={
                "prd": models.NodeRun(
                    node_id="prd",
                    status="succeeded",
                    started_at=now,
                    finished_at=now + dt.timedelta(seconds=1),
                )
            },
            created_at=now,
            updated_at=now + dt.timedelta(seconds=1),
        ),
        models.Run(
            id="run-b",
            workflow_id=backend.id,
            workflow_snapshot=backend,
            status="running",
            usage=models.TokenUsage(total_tokens=20, cost_usd=0.2, cost_status="reported"),
            nodes={
                "code": models.NodeRun(
                    node_id="code",
                    status="running",
                    started_at=now + dt.timedelta(minutes=1),
                )
            },
            created_at=now + dt.timedelta(minutes=1),
        ),
    ]
    workflows = {
        product.id: product,
        backend.id: backend,
        frontend.id: frontend,
    }
    snap = build_requirement_snapshot(
        issue, models.Project(), runs, None, workflows, now + dt.timedelta(minutes=2)
    )
    assert snap.overall.run_count == 2 and snap.overall.tokens == 30
    assert snap.overall.status == "active"
    assert len(snap.lanes) == 2
    assert snap.lanes[0].workflow_id == product.id
    assert snap.lanes[0].started
    assert snap.lanes[0].status == "succeeded"
    assert snap.lanes[1].workflow_id == backend.id
    assert snap.lanes[1].status == "active"
    assert snap.lanes[1].tokens == 20
    assert snap.stages
    assert snap.stages[0].key != "clarify"


def test_build_requirement_snapshot_nests_child_sop_runs() -> None:
    now = _now()
    issue = models.Issue(
        id="iss-n", project_id="p1", kind="requirement", workflow_id="wf-parent"
    )
    child = models.WorkflowDefinition(
        id="wf-mcp",
        name="MCP测试",
        nodes=[
            models.WorkflowNode(id="probe", name="探测"),
            models.WorkflowNode(id="report", name="汇报"),
        ],
    )
    parent = models.WorkflowDefinition(
        id="wf-parent",
        name="多 LOOP 串联",
        nodes=[
            models.WorkflowNode(
                id="mcp1", name="MCP测试", type="sop", sop_workflow_id=child.id
            ),
            models.WorkflowNode(id="gate", name="AI 门禁"),
            models.WorkflowNode(
                id="mcp2", name="MCP测试", type="sop", sop_workflow_id=child.id
            ),
        ],
    )
    runs = [
        models.Run(
            id="run-parent",
            workflow_id=parent.id,
            workflow_snapshot=parent,
            status="running",
            usage=models.TokenUsage(total_tokens=5),
            nodes={
                "mcp1": models.NodeRun(
                    node_id="mcp1",
                    status="running",
                    started_at=now,
                    child_run_id="run-child",
                )
            },
            created_at=now,
        ),
        models.Run(
            id="run-child",
            workflow_id=child.id,
            workflow_snapshot=child,
            status="running",
            execution_context=models.TelemetryContext(
                issue_id=issue.id, parent_run_id="run-parent", parent_node_id="mcp1"
            ),
            usage=models.TokenUsage(total_tokens=7),
            nodes={
                "probe": models.NodeRun(node_id="probe", status="succeeded"),
                "report": models.NodeRun(node_id="report", status="running"),
            },
            created_at=now + dt.timedelta(seconds=1),
        ),
    ]
    workflows = {parent.id: parent, child.id: child}
    snap = build_requirement_snapshot(
        issue, models.Project(), runs, None, workflows, now + dt.timedelta(minutes=1)
    )
    assert len(snap.lanes) == 1 and not snap.lanes[0].orphan
    assert snap.overall.run_count == 1
    assert snap.overall.tokens == 12 and snap.lanes[0].tokens == 12
    stages = snap.lanes[0].stages
    assert len(stages) == 3
    first = stages[0]
    assert first.child_run_id == "run-child"
    assert len(first.children) == 2
    assert first.children[0].status == "succeeded"
    assert first.children[1].status == "running"
    assert snap.lanes[0].status == "active"

    runs[1].nodes["report"].status = "waiting_approval"
    waiting = build_requirement_snapshot(
        issue,
        models.Project(),
        runs,
        None,
        workflows,
        now + dt.timedelta(minutes=1),
    )
    assert waiting.lanes[0].status == "waiting"

    last = stages[2]
    assert last.child_run_id == ""
    assert len(last.children) == 2
    assert last.children[0].status == "pending"

    runs[0].nodes["mcp1"] = models.NodeRun(node_id="mcp1", status="pending")
    reset = build_requirement_snapshot(
        issue,
        models.Project(),
        runs,
        None,
        workflows,
        now + dt.timedelta(minutes=1),
    )
    got = reset.lanes[0].stages[0]
    assert got.child_run_id == ""
    assert got.children[0].status == "pending"
    assert reset.lanes[0].status != "waiting"

    runs[0].nodes["mcp1"] = models.NodeRun(
        node_id="mcp1", status="cancelled", child_run_id="run-child"
    )
    runs[0].nodes["gate"] = models.NodeRun(
        node_id="gate", status="waiting_approval"
    )
    for status in ("cancelled", "canceled"):
        runs[0].status = status
        runs[1].status = status
        cancelled = build_requirement_snapshot(
            issue,
            models.Project(),
            runs,
            None,
            workflows,
            now + dt.timedelta(minutes=1),
        )
        lane = cancelled.lanes[0]
        assert lane.status == "attention"
        assert lane.stages[1].status == "cancelled"
        assert lane.stages[0].children[1].status == "cancelled"
        assert runs[0].nodes["gate"].status == "waiting_approval"
        assert runs[1].nodes["report"].status == "waiting_approval"


def test_order_nodes_by_edges_follows_execution_order() -> None:
    workflow = models.WorkflowDefinition(
        id="wf-order",
        nodes=[
            models.WorkflowNode(id="grep", name="Zevc-Grep索引建立"),
            models.WorkflowNode(id="design", name="方案设计"),
            models.WorkflowNode(id="env", name="准备环境"),
            models.WorkflowNode(id="dev", name="开发实践"),
        ],
        edges=[
            models.WorkflowEdge(id="e1", source="env", target="grep"),
            models.WorkflowEdge(id="e2", source="grep", target="design"),
            models.WorkflowEdge(id="e3", source="design", target="dev"),
        ],
    )
    issue = models.Issue(
        id="iss-order",
        project_id="p1",
        kind="requirement",
        workflow_id=workflow.id,
    )
    snap = build_requirement_snapshot(
        issue,
        models.Project(),
        None,
        None,
        {workflow.id: workflow},
        _now(),
    )
    got = snap.lanes[0].stages
    want = ["准备环境", "Zevc-Grep索引建立", "方案设计", "开发实践"]
    assert len(got) == len(want)
    for index, name in enumerate(want):
        assert got[index].name == name

    cyclic = copy.deepcopy(workflow)
    cyclic.edges.append(models.WorkflowEdge(id="e4", source="dev", target="env"))
    assert len(order_nodes_by_edges(cyclic)) == 4


def test_node_child_run_falls_back_without_child_run_id() -> None:
    now = _now()
    child = models.Run(
        id="run-child",
        status="running",
        execution_context=models.TelemetryContext(
            parent_run_id="run-parent", parent_node_id="gate"
        ),
    )
    parent = models.Run(
        id="run-parent",
        status="running",
        nodes={
            "gate": models.NodeRun(
                node_id="gate", status="running", started_at=now
            )
        },
    )
    got, ok = _node_child_run(parent, [child], "gate")
    assert ok and got is not None and got.id == "run-child"
    parent.nodes["gate"] = models.NodeRun(node_id="gate", status="pending")
    _, ok = _node_child_run(parent, [child], "gate")
    assert not ok


def test_build_requirement_snapshot_uses_bindings() -> None:
    design = models.WorkflowDefinition(
        id="wf-design", name="设计 LOOP", sop_lane="design"
    )
    backend = models.WorkflowDefinition(
        id="wf-backend", name="后端 LOOP", sop_lane="backend"
    )
    frontend = models.WorkflowDefinition(
        id="wf-frontend", name="前端 LOOP", sop_lane="frontend"
    )
    issue = models.Issue(
        id="iss-bind",
        kind="requirement",
        workflow_id=backend.id,
        sop_bindings=[
            models.IssueSOPBinding(workflow_id=design.id, order=1, assignee_user_id=8),
            models.IssueSOPBinding(
                workflow_id=backend.id,
                order=2,
                assignee_user_id=8,
                handoff=["design.md"],
            ),
        ],
    )
    snap = build_requirement_snapshot(
        issue,
        models.Project(),
        None,
        None,
        {design.id: design, backend.id: backend, frontend.id: frontend},
        _now(),
    )
    assert len(snap.lanes) == 2
    assert snap.lanes[0].workflow_id == design.id
    assert snap.lanes[0].assignee_user_id == 8
    assert not snap.lanes[0].started
    assert snap.lanes[1].workflow_id == backend.id
    assert snap.lanes[1].handoff[0] == "design.md"
    assert not snap.stages or snap.stages[0].key != "clarify"


def test_build_requirement_snapshot_single_binding_uses_frozen_run() -> None:
    now = _now()
    bound = models.WorkflowDefinition(
        id="issue-fix-production", name="Issue 修复 · 生产闭环"
    )
    frozen = models.WorkflowDefinition(
        id="sop-sandbox",
        name="Issue修复·沙箱",
        nodes=[models.WorkflowNode(id="comments", name="评论")],
    )
    issue = models.Issue(id="iss-one", kind="issue", workflow_id=bound.id)
    runs = [
        models.Run(
            id="run-sandbox",
            workflow_id=frozen.id,
            workflow_snapshot=frozen,
            status="succeeded",
            created_at=now,
            updated_at=now,
        )
    ]
    snap = build_requirement_snapshot(
        issue,
        models.Project(),
        runs,
        None,
        {bound.id: bound, frozen.id: frozen},
        now + dt.timedelta(minutes=1),
    )
    assert len(snap.lanes) == 1
    lane = snap.lanes[0]
    assert not lane.orphan
    assert lane.workflow_id == frozen.id
    assert lane.workflow_name == frozen.name


def test_build_requirement_snapshot_follows_bound_workflow() -> None:
    product = models.WorkflowDefinition(
        id="wf-product",
        name="产品 LOOP",
        sop_lane="product",
        nodes=[models.WorkflowNode(id="prd", name="写 PRD")],
    )
    backend = models.WorkflowDefinition(
        id="wf-backend",
        name="后端 LOOP",
        sop_lane="backend",
        nodes=[
            models.WorkflowNode(id="code", name="实现"),
            models.WorkflowNode(id="gate", name="门禁"),
        ],
    )
    issue = models.Issue(
        id="iss-inherit",
        kind="requirement",
        workflow_id=backend.id,
        assignee_user_id=3,
    )
    project = models.Project(
        id="p1",
        sop_bindings=[
            models.IssueSOPBinding(workflow_id=product.id, order=1),
            models.IssueSOPBinding(workflow_id=backend.id, order=2),
        ],
    )
    snap = build_requirement_snapshot(
        issue,
        project,
        None,
        None,
        {product.id: product, backend.id: backend},
        _now(),
    )
    assert len(snap.lanes) == 1
    assert snap.lanes[0].workflow_id == backend.id
    assert snap.lanes[0].assignee_user_id == 3
    assert len(snap.lanes[0].stages) == 2
    assert snap.lanes[0].stages[0].name == "实现"
    assert snap.lanes[0].stages[0].status == "pending"
    assert len(snap.stages) == 2
    assert snap.stages[0].label == "实现"
    assert snap.stages[0].key != "clarify"


def test_requirement_overall_ignores_finished_orphan_lanes() -> None:
    now = _now()
    old = models.WorkflowDefinition(
        id="generic-backend-delivery",
        name="通用后端交付 LOOP",
        nodes=[models.WorkflowNode(id="clarify", name="需求定型")],
    )
    bound = models.WorkflowDefinition(
        id="sw-mix",
        name="混排 LOOP",
        nodes=[
            models.WorkflowNode(id="code", name="实现"),
            models.WorkflowNode(id="accept", name="人工验收"),
        ],
    )
    workflows = {old.id: old, bound.id: bound}
    failed_old = models.Run(
        id="run-old",
        workflow_id=old.id,
        workflow_snapshot=old,
        status="failed",
        nodes={"clarify": models.NodeRun(node_id="clarify", status="failed")},
        created_at=now,
    )

    def bound_run(status: str, nodes: dict[str, models.NodeRun]) -> models.Run:
        return models.Run(
            id="run-new",
            workflow_id=bound.id,
            workflow_snapshot=bound,
            status=status,
            nodes=nodes,
            created_at=now + dt.timedelta(minutes=1),
        )

    issue = models.Issue(id="iss-switch", kind="issue", workflow_id=bound.id)
    cases = [
        (
            "bound LOOP waits for approval",
            [
                failed_old,
                bound_run(
                    "waiting",
                    {
                        "code": models.NodeRun(node_id="code", status="succeeded"),
                        "accept": models.NodeRun(
                            node_id="accept", status="waiting_approval"
                        ),
                    },
                ),
            ],
            "waiting",
        ),
        (
            "bound LOOP running",
            [
                failed_old,
                bound_run(
                    "running",
                    {"code": models.NodeRun(node_id="code", status="running")},
                ),
            ],
            "active",
        ),
        (
            "bound LOOP succeeded",
            [
                failed_old,
                bound_run(
                    "succeeded",
                    {
                        "code": models.NodeRun(node_id="code", status="succeeded"),
                        "accept": models.NodeRun(node_id="accept", status="succeeded"),
                    },
                ),
            ],
            "succeeded",
        ),
        (
            "bound LOOP failed itself",
            [
                failed_old,
                bound_run(
                    "failed",
                    {"code": models.NodeRun(node_id="code", status="failed")},
                ),
            ],
            "attention",
        ),
        ("bound LOOP not run yet", [failed_old], "attention"),
    ]
    for name, runs, want in cases:
        snap = build_requirement_snapshot(
            issue,
            models.Project(),
            runs,
            None,
            workflows,
            now + dt.timedelta(minutes=2),
        )
        assert snap.overall.status == want, (name, snap.lanes)
        if len(runs) == 2:
            orphan = next(
                (lane for lane in snap.lanes if lane.workflow_id == old.id), None
            )
            assert orphan is not None and orphan.orphan
            assert orphan.status == "attention"

    live_old = models.Run(
        id="run-old",
        workflow_id=old.id,
        workflow_snapshot=old,
        status="running",
        nodes={"clarify": models.NodeRun(node_id="clarify", status="running")},
        created_at=now,
    )
    done = bound_run(
        "succeeded",
        {
            "code": models.NodeRun(node_id="code", status="succeeded"),
            "accept": models.NodeRun(node_id="accept", status="succeeded"),
        },
    )
    snap = build_requirement_snapshot(
        issue,
        models.Project(),
        [live_old, done],
        None,
        workflows,
        now + dt.timedelta(minutes=2),
    )
    assert snap.overall.status == "active"

    failed_task = models.Task(
        id="task-new",
        issue_id=issue.id,
        workflow_id=bound.id,
        status="failed",
        created_at=now + dt.timedelta(minutes=1),
    )
    snap = build_requirement_snapshot(
        issue,
        models.Project(),
        [failed_old],
        [failed_task],
        workflows,
        now + dt.timedelta(minutes=2),
    )
    assert snap.overall.status == "attention"


def test_requirement_task_without_run_shows_only_pending_work_as_active() -> None:
    now = _now()
    issue = models.Issue(id="iss-task", workflow_id="selected")
    for status, active in (
        ("failed", False),
        ("cancelled", False),
        ("succeeded", False),
        ("queued", True),
        ("dispatched", True),
        ("running", True),
    ):
        task = models.Task(
            id="task",
            issue_id=issue.id,
            workflow_id=issue.workflow_id,
            status=status,
            created_at=now,
        )
        snapshot = build_requirement_snapshot(
            issue, models.Project(), None, [task], None, now
        )
        want = "active" if active else "not_started"
        assert len(snapshot.lanes) == 1
        lane = snapshot.lanes[0]
        assert lane.started is active, status
        assert lane.status == want, status
        assert lane.latest_task_id == task.id, status


async def test_requirement_snapshot_http_store() -> None:
    store = await repo.open_test()
    try:
        wf = models.WorkflowDefinition(
            id="generic-frontend-delivery",
            name="前端交付",
            sandbox_profile_id="test-native",
            nodes=[models.WorkflowNode(id="shape", name="造型")],
        )
        await store.catalog.put_workflow(wf)
        await store.issues.put_issue(
            models.Issue(
                id="iss-req",
                project_id="platform",
                kind="requirement",
                title="看泳道",
            )
        )
        now = _now()
        await store.runs.put_run(
            models.Run(
                id="run-fe",
                workflow_id=wf.id,
                workflow_snapshot=wf,
                status="succeeded",
                execution_context=models.TelemetryContext(
                    issue_id="iss-req", project_id="platform"
                ),
                usage=models.TokenUsage(
                    total_tokens=5, cost_usd=0.01, cost_status="reported"
                ),
                nodes={
                    "shape": models.NodeRun(
                        node_id="shape",
                        status="succeeded",
                        started_at=now,
                        finished_at=now + dt.timedelta(seconds=1),
                    )
                },
                created_at=now,
                updated_at=now + dt.timedelta(seconds=1),
            )
        )
        snap, ok = await store.analytics.requirement_snapshot("iss-req")
        assert ok
        frontend = next(
            (
                lane
                for lane in snap.lanes
                if lane.lane == workflow_domain.SOPLaneFrontend
            ),
            None,
        )
        assert frontend is not None
        assert frontend.started and frontend.status == "succeeded"
    finally:
        await store.close()


def test_requirement_conversation_branches_drop_url_credentials() -> None:
    run = models.Run(
        kind=constants.RunKindWorkspace,
        repositories=[
            models.RepositoryContext(
                repository_id="app",
                name="app",
                web_url="https://user:s3cret-token@github.com/acme/app",
                work_branch="feature/x",
            )
        ],
    )
    conv = requirement_repo._requirement_conversation(
        models.Issue(id="iss-1"), [run]
    )
    assert conv is not None and len(conv.branches) == 1
    assert conv.branches[0].web_url == "https://github.com/acme/app"


# --- Requirement binding ---


def test_with_sop_binding_copies_binding_fields_only() -> None:
    lane = models.RequirementLane(
        binding_id="old",
        lane="backend",
        label="后端 LOOP",
        workflow_id="wf-run",
        workflow_name="后端 LOOP",
        latest_run_id="run-1",
        status="running",
        started=True,
        run_count=2,
        tokens=42,
        assignee_user_id=1,
        order=9,
        depends_on=["x"],
        handoff=["y"],
        orphan=True,
        stages=[models.RequirementNodeStage(node_id="code")],
    )
    binding = models.IssueSOPBinding(
        id="b-1",
        workflow_id="wf-bound",
        order=2,
        assignee_user_id=7,
        depends_on=["b-0"],
        handoff=["prd"],
    )
    got = _with_sop_binding(lane, binding)
    want = copy.deepcopy(lane)
    want.binding_id = "b-1"
    want.assignee_user_id = 7
    want.order = 2
    want.depends_on = ["b-0"]
    want.handoff = ["prd"]
    assert got == want
    assert lane.binding_id == "old" and lane.order == 9


def test_build_requirement_lanes_applies_binding_to_started_lane() -> None:
    now = _now()
    design = models.WorkflowDefinition(
        id="wf-design", name="设计 LOOP", sop_lane="design"
    )
    backend = models.WorkflowDefinition(
        id="wf-backend",
        name="后端 LOOP",
        sop_lane="backend",
        nodes=[models.WorkflowNode(id="code", name="实现")],
    )
    issue = models.Issue(
        id="iss-started",
        kind="requirement",
        sop_bindings=[
            models.IssueSOPBinding(
                id="b-design",
                workflow_id=design.id,
                order=1,
                assignee_user_id=5,
            ),
            models.IssueSOPBinding(
                id="b-backend",
                workflow_id=backend.id,
                order=2,
                assignee_user_id=9,
                depends_on=["b-design"],
                handoff=["design.md"],
            ),
        ],
    )
    runs = [
        models.Run(
            id="run-b",
            workflow_id=backend.id,
            workflow_snapshot=backend,
            status="running",
            nodes={
                "code": models.NodeRun(
                    node_id="code", status="running", started_at=now
                )
            },
            created_at=now,
        )
    ]
    lanes = build_requirement_lanes(
        issue,
        models.Project(),
        runs,
        None,
        None,
        {design.id: design, backend.id: backend},
        now + dt.timedelta(minutes=1),
    )
    assert len(lanes) == 2
    got = lanes[1]
    assert got.workflow_id == backend.id
    assert got.started and got.latest_run_id == "run-b" and not got.orphan
    assert got.binding_id == "b-backend"
    assert got.assignee_user_id == 9 and got.order == 2
    assert got.depends_on == ["b-design"] and got.handoff == ["design.md"]


def test_build_requirement_lanes_single_binding_remaps_started_run() -> None:
    now = _now()
    bound = models.WorkflowDefinition(id="wf-bound", name="绑定 LOOP")
    frozen = models.WorkflowDefinition(
        id="wf-frozen",
        name="冻结 LOOP",
        nodes=[models.WorkflowNode(id="fix", name="修复")],
    )
    issue = models.Issue(
        id="iss-remap",
        kind="issue",
        sop_bindings=[
            models.IssueSOPBinding(
                id="b-only",
                workflow_id=bound.id,
                order=1,
                assignee_user_id=4,
                handoff=["fix.md"],
            )
        ],
    )
    runs = [
        models.Run(
            id="run-frozen",
            workflow_id=frozen.id,
            workflow_snapshot=frozen,
            status="succeeded",
            created_at=now,
            updated_at=now,
        )
    ]
    lanes = build_requirement_lanes(
        issue,
        models.Project(),
        runs,
        None,
        None,
        {bound.id: bound, frozen.id: frozen},
        now + dt.timedelta(minutes=1),
    )
    assert len(lanes) == 1
    got = lanes[0]
    assert got.workflow_id == frozen.id
    assert got.latest_run_id == "run-frozen" and not got.orphan
    assert got.binding_id == "b-only"
    assert got.assignee_user_id == 4 and got.order == 1
    assert got.handoff == ["fix.md"]


# --- Requirement lane ---


def test_resolved_requirement_workflow_prefers_snapshot() -> None:
    catalog = models.WorkflowDefinition(id="wf-a", name="目录 A")
    snapshot = models.WorkflowDefinition(id="wf-a", name="快照 A")
    got = _resolved_requirement_workflow(
        {"wf-a": catalog}, "wf-a", snapshot
    )
    assert got.name == "快照 A"


def test_resolved_requirement_workflow_falls_back_to_catalog() -> None:
    catalog = models.WorkflowDefinition(id="wf-a", name="目录 A")
    got = _resolved_requirement_workflow(
        {"wf-a": catalog}, "wf-a", models.WorkflowDefinition()
    )
    assert got.name == "目录 A"


def test_resolved_requirement_workflow_unknown_returns_zero() -> None:
    got = _resolved_requirement_workflow(
        {}, "wf-missing", models.WorkflowDefinition()
    )
    assert got.id == "" and got.name == ""


def test_requirement_lane_name_falls_back_to_id() -> None:
    assert (
        _requirement_lane_name(
            models.WorkflowDefinition(id="wf-a", name="名字 A"), "wf-a"
        )
        == "名字 A"
    )
    assert (
        _requirement_lane_name(models.WorkflowDefinition(id="wf-a"), "wf-a")
        == "wf-a"
    )
    assert (
        _requirement_lane_name(models.WorkflowDefinition(), "wf-unknown")
        == "wf-unknown"
    )


def test_build_requirement_lanes_names_unknown_binding_by_id() -> None:
    now = _now()
    issue = models.Issue(
        id="iss-unknown-wf",
        kind="requirement",
        sop_bindings=[
            models.IssueSOPBinding(id="b-1", workflow_id="wf-gone", order=1)
        ],
    )
    lanes = build_requirement_lanes(
        issue, models.Project(), None, None, None, {}, now
    )
    assert len(lanes) == 1
    got = lanes[0]
    assert got.workflow_name == "wf-gone" and got.label == "wf-gone"
    assert got.lane == infer_sop_lane(models.WorkflowDefinition(id="wf-gone"))


def test_build_requirement_lanes_keeps_run_snapshot_name() -> None:
    now = _now()
    frozen = models.WorkflowDefinition(
        id="wf-frozen",
        name="冻结 LOOP",
        nodes=[models.WorkflowNode(id="code", name="实现")],
    )
    runs = [
        models.Run(
            id="run-frozen",
            workflow_id=frozen.id,
            workflow_snapshot=frozen,
            status="succeeded",
            created_at=now,
            updated_at=now,
        )
    ]
    lanes = build_requirement_lanes(
        models.Issue(id="iss-frozen"),
        models.Project(),
        runs,
        None,
        None,
        {},
        now + dt.timedelta(minutes=1),
    )
    assert len(lanes) == 1
    got = lanes[0]
    assert got.workflow_name == "冻结 LOOP"
    assert got.label == "冻结 LOOP"
    assert got.started


# --- Assistant task stamps ---


def test_stamp_assistant_task_new_task_defaults() -> None:
    now = dt.datetime(2026, 11, 14, 12, 0, 0)
    got = stamp_assistant_task(
        models.AssistantTask(id="t1", user_id=99),
        models.AssistantTask(),
        7,
        now,
    )
    assert got.created_at == now and got.updated_at == now
    assert got.user_id == 7
    # Empty snapshots are represented as an empty list in Python models.
    assert got.notification_snapshot == []


def test_stamp_assistant_task_keeps_caller_times_for_new_task() -> None:
    now = dt.datetime(2026, 11, 14, 12, 0, 0)
    created = now - dt.timedelta(hours=1)
    updated = now - dt.timedelta(minutes=1)
    got = stamp_assistant_task(
        models.AssistantTask(id="t1", created_at=created, updated_at=updated),
        models.AssistantTask(),
        7,
        now,
    )
    assert got.created_at == created and got.updated_at == updated


def test_stamp_assistant_task_inherits_prior_created_at_and_snapshot() -> None:
    now = dt.datetime(2026, 11, 14, 12, 0, 0)
    prior_created = now - dt.timedelta(days=1)
    prior = models.AssistantTask(
        id="t1",
        created_at=prior_created,
        last_status="ok",
        notification_snapshot=[
            models.NotificationBinding(bot_id="old", events=["succeeded"])
        ],
    )
    value = models.AssistantTask(
        id="t1",
        created_at=now,
        last_status="ok",
        notifications=[models.NotificationBinding(bot_id="new")],
    )
    got = stamp_assistant_task(value, prior, 7, now)
    assert got.created_at == prior_created
    assert len(got.notification_snapshot) == 1
    assert got.notification_snapshot[0].bot_id == "old"
    got.notification_snapshot[0].events[0] = "mutated"
    assert prior.notification_snapshot[0].events[0] == "succeeded"


def test_stamp_assistant_task_refreshes_snapshot_when_run_starts() -> None:
    now = dt.datetime(2026, 11, 14, 12, 0, 0)
    run_at = now - dt.timedelta(seconds=1)
    bindings = [models.NotificationBinding(bot_id="new")]
    prior_snapshot = [models.NotificationBinding(bot_id="old")]
    cases = [
        (
            "idle to running",
            models.AssistantTask(
                id="t1", last_status="ok", notification_snapshot=prior_snapshot
            ),
            "new",
        ),
        (
            "new run while running",
            models.AssistantTask(
                id="t1",
                last_status="running",
                last_run_at=run_at - dt.timedelta(minutes=1),
                notification_snapshot=prior_snapshot,
            ),
            "new",
        ),
        (
            "same run still running",
            models.AssistantTask(
                id="t1",
                last_status="running",
                last_run_at=run_at,
                notification_snapshot=prior_snapshot,
            ),
            "old",
        ),
    ]
    for name, prior, want in cases:
        value = models.AssistantTask(
            id="t1",
            last_status="running",
            last_run_at=run_at,
            notifications=bindings,
        )
        got = stamp_assistant_task(value, prior, 7, now)
        assert len(got.notification_snapshot) == 1, name
        assert got.notification_snapshot[0].bot_id == want, name


def test_assistant_task_completion() -> None:
    run_at = dt.datetime(2026, 11, 14, 12, 0, 0)
    running = models.AssistantTask(id="t1", last_status="running")
    cases = [
        (
            "succeeded uses notification result",
            running,
            models.AssistantTask(
                last_status="ok",
                last_run_at=run_at,
                notification_result="summary",
                last_message="msg",
            ),
            True,
            "succeeded",
            "summary",
        ),
        (
            "failed falls back to last message",
            running,
            models.AssistantTask(
                last_status="error", last_run_at=run_at, last_message="msg"
            ),
            True,
            "failed",
            "msg",
        ),
        (
            "new task",
            models.AssistantTask(),
            models.AssistantTask(last_status="ok", last_run_at=run_at),
            False,
            "",
            "",
        ),
        (
            "prior not running",
            models.AssistantTask(id="t1", last_status="ok"),
            models.AssistantTask(last_status="ok", last_run_at=run_at),
            False,
            "",
            "",
        ),
        (
            "still running",
            running,
            models.AssistantTask(last_status="running", last_run_at=run_at),
            False,
            "",
            "",
        ),
        (
            "unknown status",
            running,
            models.AssistantTask(last_status="skipped", last_run_at=run_at),
            False,
            "",
            "",
        ),
        (
            "missing run time",
            running,
            models.AssistantTask(last_status="ok"),
            False,
            "",
            "",
        ),
    ]
    for name, prior, value, want_ok, want_trigger, want_result in cases:
        result = assistant_task_completion(prior, value)
        if want_ok:
            assert result == (want_trigger, want_result), name
        else:
            assert result is None, name


# --- Hash helpers ---


def test_hex_sha256_known_vectors() -> None:
    assert (
        hex_sha256("")
        == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )
    assert (
        hex_sha256("abc")
        == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_hash_callers_keep_legacy_output() -> None:
    def legacy(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    assert bot_conversation_id("bot", "group", "chat") == legacy(
        "bot\x00group\x00chat"
    )
    assert bot_message_id("bot", "msg") == legacy("bot\x00msg")
    assert bot_identity_id("bot", "sender") == legacy("bot\x00sender")
    long_name = "r" * 80
    assert integration_lock_name(long_name) == (
        "agentflow:integrate:" + legacy(long_name)[:40]
    )
    assert integration_lock_name("repo-1") == "agentflow:integrate:repo-1"


# --- Duration helpers ---


def test_run_duration_prefers_last_node_finish() -> None:
    created = dt.datetime(2026, 8, 17, 16, 6, 46)
    close_at = dt.datetime(2026, 8, 17, 17, 40, 17)
    restored_at = dt.datetime(2026, 8, 18, 4, 21, 0)
    run = models.Run(
        status="succeeded",
        created_at=created,
        updated_at=restored_at,
        nodes={
            "analyze": models.NodeRun(finished_at=created + dt.timedelta(minutes=7)),
            "close": models.NodeRun(finished_at=close_at),
        },
    )
    got = run_duration(run, restored_at)
    want = _ms(close_at - created)
    assert got == want
    assert got != _ms(restored_at - created)


def test_run_execution_duration_sums_node_time() -> None:
    created = dt.datetime(2026, 8, 17, 16, 0, 0)
    run = models.Run(
        status="succeeded",
        created_at=created,
        updated_at=created + dt.timedelta(hours=6),
        nodes={
            "analyze": models.NodeRun(
                started_at=created + dt.timedelta(hours=1),
                finished_at=created + dt.timedelta(minutes=70),
            ),
            "running": models.NodeRun(
                started_at=created + dt.timedelta(hours=2)
            ),
            "broken": models.NodeRun(
                started_at=created + dt.timedelta(hours=3),
                finished_at=created + dt.timedelta(hours=2),
            ),
            "close": models.NodeRun(
                started_at=created + dt.timedelta(hours=4),
                finished_at=created + dt.timedelta(hours=4, minutes=5),
            ),
        },
    )
    got = run_execution_duration(run)
    assert got == _ms(dt.timedelta(minutes=15))
    wall = run_duration(run, created + dt.timedelta(hours=6))
    assert wall > got


def test_run_wait_duration_excludes_execution() -> None:
    created = dt.datetime(2026, 8, 17, 16, 0, 0)
    last_finished = created + dt.timedelta(hours=3)
    run = models.Run(
        status="succeeded",
        created_at=created,
        nodes={
            "work": models.NodeRun(
                started_at=created + dt.timedelta(hours=2),
                finished_at=last_finished,
            )
        },
    )
    assert run_execution_duration(run) == _ms(dt.timedelta(hours=1))
    assert run_wait_duration(run, last_finished) == _ms(dt.timedelta(hours=2))


def test_run_wait_duration_merges_parallel_node_intervals() -> None:
    created = dt.datetime(2026, 8, 17, 16, 0, 0)
    finished = created + dt.timedelta(minutes=10)
    run = models.Run(
        status="succeeded",
        created_at=created,
        nodes={
            "a": models.NodeRun(
                started_at=created + dt.timedelta(minutes=5), finished_at=finished
            ),
            "b": models.NodeRun(
                started_at=created + dt.timedelta(minutes=5), finished_at=finished
            ),
        },
    )
    assert run_execution_duration(run) == _ms(dt.timedelta(minutes=10))
    assert run_active_duration(run, finished) == _ms(dt.timedelta(minutes=5))
    assert run_wait_duration(run, finished) == _ms(dt.timedelta(minutes=5))


def test_usage_cost_known() -> None:
    assert usage_cost_known(models.TokenUsage(cost_status="reported"))
    assert not usage_cost_known(
        models.TokenUsage(cost_status="unknown", cost_usd=1)
    )
    assert usage_cost_known(models.TokenUsage(cost_usd=0.5))
    assert not usage_cost_known(models.TokenUsage())


# --- Query performance ---
#
# SQL text assertions that require SQL JSON projection are adapted: Python
# projects summaries in Python and records the bounded-batch query shape
# instead (gap documented in the module docstring).


async def test_query_summary_projection_and_scope() -> None:
    store = await repo.open_test()
    try:
        prefix = f"query-{time.time_ns()}-"
        now = _now().replace(microsecond=(_now().microsecond // 1000) * 1000)
        issue = models.Issue(
            id=prefix + "issue", project_id="platform", title="legacy"
        )
        await store.issues.put_issue(issue)
        node = models.NodeRun(
            node_id="node",
            status="succeeded",
            attempt=3,
            rework_count=2,
            provider="mock",
            model="model",
            output="large-output" * 100000,
            feedback="feedback" * 10000,
            error="e" * 200,
            started_at=now - dt.timedelta(minutes=1),
            finished_at=now,
            tool_calls=7,
            usage=models.TokenUsage(total_tokens=123, cost_usd=1.2),
        )
        for index in range(3):
            run_id = f"{prefix}{index}"
            context = models.TelemetryContext(issue_id=issue.id)
            if index == 1:
                context.project_id = "other"
            if index == 2:
                context.issue_id = "other"
            run = models.Run(
                id=run_id,
                workflow_id=prefix,
                created_at=now,
                status="succeeded",
                execution_context=context,
                nodes={"node": copy.deepcopy(node)},
                artifacts=[
                    models.Artifact(
                        id=run_id + "artifact",
                        run_id=run_id,
                        content="artifact" * 1000,
                    )
                ],
            )
            if index == 0:
                run.workflow_snapshot = models.WorkflowDefinition(
                    id=prefix,
                    name="自由协作",
                    collaboration_mode="group",
                    description="graph" * 1000,
                )
            await store.runs.put_run(run)

        with _record_sql(store) as queries:
            got = await store.runs.run_summaries_for(
                models.AnalyticsFilter(
                    project_id="platform",
                    workflow_id=prefix,
                    from_=now,
                    to=now,
                ),
                issue.id,
            )
        assert got is not None and len(got) == 1
        assert got[0].id == prefix + "0"
        snap = got[0].workflow_snapshot
        assert snap.id == prefix
        assert snap.name == "自由协作"
        assert snap.collaboration_mode == "group"
        assert snap.description == ""
        expected = summarize_node(node, "node", "succeeded", 3)
        assert got[0].nodes["node"] == expected
        assert got[0].artifact_count == 1 and len(got[0].artifacts) == 0

        node_queries = [query for query in queries if "run_nodes" in query]
        assert node_queries
        for query in node_queries:
            assert " IN " in query

        later = await store.runs.run_summaries_for(
            models.AnalyticsFilter(
                workflow_id=prefix, from_=now + dt.timedelta(seconds=1)
            ),
            "",
        )
        assert not later
    finally:
        await store.close()


async def test_project_list_batches_members() -> None:
    store = await repo.open_test()
    try:
        prefix = f"project-query-{time.time_ns()}-"
        for index in range(8):
            project_id = f"{prefix}{index}"
            await store.projects.put_project(
                models.Project(
                    id=project_id,
                    name=project_id,
                    members=[models.ProjectMember(user_id=1, role="maintainer")],
                )
            )
        with _record_sql(store) as queries:
            projects = await store.projects.projects()
        assert len(queries) == 2
        for project in projects:
            if project.id.startswith(prefix):
                assert len(project.members or []) == 1
                assert project.members[0].user_id == 1
    finally:
        await store.close()


async def test_run_stream_bounds_history() -> None:
    store = await repo.open_test()
    try:
        run_id = f"stream-query-{time.time_ns()}"
        run = models.Run(
            id=run_id,
            revision=3,
            status="succeeded",
            nodes={},
            log_sequence=150,
            telemetry_sequence=150,
            artifacts=[
                models.Artifact(
                    id=run_id + "a", run_id=run_id, content="must not load"
                )
            ],
        )
        for index in range(1, 151):
            run.logs.append(models.LogRecord(sequence=index, body="log"))
            run.telemetry.append(
                models.TelemetryEvent(sequence=index, message="event")
            )
        await store.runs.put_run(run)
        got = await store.runs.run_stream_view(run_id)
        assert got is not None
        assert len(got.logs) == 80
        assert got.logs[0].sequence == 71 and got.logs[79].sequence == 150
        assert len(got.telemetry) == 80 and got.telemetry[0].sequence == 71
        assert got.log_sequence == 150 and got.telemetry_sequence == 150
        assert len(got.artifacts) == 1 and got.artifacts[0].content == ""

        with _record_sql(store) as queries:
            revision, ok = await store.runs.run_revision(run_id)
            assert ok and revision == 4
            assert await store.runs.run_exists(run_id)
            assert not await store.runs.run_exists(run_id + "missing")
        for query in queries:
            assert "SELECT *" not in query
            assert "run_nodes" not in query
    finally:
        await store.close()


async def test_live_sandbox_run_ids_skips_child_tables() -> None:
    store = await repo.open_test()
    try:
        prefix = f"sandbox-ids-{time.time_ns()}-"
        keep = models.Run(
            id=prefix + "failed",
            status="failed",
            nodes={
                "n": models.NodeRun(
                    node_id="n", status="failed", output="x" * 1024
                )
            },
        )
        drop = models.Run(
            id=prefix + "succeeded",
            status="succeeded",
            workspace_cleaned_at=_now(),
            nodes={
                "n": models.NodeRun(
                    node_id="n", status="succeeded", output="x" * 1024
                )
            },
        )
        await store.runs.put_run(keep)
        await store.runs.put_run(drop)
        with _record_sql(store) as queries:
            ids = await store.runs.live_sandbox_run_ids()
        assert ids is not None
        assert keep.id in ids and drop.id not in ids
        for query in queries:
            assert "run_nodes" not in query
            assert "run_artifacts" not in query
            assert "run_logs" not in query
            assert "run_telemetry" not in query
    finally:
        await store.close()


async def test_run_view_limits_large_text_before_transfer() -> None:
    store = await repo.open_test()
    try:
        run_id = f"detail-query-{time.time_ns()}"
        text = "中文测试" * 10000
        run = models.Run(
            id=run_id,
            status="succeeded",
            nodes={
                "n": models.NodeRun(
                    node_id="n",
                    status="succeeded",
                    output=text,
                    error=text,
                    feedback=text,
                    activity=text,
                    session_id="session",
                )
            },
        )
        await store.runs.put_run(run)
        view = await store.runs.run_view(run_id)
        assert view is not None
        node = view.nodes["n"]
        assert node is not None
        assert node.output == text[:2501]
        assert node.error == text[:1201]
        assert node.feedback == text[:801]
        assert node.activity == text[:301]
        assert node.session_id == "session"
        full = await store.runs.run(run_id)
        assert full is not None and full.nodes["n"].output == text

        ids = [f"missing-{index}" for index in range(501)]
        ids.append(run_id)
        async with store.engine.connect() as conn:
            nodes = await store.runs._run_node_summaries(conn, ids)
            counts = await store.runs._artifact_counts(conn, ids)
        assert nodes[run_id]["n"] is not None
        assert counts.get(run_id, 0) == 0
    finally:
        await store.close()


async def test_failed_run_view_projects_bounded_tail() -> None:
    store = await repo.open_test()
    try:
        now_ns = time.time_ns()
        run_id = f"failure-tail-{now_ns}"
        tail = "终🙂" * (constants.RunFailureTailChars // 2)
        output = "开" * (constants.RunOutputPreviewChars + 1) + tail
        nodes = {
            "failed": models.NodeRun(
                node_id="failed", status="failed", output=output
            ),
            "short": models.NodeRun(
                node_id="short", status="failed", output="短"
            ),
            "success": models.NodeRun(
                node_id="success", status="succeeded", output=output
            ),
        }
        await store.runs.put_run(
            models.Run(id=run_id, status="failed", nodes=nodes)
        )
        view = await store.runs.run_view(run_id)
        assert view is not None and len(view.nodes) == len(nodes)
        assert view.nodes["failed"].output_tail == tail
        assert view.nodes["failed"].output == "开" * (
            constants.RunOutputPreviewChars + 1
        )
        assert view.nodes["short"].output_tail == ""
        assert view.nodes["success"].output_tail == ""
        full = await store.runs.run(run_id)
        assert full is not None
        assert full.nodes["failed"].output == output
        assert full.nodes["failed"].output_tail == ""
    finally:
        await store.close()


async def test_unchanged_mr_link_does_not_write() -> None:
    store = await repo.open_test()
    try:
        project = f"mr-query-{time.time_ns()}"
        await store.delivery.ensure_mr_delivery_state(project, 1, "url", "issue")
        with _record_sql(store) as queries:
            await store.delivery.ensure_mr_delivery_state(
                project, 1, "url", "issue"
            )
        for query in queries:
            upper = query.lstrip().upper()
            assert not upper.startswith("INSERT")
            assert not upper.startswith("UPDATE")
        await store.delivery.ensure_mr_delivery_state(
            project, 1, "new-url", "issue"
        )
        state = await store.delivery.mr_delivery_state(project, 1)
        assert state is not None and state.mrurl == "new-url"
    finally:
        await store.close()


async def test_runner_control_does_not_load_payload() -> None:
    store = await repo.open_test()
    try:
        task_id = f"runner-control-query-{time.time_ns()}"
        await store.runners.put_runner_task(
            models.RunnerTask(
                id=task_id,
                provider="mock",
                status="running",
                desired_state="cancelled",
                lease_owner="owner",
                prompt="large prompt" * 100000,
            )
        )
        with _record_sql(store) as queries:
            got = await store.runners.runner_task_control(task_id)
        assert got is not None
        assert got.lease_owner == "owner"
        assert got.desired_state == "cancelled"
        assert got.status == "running"
        assert got.prompt == ""
        assert len(queries) == 1
        assert "payload" not in queries[0].lower()
        assert "select *" not in queries[0].lower()
    finally:
        await store.close()


async def test_run_summary_empty_project_keeps_array() -> None:
    store = await repo.open_test()
    try:
        got = await store.runs.run_summaries_for(
            models.AnalyticsFilter(project_id="missing"), ""
        )
        assert got is not None and len(got) == 0
        unfiltered = await store.runs.run_summaries()
        assert unfiltered is None
    finally:
        await store.close()