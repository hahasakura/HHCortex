"""RequirementSnapshot aggregates a requirement's issue, runs, tasks and bound
workflows into the read-only progress view. It lives on AnalyticsRepo (the
read-only cross-domain analytics plane), not on Store.
"""

from __future__ import annotations

import copy
import datetime as dt

from hhcortex.domain import issue as issue_domain
from hhcortex.domain import models
from hhcortex.domain import run as run_domain
from hhcortex.domain import workflow as workflow_domain
from hhcortex.domain.project import strip_url_credentials
from hhcortex.repo._db import utc_now

MAX_NESTED_STAGE_DEPTH = 6


def _t(value: dt.datetime | None) -> dt.datetime | None:
    """Normalize to a naive UTC instant; None for missing/zero times."""
    if value is None or value.year <= 1:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _ms(start: dt.datetime | None, end: dt.datetime | None) -> int:
    a, b = _t(start), _t(end)
    if a is None or b is None or b <= a:
        return 0
    return int((b - a).total_seconds() * 1000)


def _after(a: dt.datetime | None, b: dt.datetime | None) -> bool:
    aa, bb = _t(a), _t(b)
    if aa is None:
        return False
    if bb is None:
        return True
    return aa > bb


def _is_zero(value: dt.datetime | None) -> bool:
    return _t(value) is None


def _run_is_zero(run: models.Run | None) -> bool:
    return run is None or run.id == ""


def _usage_cost_known(usage: models.TokenUsage) -> bool:
    status = (usage.cost_status or "").strip().lower()
    if status in ("reported", "estimated"):
        return True
    if status == "unknown":
        return False
    return usage.cost_usd > 0


def _is_cancelled_status(status: str) -> bool:
    return status in ("cancelled", "canceled")


def _resolved_requirement_workflow(
    workflows: dict[str, models.WorkflowDefinition],
    workflow_id: str,
    snapshot: models.WorkflowDefinition | None,
) -> models.WorkflowDefinition:
    if snapshot is not None and snapshot.id != "":
        return snapshot
    return workflows.get(workflow_id) or models.WorkflowDefinition()


def _requirement_lane_name(workflow: models.WorkflowDefinition, workflow_id: str) -> str:
    if workflow.name != "":
        return workflow.name
    return workflow_id


def _with_sop_binding(lane: models.RequirementLane, binding: models.IssueSOPBinding) -> models.RequirementLane:
    copied = copy.deepcopy(lane)
    copied.binding_id = binding.id
    copied.assignee_user_id = binding.assignee_user_id
    copied.order = binding.order
    copied.depends_on = list(binding.depends_on or [])
    copied.handoff = list(binding.handoff or [])
    return copied


def _requirement_conversation(
    issue: models.Issue, runs: list[models.Run]
) -> models.RequirementConversation | None:
    conv = models.RequirementConversation(
        session_id=(issue.conversation_session_id or "").strip()
    )
    workspaces = 0
    seen: dict[str, bool] = {}
    for run in runs:
        if not run_domain.run_is_workspace(run):
            continue
        workspaces += 1
        for rc in run_domain.run_repository_contexts(run):
            branch = models.RequirementBranch(
                repository=rc.name,
                web_url=strip_url_credentials(rc.web_url),
                base_branch=rc.base_branch,
                work_branch=rc.work_branch,
            )
            key = branch.repository + "\x00" + branch.work_branch
            if branch.repository == "" or seen.get(key):
                continue
            seen[key] = True
            conv.branches.append(branch)
    if conv.session_id == "" and workspaces == 0:
        return None
    return conv





def split_nested_runs(
    runs: list[models.Run],
) -> tuple[list[models.Run], dict[str, list[models.Run]]]:
    ids = {run.id for run in runs}
    top: list[models.Run] = []
    nested: dict[str, list[models.Run]] = {}
    for run in runs:
        parent = (run.execution_context.parent_run_id or "").strip()
        if parent != "" and parent != run.id and parent in ids:
            nested.setdefault(parent, []).append(run)
            continue
        top.append(run)
    return top, nested


def _nested_run_usage(
    run_id: str, nested: dict[str, list[models.Run]], depth: int
) -> tuple[int, float]:
    if depth > MAX_NESTED_STAGE_DEPTH:
        return 0, 0.0
    tokens = 0
    cost = 0.0
    for child in nested.get(run_id, []) or []:
        t, c = _nested_run_usage(child.id, nested, depth + 1)
        tokens += child.usage.total_tokens + t
        cost += child.usage.cost_usd + c
    return tokens, cost


def _execution_duration(run: models.Run) -> int:
    from hhcortex.repo.runs import run_execution_duration

    return run_execution_duration(run)


def _ended_at(run: models.Run, now: dt.datetime) -> dt.datetime | None:
    from hhcortex.repo.runs import run_ended_at

    return _t(run_ended_at(run, now))


def _lane_status_from_run(run: models.Run) -> str:
    if run.id == "":
        return "not_started"
    if _is_cancelled_status(run.status):
        return "attention"
    for node in (run.nodes or {}).values():
        if node is None:
            continue
        if node.status == "failed":
            return "attention"
        if node.status == "waiting_approval":
            return "waiting"
    if run.status in ("running", "queued"):
        return "active"
    if run.status == "waiting":
        return "waiting"
    if run.status == "succeeded":
        return "succeeded"
    if run.status == "failed":
        return "attention"
    return "active"


def order_nodes_by_edges(workflow: models.WorkflowDefinition) -> list[models.WorkflowNode]:
    nodes = list(workflow.nodes or [])
    if len(nodes) < 2 or not (workflow.edges or []):
        return nodes
    known: set[str] = set()
    for node in nodes:
        if node.id == "":
            return nodes
        known.add(node.id)
    indegree: dict[str, int] = {node.id: 0 for node in nodes}
    children: dict[str, list[str]] = {}
    for edge in workflow.edges or []:
        if edge.source == edge.target or edge.source not in known or edge.target not in known:
            continue
        indegree[edge.target] = indegree.get(edge.target, 0) + 1
        children.setdefault(edge.source, []).append(edge.target)
    placed: dict[str, bool] = {node.id: False for node in nodes}
    out: list[models.WorkflowNode] = []
    while len(out) < len(nodes):
        progress = False
        for node in nodes:
            if placed.get(node.id) or indegree.get(node.id, 0) > 0:
                continue
            out.append(node)
            placed[node.id] = True
            for child in children.get(node.id, []):
                indegree[child] = indegree.get(child, 0) - 1
            progress = True
            break
        if not progress:
            for node in nodes:
                if not placed.get(node.id):
                    out.append(node)
                    placed[node.id] = True
    return out


def _planned_sop_children(
    node: models.WorkflowNode,
    workflows: dict[str, models.WorkflowDefinition],
    depth: int,
) -> list[models.RequirementNodeStage]:
    ref = (node.sop_workflow_id or "").strip()
    if node.type != "sop" or ref == "" or depth >= MAX_NESTED_STAGE_DEPTH:
        return []
    child = workflows.get(ref)
    if child is None:
        return []
    return planned_node_stages(child, workflows, depth + 1)


def planned_node_stages(
    workflow: models.WorkflowDefinition,
    workflows: dict[str, models.WorkflowDefinition],
    depth: int,
) -> list[models.RequirementNodeStage]:
    out: list[models.RequirementNodeStage] = []
    for node in order_nodes_by_edges(workflow):
        name = node.name
        if name == "":
            name = node.id
        if name == "":
            continue
        item = models.RequirementNodeStage(node_id=node.id, name=name, status="pending")
        item.children = _planned_sop_children(node, workflows, depth)
        out.append(item)
    return out


def stages_wait_for_human(stages: list[models.RequirementNodeStage]) -> bool:
    for stage in stages or []:
        if stage.status == "waiting_approval" or stages_wait_for_human(stage.children):
            return True
    return False


def _latest_nested_run(
    runs: list[models.Run], node_id: str
) -> tuple[models.Run | None, bool]:
    latest: models.Run | None = None
    for run in runs or []:
        if (run.execution_context.parent_node_id or "") != node_id:
            continue
        if latest is None or latest.id == "" or _after(run.created_at, latest.created_at):
            latest = run
    if latest is not None and latest.id != "":
        return latest, True
    return None, False


def _node_child_run(
    parent: models.Run, runs: list[models.Run], node_id: str
) -> tuple[models.Run | None, bool]:
    nr = (parent.nodes or {}).get(node_id)
    if nr is not None and nr.child_run_id != "":
        for run in runs or []:
            if run.id == nr.child_run_id:
                return run, True
    if nr is not None and nr.status == "pending":
        return None, False
    return _latest_nested_run(runs, node_id)


def lane_node_stages(
    run: models.Run,
    workflows: dict[str, models.WorkflowDefinition],
    nested: dict[str, list[models.Run]],
    now: dt.datetime,
    depth: int,
) -> list[models.RequirementNodeStage]:
    workflow = run.workflow_snapshot
    if workflow is None or workflow.id == "":
        workflow = workflows.get(run.workflow_id) or models.WorkflowDefinition()

    def stage_status(node: models.NodeRun) -> str:
        if _is_cancelled_status(run.status) and node.status == "waiting_approval":
            return "cancelled"
        return node.status

    def with_child(
        item: models.RequirementNodeStage, node: models.WorkflowNode
    ) -> models.RequirementNodeStage:
        if depth >= MAX_NESTED_STAGE_DEPTH:
            return item
        child, ok = _node_child_run(run, nested.get(run.id, []) or [], item.node_id)
        if ok and child is not None:
            item.child_run_id = child.id
            item.children = lane_node_stages(child, workflows, nested, now, depth + 1)
        else:
            item.children = _planned_sop_children(node, workflows, depth)
        return item

    out: list[models.RequirementNodeStage] = []
    for node in order_nodes_by_edges(workflow):
        item = models.RequirementNodeStage(node_id=node.id, name=node.name, status="pending")
        if item.name == "":
            item.name = node.id
        nr = (run.nodes or {}).get(node.id)
        if nr is not None:
            item.status = stage_status(nr)
            started = _t(nr.started_at)
            finished = _t(nr.finished_at)
            if started is not None and finished is not None and finished > started:
                item.duration_ms = int((finished - started).total_seconds() * 1000)
            elif (
                started is not None
                and nr.status == "running"
                and _after(now, started)
            ):
                item.duration_ms = int((_t(now) - started).total_seconds() * 1000)
        out.append(with_child(item, node))
    if not out:
        ids = sorted((run.nodes or {}).keys())
        for node_id in ids:
            nr = (run.nodes or {}).get(node_id)
            if nr is None:
                continue
            out.append(
                with_child(
                    models.RequirementNodeStage(
                        node_id=node_id, name=node_id, status=stage_status(nr)
                    ),
                    models.WorkflowNode(),
                )
            )
    return out


def build_requirement_lanes(
    issue: models.Issue,
    project: models.Project | None,
    runs: list[models.Run],
    nested: dict[str, list[models.Run]],
    tasks: list[models.Task],
    workflows: dict[str, models.WorkflowDefinition],
    now: dt.datetime,
) -> list[models.RequirementLane]:
    workflows = workflows or {}
    runs = runs or []
    nested = nested or {}
    tasks = tasks or []

    class _Acc:
        def __init__(self, lane: models.RequirementLane) -> None:
            self.lane = lane
            self.latest: dt.datetime | None = None
            self.latest_run: models.Run = models.Run()
            self.has_pending_task = False

    by_wf: dict[str, _Acc] = {}

    def accumulate(
        workflow_id: str, workflow: models.WorkflowDefinition | None
    ) -> _Acc | None:
        workflow_id = (workflow_id or "").strip()
        if workflow_id == "":
            return None
        acc = by_wf.get(workflow_id)
        if acc is None:
            resolved = _resolved_requirement_workflow(
                workflows, workflow_id, workflow
            )
            lane = workflow_domain.infer_sop_lane(resolved)
            name = _requirement_lane_name(resolved, workflow_id)
            acc = _Acc(
                models.RequirementLane(
                    lane=lane,
                    label=name,
                    workflow_id=workflow_id,
                    workflow_name=name,
                )
            )
            by_wf[workflow_id] = acc
        return acc

    for run in runs:
        workflow = _resolved_requirement_workflow(
            workflows, run.workflow_id, run.workflow_snapshot
        )
        acc = accumulate(run.workflow_id, workflow)
        if acc is None:
            continue
        acc.lane.started = True
        acc.lane.run_count += 1
        child_tokens, child_cost = _nested_run_usage(run.id, nested, 0)
        acc.lane.tokens += run.usage.total_tokens + child_tokens
        acc.lane.cost_usd += run.usage.cost_usd + child_cost
        acc.lane.execution_duration_ms += _execution_duration(run)
        if run.status == "failed":
            acc.lane.failed_runs += 1
        if acc.latest is None or _after(run.created_at, acc.latest):
            acc.latest = _t(run.created_at)
            acc.latest_run = run
            acc.lane.latest_run_id = run.id
            if (
                (acc.lane.workflow_name == "" or acc.lane.workflow_name == run.workflow_id)
                and workflow.name != ""
            ):
                acc.lane.workflow_name = workflow.name
                acc.lane.label = workflow.name

    for task in tasks:
        workflow = workflows.get(task.workflow_id) or models.WorkflowDefinition()
        acc = accumulate(task.workflow_id, workflow)
        if acc is None:
            continue
        if task.status in ("queued", "dispatched", "running"):
            acc.has_pending_task = True
        if acc.latest is None or _after(task.created_at, acc.latest):
            acc.lane.latest_task_id = task.id
        elif acc.lane.latest_run_id != "":
            for run_task in tasks:
                if run_task.run_id == acc.lane.latest_run_id:
                    acc.lane.latest_task_id = run_task.id
                    break

    for acc in by_wf.values():
        if acc.latest_run.id != "":
            acc.lane.status = _lane_status_from_run(acc.latest_run)
            acc.lane.stages = lane_node_stages(
                acc.latest_run, workflows, nested, now, 0
            )
            if acc.lane.status == "active" and stages_wait_for_human(acc.lane.stages):
                acc.lane.status = "waiting"
        elif acc.has_pending_task:
            acc.lane.started = True
            acc.lane.status = "active"
            if not acc.lane.stages:
                wf = workflows.get(acc.lane.workflow_id) or models.WorkflowDefinition()
                acc.lane.stages = planned_node_stages(wf, workflows, 0)
        else:
            acc.lane.status = "not_started"
            wf = workflows.get(acc.lane.workflow_id) or models.WorkflowDefinition()
            acc.lane.stages = planned_node_stages(wf, workflows, 0)

    bindings = workflow_domain.resolve_sop_bindings(
        issue, project if project is not None else models.Project()
    )
    out: list[models.RequirementLane] = []
    bound: dict[str, bool] = {}
    for binding in bindings:
        bound[binding.workflow_id] = True
        lane = _with_sop_binding(
            models.RequirementLane(
                workflow_id=binding.workflow_id, status="not_started"
            ),
            binding,
        )
        workflow = workflows.get(binding.workflow_id) or models.WorkflowDefinition()
        lane.lane = workflow_domain.infer_sop_lane(workflow)
        if workflow.id == "":
            lane.lane = workflow_domain.infer_sop_lane(
                models.WorkflowDefinition(id=binding.workflow_id)
            )
        lane.workflow_name = _requirement_lane_name(workflow, binding.workflow_id)
        lane.label = lane.workflow_name
        acc = by_wf.get(binding.workflow_id)
        if acc is not None:
            copied = _with_sop_binding(acc.lane, binding)
            if copied.label == "":
                copied.label = lane.label
            if not copied.stages:
                copied.stages = planned_node_stages(workflow, workflows, 0)
            out.append(copied)
            continue
        lane.stages = planned_node_stages(workflow, workflows, 0)
        out.append(lane)

    if len(bindings) == 1:
        started = 0
        latest_acc: _Acc | None = None
        for acc in by_wf.values():
            if not acc.lane.started:
                continue
            started += 1
            if latest_acc is None or _after(acc.latest, latest_acc.latest):
                latest_acc = acc
        if latest_acc is not None and started == 1:
            if latest_acc.lane.workflow_id == bindings[0].workflow_id:
                return out
            lane = _with_sop_binding(latest_acc.lane, bindings[0])
            lane.orphan = False
            return [lane]

    orphans: list[models.RequirementLane] = []
    for wf_id, acc in by_wf.items():
        if bound.get(wf_id) or not acc.lane.started:
            continue
        orphan = acc.lane
        orphan.orphan = True
        orphans.append(orphan)
    orphans.sort(key=lambda lane: lane.workflow_name)
    out.extend(orphans)
    return out


def requirement_status_lanes(
    lanes: list[models.RequirementLane],
) -> list[models.RequirementLane]:
    bound_run = any(
        lane.started and not lane.orphan and lane.latest_run_id != ""
        for lane in lanes or []
    )
    if not bound_run:
        return list(lanes or [])
    return [
        lane
        for lane in lanes or []
        if not (lane.orphan and lane.status not in ("active", "waiting"))
    ]


def overall_requirement_status(
    issue: models.Issue, lanes: list[models.RequirementLane]
) -> str:
    if issue_domain.issue_delivery_locked(issue):
        return "closed"
    rank = {
        "attention": 0,
        "waiting": 1,
        "active": 2,
        "succeeded": 3,
        "closed": 4,
        "not_started": 5,
    }
    best = "not_started"
    started = 0
    for lane in requirement_status_lanes(lanes):
        if lane.started:
            started += 1
        r = rank.get(lane.status)
        if r is not None and r < rank.get(best, 5):
            best = lane.status
    if started == 0:
        return "not_started"
    return best


def _primary_requirement_lane(
    issue: models.Issue, lanes: list[models.RequirementLane]
) -> models.RequirementLane | None:
    want = (issue.workflow_id or "").strip()
    if want != "":
        for lane in lanes or []:
            if lane.workflow_id == want and not lane.orphan:
                return lane
    for lane in lanes or []:
        if not lane.orphan:
            return lane
    if lanes:
        return lanes[0]
    return None


def requirement_lifecycle(
    issue: models.Issue, lanes: list[models.RequirementLane]
) -> list[models.RequirementStage]:
    primary = _primary_requirement_lane(issue, lanes)
    if primary is None:
        return []
    if primary.stages:
        out: list[models.RequirementStage] = []
        for node in primary.stages:
            label = node.name
            if label == "":
                label = node.node_id
            out.append(
                models.RequirementStage(
                    key=node.node_id, label=label, status=node.status
                )
            )
        return out
    status = primary.status or "not_started"
    label = primary.label
    if label == "":
        label = primary.workflow_name
    if label == "":
        label = workflow_domain.sop_lane_label(primary.lane)
    key = primary.workflow_id
    if key == "":
        key = primary.binding_id
    return [
        models.RequirementStage(
            key=key, label=label, status=status, hint=primary.workflow_name
        )
    ]


def requirement_overall(
    issue: models.Issue,
    lanes: list[models.RequirementLane],
    runs: list[models.Run],
    nested: dict[str, list[models.Run]],
    now: dt.datetime,
) -> models.RequirementOverall:
    out = models.RequirementOverall(status="not_started")
    for children in nested.values():
        for child in children:
            out.tokens += child.usage.total_tokens
            out.cost_usd += child.usage.cost_usd
            if _usage_cost_known(child.usage):
                out.cost_known = True
    first: dt.datetime | None = None
    last: dt.datetime | None = None
    for run in runs:
        out.run_count += 1
        out.tokens += run.usage.total_tokens
        out.cost_usd += run.usage.cost_usd
        if _usage_cost_known(run.usage):
            out.cost_known = True
        out.execution_duration_ms += _execution_duration(run)
        if run.status == "failed":
            out.failed_runs += 1
        created = _t(run.created_at)
        if created is not None and (first is None or created < first):
            first = created
        ended = _ended_at(run, now)
        if ended is not None and (last is None or ended > last):
            last = ended
    out.first_run_at = first
    out.last_run_at = last
    if first is not None and last is not None and last > first:
        out.cycle_duration_ms = int((last - first).total_seconds() * 1000)
    for lane in lanes:
        if lane.status == "succeeded":
            out.succeeded_lanes += 1
        elif lane.status in ("active", "waiting"):
            out.active_lanes += 1
    out.status = overall_requirement_status(issue, lanes)
    return out


def build_requirement_snapshot(
    issue: models.Issue,
    project: models.Project | None,
    runs: list[models.Run],
    tasks: list[models.Task],
    workflows: dict[str, models.WorkflowDefinition],
    now: dt.datetime | None = None,
) -> models.RequirementSnapshot:
    if now is None or _is_zero(now):
        now = utc_now()
    now = _t(now) or utc_now()
    runs = list(runs or [])
    tasks = list(tasks or [])
    workflows = workflows or {}
    top, nested = split_nested_runs(runs)
    lanes = build_requirement_lanes(
        issue, project, top, nested, tasks, workflows, now
    )
    overall = requirement_overall(issue, lanes, top, nested, now)
    return models.RequirementSnapshot(
        issue=issue,
        overall=overall,
        lanes=lanes,
        stages=requirement_lifecycle(issue, lanes),
        conversation=_requirement_conversation(issue, top),
    )


__all__ = [
    "MAX_NESTED_STAGE_DEPTH",
    "build_requirement_lanes",
    "build_requirement_snapshot",
    "lane_node_stages",
    "order_nodes_by_edges",
    "overall_requirement_status",
    "planned_node_stages",
    "requirement_lifecycle",
    "requirement_overall",
    "requirement_status_lanes",
    "split_nested_runs",
    "stages_wait_for_human",
]