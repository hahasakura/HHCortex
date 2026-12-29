from __future__ import annotations

import posixpath
from typing import Any

from hhcortex import repo as repo_pkg
from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import Run, WorkflowDefinition, WorkflowNode

from .workflow_routing import node_readiness, validate_join_rule

DEFAULT_SANDBOX_PROFILE_ID = getattr(repo_pkg, "DEFAULT_SANDBOX_PROFILE_ID", "generic-docker")


def _default_sandbox_profile_id() -> str:
    try:
        from hhcortex.repo.catalog import DEFAULT_SANDBOX_PROFILE_ID as value

        return value
    except Exception:
        return "generic-docker"


def ready_nodes(wf: WorkflowDefinition, r: Run) -> list[WorkflowNode]:
    out: list[WorkflowNode] = []
    for n in wf.nodes or []:
        nr = (r.nodes or {}).get(n.id)
        if nr is None or nr.status != "pending":
            continue
        ready, _skip, _reason = node_readiness(wf, r, n)
        if ready:
            out.append(n)
    return out


async def latest_workflow_definition(store: Any, workflow_id: str) -> WorkflowDefinition | None:
    if store is None or (workflow_id or "").strip() == "":
        return None
    catalog = getattr(store, "catalog", store)
    return await catalog.workflow(workflow_id)


def workflow_for_run(store: Any, run: Run) -> WorkflowDefinition:
    if run.workflow_snapshot is not None and run.workflow_snapshot.id != "":
        return default_workflow_sandbox_profile(run.workflow_snapshot)
    if store is not None:
        cached = getattr(store, "workflow", None)
        if callable(cached):
            try:
                found = cached(run.workflow_id)
            except Exception:
                found = None
            if found is not None:
                return default_workflow_sandbox_profile(found)
    return default_workflow_sandbox_profile(WorkflowDefinition())


def default_workflow_sandbox_profile(wf: WorkflowDefinition) -> WorkflowDefinition:
    if (wf.sandbox_profile_id or "").strip() == "":
        wf.sandbox_profile_id = _default_sandbox_profile_id()
    return wf


def ancestors(wf: WorkflowDefinition, start: str) -> set[str]:
    incoming: dict[str, list[str]] = {}
    for edge in wf.edges or []:
        incoming.setdefault(edge.target, []).append(edge.source)
    out: set[str] = set()

    def walk(node_id: str) -> None:
        for src in incoming.get(node_id, []):
            if src not in out:
                out.add(src)
                walk(src)

    walk(start)
    return out


def descendants(wf: WorkflowDefinition, start: str) -> set[str]:
    out: set[str] = set()
    changed = True
    while changed:
        changed = False
        for edge in wf.edges or []:
            if edge.source == start or edge.source in out:
                if edge.target not in out:
                    out.add(edge.target)
                    changed = True
    return out


def replay_upstream_succeeded(run: Run, node_id: str) -> bool:
    return workflow_upstream_succeeded(run.workflow_snapshot, run, node_id)


def workflow_upstream_succeeded(wf: WorkflowDefinition, run: Run, node_id: str) -> bool:
    for n in wf.nodes or []:
        if n.id == node_id:
            ready, _skip, _reason = node_readiness(wf, run, n)
            if not ready:
                return False
            break
    seen = {node_id}
    queue = [node_id]
    while queue:
        target = queue.pop(0)
        for edge in wf.edges or []:
            if edge.target != target or edge.source in seen:
                continue
            upstream = (run.nodes or {}).get(edge.source)
            if upstream is None or upstream.status not in ("succeeded", "skipped"):
                return False
            seen.add(edge.source)
            queue.append(edge.source)
    return True


def all_succeeded(wf: WorkflowDefinition, r: Run) -> bool:
    successful_sink = False
    has_outgoing: set[str] = set()
    for edge in wf.edges or []:
        has_outgoing.add(edge.source)
    for definition in wf.nodes or []:
        n = (r.nodes or {}).get(definition.id)
        if n is None or n.status not in ("succeeded", "skipped"):
            return False
        if n.status == "succeeded" and definition.id not in has_outgoing:
            successful_sink = True
    return len(wf.nodes or []) == 0 or successful_sink


def all_routing_finished(wf: WorkflowDefinition, r: Run) -> bool:
    if not (wf.nodes or []):
        return False
    for node in wf.nodes:
        nr = (r.nodes or {}).get(node.id)
        if nr is None or nr.status not in ("succeeded", "skipped"):
            return False
    return True


def first_node_with_status(
    wf: WorkflowDefinition, r: Run, status: str
) -> tuple[WorkflowNode | None, bool]:
    for definition in wf.nodes or []:
        n = (r.nodes or {}).get(definition.id)
        if n is not None and n.status == status:
            return definition, True
    return None, False


def has_waiting(wf: WorkflowDefinition, r: Run) -> bool:
    _node, ok = first_node_with_status(wf, r, "waiting_approval")
    return ok


def cancelled_node(wf: WorkflowDefinition, r: Run) -> tuple[WorkflowNode | None, bool]:
    return first_node_with_status(wf, r, "cancelled")


def has_failed(wf: WorkflowDefinition, r: Run) -> bool:
    _node, ok = first_node_with_status(wf, r, "failed")
    return ok


def validate(wf: WorkflowDefinition) -> None:
    validate_with_store_sync(wf)


def validate_with_store_sync(wf: WorkflowDefinition) -> None:
    _validate_common(wf)
    try:
        from .workflow_routing import validate_routing
    except Exception:
        validate_routing = None  # type: ignore[assignment]
    if validate_routing is not None:
        validate_routing(wf)


async def validate_with_store(st: Any, wf: WorkflowDefinition) -> None:
    _validate_common(wf)
    from .workflow_routing import validate_workflow_routing_with_store

    await validate_workflow_routing_with_store(st, wf)


def _validate_common(wf: WorkflowDefinition) -> None:
    from hhcortex.domain.knowledge_ref import validate_workflow_knowledge
    from hhcortex.domain.workflow import (
        validate_workflow_dag,
        validate_workflow_preparation,
    )

    validate_workflow_knowledge(wf)
    validate_workflow_preparation(wf)
    if (wf.sandbox_profile_id or "").strip() == "":
        raise ValueError("workflow sandbox profile is required")
    validate_workflow_dag(wf)
    ids: set[str] = set()
    for n in wf.nodes or []:
        ids.add(n.id)
        validate_node(wf.id, n)
    for n in wf.nodes or []:
        if n.reject_to and n.reject_to not in ids:
            raise ValueError(f"node {n.id} reject target not found")
        if n.on_failure == "reject" and not n.reject_to:
            raise ValueError(f"node {n.id} reject target is required")


def _go_clean(path: str) -> str:
    value = (path or "").replace("\\", "/")
    return posixpath.normpath(value)


def validate_node(workflow_id: str, n: WorkflowNode) -> None:
    if n.type in ("agent", "approval"):
        pass
    elif n.type == "sop":
        if (n.sop_workflow_id or "").strip() == "":
            raise ValueError(f"node {n.id} sopWorkflowId is required")
        if (n.sop_workflow_id or "").strip() == (workflow_id or "").strip():
            raise ValueError(f"node {n.id} cannot reference its own workflow")
    elif n.type in ("script", "command"):
        language = n.script_language
        script = n.script
        if n.type == "command":
            language, script = "shell", n.command
        if not language:
            language = "shell"
        if language not in ("shell", "python"):
            raise ValueError(f"node {n.id} has invalid scriptLanguage {language!r}")
        if (script or "").strip() == "":
            raise ValueError(f"node {n.id} script is required")
    else:
        raise ValueError(f"node {n.id} has invalid type {n.type!r}")
    if n.on_failure not in ("", "fail", "reject", "human", "loop"):
        raise ValueError(f"node {n.id} has invalid onFailure {n.on_failure!r}")
    scope = (n.execution_scope or "").strip()
    if scope not in (
        "",
        getattr(domain_constants, "ExecutionScopeRun", "run"),
        getattr(domain_constants, "ExecutionScopeRepositories", "repositories"),
    ):
        raise ValueError(f"node {n.id} has invalid executionScope {scope!r}")
    if n.retry_strategy not in ("", "targeted_fix", "full_redo"):
        raise ValueError(f"node {n.id} has invalid retryStrategy {n.retry_strategy!r}")
    validate_join_rule(n)
    artifact_names: set[str] = set()
    for contract in n.artifact_outputs or []:
        clean = _go_clean(contract.path)
        if (
            contract.name == ""
            or clean == "."
            or clean.startswith("/")
            or clean.startswith("..")
        ):
            raise ValueError(f"node {n.id} has invalid artifact contract {contract.name!r}")
        if contract.name in artifact_names:
            raise ValueError(f"node {n.id} has duplicate artifact {contract.name}")
        artifact_names.add(contract.name)


class WorkflowGraphMixin:
    """Engine methods for workflow graphs."""


__all__ = [
    "WorkflowGraphMixin",
    "all_routing_finished",
    "all_succeeded",
    "ancestors",
    "cancelled_node",
    "default_workflow_sandbox_profile",
    "descendants",
    "first_node_with_status",
    "has_failed",
    "has_waiting",
    "latest_workflow_definition",
    "ready_nodes",
    "replay_upstream_succeeded",
    "validate",
    "validate_node",
    "validate_with_store",
    "workflow_for_run",
    "workflow_upstream_succeeded",
]