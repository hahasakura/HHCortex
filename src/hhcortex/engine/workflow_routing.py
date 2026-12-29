"""Conditional workflow routing, joins and routing-role fingerprints."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import inspect
import json
from collections.abc import Callable
from typing import Any

from hhcortex.domain.models import (
    AgentDefinition,
    Artifact,
    ArtifactContract,
    RouteDecision,
    Run,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from hhcortex.domain.workflow import validate_workflow_runner_bindings as _unused_validate_runner  # noqa: F401
from hhcortex.gofmt import go_quote

MAX_SOP_NESTING = 6


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _go_slice(values: list[str]) -> str:
    return "[" + " ".join(str(v) for v in values or []) + "]"


def _raw_json_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            json.loads(value)
            return value
        except ValueError:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _decode_raw(value: Any) -> Any:
    """Decode a raw JSON message into a Python value."""
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8")
        return json.loads(text)
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _raw_is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (str, bytes, bytearray)):
        return len(value) == 0
    return False


def _normalize_number(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        f = float(value)
        if f.is_integer():
            return int(f)
        return f
    if isinstance(value, dict):
        return {k: _normalize_number(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_number(v) for v in value]
    return value


def json_equal(a: Any, b: Any) -> bool:
    try:
        left = json.dumps(
            _normalize_number(a), ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        right = json.dumps(
            _normalize_number(b), ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
    except (TypeError, ValueError):
        return False
    return left == right


def json_pointer(value: Any, pointer: str) -> tuple[Any, bool]:
    if pointer == "":
        return value, True
    if not pointer.startswith("/"):
        return None, False
    for part in pointer[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            if part not in value:
                return None, False
            value = value[part]
        elif isinstance(value, list):
            try:
                i = int(part)
            except ValueError:
                return None, False
            if i < 0 or i >= len(value):
                return None, False
            value = value[i]
        else:
            return None, False
    return value, True


def frozen_artifact_contract_sources(wf: WorkflowDefinition) -> dict[str, bool]:
    frozen: dict[str, bool] = {}
    for edge in wf.edges or []:
        if edge.condition is not None and edge.condition.type == "artifact":
            frozen[edge.source] = True
    return frozen


# ---------------------------------------------------------------------------
# Routing role fingerprints


def _fingerprint_payload(role: AgentDefinition) -> bytes:
    wire = role.to_wire()
    return json.dumps(
        wire, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")


def legacy_routing_role_fingerprint(role: AgentDefinition) -> str:
    copy_role = copy.copy(role)
    copy_role.version = 0
    copy_role.updated_at = dt.datetime(1, 1, 1, tzinfo=dt.UTC)
    try:
        payload = _fingerprint_payload(copy_role)
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(payload).hexdigest()


def routing_role_fingerprint(role: AgentDefinition) -> str:
    copy_role = copy.copy(role)
    copy_role.description = ""
    return legacy_routing_role_fingerprint(copy_role)


def matches_routing_role_fingerprint(role: AgentDefinition, expected: str) -> bool:
    return (
        routing_role_fingerprint(role) == expected
        or legacy_routing_role_fingerprint(role) == expected
    )


async def _workflow_agent(store: Any, wf: WorkflowDefinition, agent_id: str) -> Any:
    try:
        from .assets import workflow_agent

        return await workflow_agent(store, wf, agent_id)
    except Exception:
        if store is None:
            return None
        catalog = getattr(store, "catalog", store)
        try:
            return await catalog.agent(agent_id)
        except Exception:
            return None


async def capture_routing_role_fingerprints(
    store: Any, wf: WorkflowDefinition
) -> dict[str, str] | None:
    sources = frozen_artifact_contract_sources(wf)
    if not sources:
        return None
    fingerprints: dict[str, str] = {}
    for node in wf.nodes or []:
        if node.type != "agent" or not sources.get(node.id):
            continue
        role = await _workflow_agent(store, wf, node.agent_id)
        if role is not None:
            fingerprints[node.id] = routing_role_fingerprint(role)
    return fingerprints


def missing_routing_role_fingerprint(node_id: str) -> ValueError:
    return ValueError(
        f"节点「{node_id}」没有保存原路由角色的配置，无法安全重跑；请新建 Run"
    )


async def checked_routing_role(
    store: Any, wf: WorkflowDefinition, node: WorkflowNode, expected: str
) -> AgentDefinition:
    role = await _workflow_agent(store, wf, node.agent_id)
    if role is None or not matches_routing_role_fingerprint(role, expected):
        raise ValueError(
            f"节点「{node.id}」的路由角色配置已变更或不可用；请恢复原角色配置，或新建 Run"
        )
    return role


async def guard_routing_role_drift(store: Any, r: Run, node_id: str) -> None:
    wf = r.workflow_snapshot
    if not frozen_artifact_contract_sources(wf).get(node_id):
        return
    for node in wf.nodes or []:
        if node.id != node_id or node.type != "agent":
            continue
        expected = (wf.routing_role_fingerprints or {}).get(node_id, "")
        if expected != "":
            await checked_routing_role(store, wf, node, expected)
            return
        nr = (r.nodes or {}).get(node_id)
        if nr is not None and nr.attempt > 0:
            raise missing_routing_role_fingerprint(node_id)
        return


def mark_legacy_routing_replays(r: Run, reset: dict[str, bool]) -> None:
    wf = r.workflow_snapshot
    sources = frozen_artifact_contract_sources(wf)
    for node in wf.nodes or []:
        if (
            node.type == "agent"
            and reset.get(node.id)
            and sources.get(node.id)
            and (wf.routing_role_fingerprints or {}).get(node.id, "") == ""
        ):
            nr = (r.nodes or {}).get(node.id)
            if nr is not None and nr.attempt > 0:
                nr.legacy_routing_replay = True


# ---------------------------------------------------------------------------
# Route decisions


def route_labels(wf: WorkflowDefinition, node_id: str) -> list[str]:
    labels: set[str] = set()
    for edge in wf.edges or []:
        if (
            edge.source == node_id
            and edge.condition is not None
            and edge.condition.type == "route"
        ):
            for value in edge.condition.values or []:
                labels.add(value)
    return sorted(labels)


def missing_route_decision(wf: WorkflowDefinition, run: Run) -> str:
    for edge in wf.edges or []:
        if edge.condition is None:
            continue
        node = (run.nodes or {}).get(edge.source)
        if node is not None and node.status == "succeeded" and node.route_decision is None:
            return edge.source
    return ""


def missing_route_decision_message(node_id: str) -> str:
    return f"节点「{node_id}」已成功但缺少路由决策，请从该节点重新运行"


def route_edge_key(edge: WorkflowEdge, index: int) -> str:
    if edge.id:
        return "id:" + edge.id
    return "index:" + str(index)


def route_edge_selected(decision: RouteDecision, edge: WorkflowEdge, index: int) -> bool:
    if decision.edge_key_version == 0:
        return bool((decision.selected_edges or {}).get(str(index)))
    return bool((decision.selected_edges or {}).get(route_edge_key(edge, index)))


def routing_artifacts_for_node(run: Run, node_id: str) -> list[Artifact]:
    nr = (run.nodes or {}).get(node_id)
    if nr is None:
        return []
    artifacts: list[Artifact] = []
    for artifact in run.artifacts or []:
        if artifact.node_id == node_id and artifact.attempt == nr.attempt:
            artifacts.append(artifact)
    return artifacts


def routing_artifact_names(wf: WorkflowDefinition, node_id: str) -> dict[str, bool]:
    names: dict[str, bool] = {}
    for edge in wf.edges or []:
        if (
            edge.source == node_id
            and edge.condition is not None
            and edge.condition.type == "artifact"
        ):
            names[edge.condition.artifact] = True
    return names


class _ArtifactTransferError(Exception):
    """Error raised when an artifact transfer fails."""


def _read_workspace_output_bytes(data: Any) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if hasattr(data, "read"):
        return data.read()
    if isinstance(data, str):
        return data.encode("utf-8")
    return bytes(data)


async def _open_artifact_blob(repo: Any, run_id: str, blob_id: str) -> tuple[Any, bytes]:
    runs = getattr(repo, "runs", repo)
    open_blob = getattr(runs, "open_artifact_blob", None)
    if callable(open_blob):
        engine = getattr(runs, "engine", None)
        if engine is not None:
            async with engine.connect() as conn:
                return await open_blob(conn, run_id, blob_id)
        return await open_blob(run_id, blob_id)
    open_content = getattr(runs, "open_artifact_content", None)
    if callable(open_content):
        blob_or_art, body = await open_content(run_id, blob_id)
        return blob_or_art, body
    raise LookupError("artifact blob not found")


async def decide_node_route(
    engine: Any,
    ctx: Any,
    run_id: str,
    wf: WorkflowDefinition,
    node: WorkflowNode,
    route: list[str] | None,
    artifacts: list[Artifact] | None,
) -> RouteDecision | None:
    refs = routing_artifact_names(wf, node.id)
    if not refs:
        return decide_route(wf, node, route, None)
    routing_artifacts: list[Artifact] = []
    for artifact in artifacts or []:
        if not refs.get(artifact.name):
            continue
        if artifact.blob_id and artifact.content == "":
            try:
                _blob, body = await _open_artifact_blob(engine.repo, run_id, artifact.blob_id)
                content = await _read_body(body)
            except Exception as err:
                raise _ArtifactTransferError(
                    f"产物交接失败：读取路由产物 {artifact.name}: {err}"
                ) from err
            artifact.content = content.decode("utf-8", errors="replace")
        routing_artifacts.append(artifact)
    return decide_route(wf, node, route, routing_artifacts)


async def _read_body(body: Any) -> bytes:
    if inspect.isawaitable(body):
        body = await body
    if hasattr(body, "read"):
        data = body.read()
        if inspect.isawaitable(data):
            data = await data
        body = data
    try:
        close = getattr(body, "close", None)
    except Exception:
        close = None
    if callable(close):
        try:
            close()
        except Exception:
            pass
    return _read_workspace_output_bytes(body)


def decide_route(
    wf: WorkflowDefinition,
    node: WorkflowNode,
    route: list[str] | None,
    artifacts: list[Artifact] | None,
) -> RouteDecision | None:
    route_values = list(route or [])
    labels = route_labels(wf, node.id)
    allowed = set(labels)
    for value in route_values:
        if labels and value not in allowed:
            raise ValueError(
                f"节点 {node.id} 路由值无效：可选值 {_go_slice(labels)}，实际提交 {_go_slice(route_values)}"
            )
    decision = RouteDecision(values=list(route_values), selected_edges={}, edge_key_version=1)
    has_conditions = False
    matched = False
    for i, edge in enumerate(wf.edges or []):
        if edge.source != node.id or edge.condition is None:
            continue
        has_conditions = True
        condition = edge.condition
        selected = False
        if condition.type == "route":
            for value in route_values:
                for option in condition.values or []:
                    if value == option:
                        selected = True
        elif condition.type == "artifact":
            for artifact in artifacts or []:
                if artifact.name != condition.artifact:
                    continue
                try:
                    value = json.loads(artifact.content or "")
                except ValueError as err:
                    raise ValueError(f"产物 {condition.artifact} 不是有效 JSON: {err}") from err
                value, found = json_pointer(value, condition.pointer)
                try:
                    expected = _decode_raw(condition.equals)
                except (TypeError, ValueError) as err:
                    raise ValueError(f"条件值无效: {err}") from err
                if found and json_equal(value, expected):
                    selected = True
        else:
            raise ValueError(f"不支持的条件类型 {go_quote(condition.type or '')}")
        decision.selected_edges[route_edge_key(edge, i)] = selected
        matched = matched or selected
    if not has_conditions:
        return None
    if not matched and node.default_target:
        for i, edge in enumerate(wf.edges or []):
            if edge.source == node.id and edge.target == node.default_target:
                decision.selected_edges[route_edge_key(edge, i)] = True
                matched = True
    if not matched:
        raise ValueError(
            f"节点 {node.id} 没有匹配的条件且没有默认分支；可选路由 {_go_slice(labels)}，"
            f"实际提交 {_go_slice(route_values)}"
        )
    return decision


# ---------------------------------------------------------------------------
# Readiness and validation


def node_readiness(
    wf: WorkflowDefinition, run: Run, node: WorkflowNode
) -> tuple[bool, bool, str]:
    incoming = 0
    selected = 0
    skipped = 0
    reasons: list[str] = []
    for i, edge in enumerate(wf.edges or []):
        if edge.target != node.id:
            continue
        incoming += 1
        up = (run.nodes or {}).get(edge.source)
        if up is None:
            return False, False, ""
        if up.status == "skipped":
            skipped += 1
            reason = edge.source + " 已跳过"
            if up.skip_reason:
                reason += "（" + up.skip_reason + "）"
            reasons.append(reason)
        elif up.status == "succeeded":
            conditional = edge.condition is not None
            for source in wf.nodes or []:
                if source.id == edge.source and source.default_target == edge.target:
                    conditional = True
                    break
            if conditional:
                if up.route_decision is None:
                    return False, False, ""
                if not route_edge_selected(up.route_decision, edge, i):
                    skipped += 1
                    if edge.condition is not None and edge.condition.type == "artifact":
                        reasons.append(
                            f"{edge.source} 的产物 {edge.condition.artifact} 字段 {edge.condition.pointer} "
                            f"未匹配条件 {_raw_json_text(edge.condition.equals)}"
                        )
                    elif edge.condition is None:
                        reasons.append(f"{edge.source} 已命中其他条件，未选择默认分支")
                    else:
                        reasons.append(
                            f"{edge.source} 路由 {_go_slice(up.route_decision.values)} 未选择此分支"
                        )
                    continue
            selected += 1
        else:
            return False, False, ""
    if incoming == 0:
        return True, False, ""
    if node.join_rule == "none_failed_min_one_success" and selected > 0:
        return True, False, ""
    if skipped == 0:
        return True, False, ""
    return False, True, "；".join(reasons)


def validate_join_rule(node: WorkflowNode) -> None:
    if node.join_rule not in ("", "all_success", "none_failed_min_one_success"):
        raise ValueError(
            f"node {node.id} has invalid joinRule {go_quote(node.join_rule or '')}"
        )


def merge_artifact_contracts(
    agent_contracts: list[ArtifactContract] | None,
    node_contracts: list[ArtifactContract] | None,
) -> list[ArtifactContract]:
    merged: list[ArtifactContract] = []
    index: dict[str, int] = {}
    for contract in list(agent_contracts or []) + list(node_contracts or []):
        key = (contract.name or "").strip()
        if not key:
            key = (contract.path or "").strip()
        if key in index:
            merged[index[key]] = contract
            continue
        index[key] = len(merged)
        merged.append(contract)
    return merged


def validate_routing(wf: WorkflowDefinition) -> None:
    validate_routing_with_artifacts(wf, None)


def validate_routing_with_artifacts(
    wf: WorkflowDefinition,
    resolve: Callable[[WorkflowDefinition, WorkflowNode], list[ArtifactContract]] | None,
) -> None:
    nodes: dict[str, WorkflowNode] = {}
    for node in wf.nodes or []:
        nodes[node.id] = node
        validate_join_rule(node)
    routing_sources: dict[str, bool] = {}
    for edge in wf.edges or []:
        if edge.condition is not None:
            routing_sources[edge.source] = True
    edge_ids: dict[str, dict[str, bool]] = {}
    for edge in wf.edges or []:
        if not routing_sources.get(edge.source) or edge.id == "":
            continue
        bucket = edge_ids.setdefault(edge.source, {})
        if bucket.get(edge.id):
            raise ValueError(
                f"node {edge.source} has duplicate routing edge id {go_quote(edge.id)}"
            )
        bucket[edge.id] = True
    labels: dict[str, dict[str, bool]] = {}
    conditions: dict[str, bool] = {}
    defaults: dict[str, bool] = {}
    for edge in wf.edges or []:
        source = nodes.get(edge.source) or WorkflowNode()
        if source.default_target and source.default_target == edge.target:
            if edge.condition is not None:
                raise ValueError(f"default edge {edge.id} must be unconditional")
            defaults[edge.source] = True
        if edge.condition is None:
            continue
        if edge.when and edge.when != "success":
            raise ValueError(f"edge {edge.id} condition requires success")
        conditions[edge.source] = True
        if source.type not in ("agent", "script", "command"):
            raise ValueError(f"node {source.id} cannot evaluate conditional edges")
        c = edge.condition
        if c.type == "route":
            if source.type not in ("agent", "script", "command"):
                raise ValueError(f"node {source.id} cannot produce route labels")
            if source.type != "agent" and source.execution_scope == "repositories":
                raise ValueError(
                    f"node {source.id} route is ambiguous for repository-scoped scripts"
                )
            if not c.values:
                raise ValueError(f"edge {edge.id} has no route labels")
            bucket = labels.setdefault(edge.source, {})
            for label in c.values:
                if (label or "").strip() == "" or bucket.get(label):
                    raise ValueError(
                        f"node {edge.source} has empty or duplicate route label {go_quote(label)}"
                    )
                bucket[label] = True
        elif c.type == "artifact":
            contracts = list(source.artifact_outputs or [])
            if resolve is not None:
                contracts = list(resolve(wf, source) or [])
            found = any(contract.name == c.artifact for contract in contracts)
            if not found:
                available = sorted(
                    {
                        (contract.name or "").strip()
                        for contract in contracts
                        if (contract.name or "").strip() != ""
                    }
                )
                if not available:
                    raise ValueError(
                        f"edge {edge.id} references undeclared artifact {go_quote(c.artifact or '')} "
                        f"(node {source.id} declares no artifacts)"
                    )
                raise ValueError(
                    f"edge {edge.id} references undeclared artifact {go_quote(c.artifact or '')} "
                    f"(node {source.id} declares: {', '.join(available)})"
                )
            if source.execution_scope == "repositories":
                raise ValueError(
                    f"edge {edge.id} artifact condition is ambiguous for repository-scoped outputs"
                )
            if c.pointer and not c.pointer.startswith("/"):
                raise ValueError(f"edge {edge.id} has invalid JSON pointer")
            if _raw_is_empty(c.equals):
                raise ValueError(f"edge {edge.id} has invalid comparison value")
            try:
                v = _decode_raw(c.equals)
            except (TypeError, ValueError) as err:
                raise ValueError(f"edge {edge.id} has invalid comparison value") from err
            if isinstance(c.equals, (bytes, bytearray)) and v is None:
                raise ValueError(f"edge {edge.id} has invalid comparison value")
            if not (
                v is None or isinstance(v, (bool, int, float, str))
            ):
                raise ValueError(f"edge {edge.id} comparison must be a JSON scalar")
        else:
            raise ValueError(
                f"edge {edge.id} has invalid condition type {go_quote(c.type or '')}"
            )
    for node in wf.nodes or []:
        if node.default_target and (
            not defaults.get(node.id) or not conditions.get(node.id)
        ):
            raise ValueError(f"node {node.id} has invalid defaultTarget")


def workflow_routing_warnings(wf: WorkflowDefinition) -> list[str]:
    adj: dict[str, list[str]] = {}
    incoming: dict[str, int] = {}
    for edge in wf.edges or []:
        adj.setdefault(edge.source, []).append(edge.target)
        incoming[edge.target] = incoming.get(edge.target, 0) + 1
    branched: dict[str, bool] = {}

    def walk(node_id: str) -> None:
        if branched.get(node_id):
            return
        branched[node_id] = True
        for nxt in adj.get(node_id, []):
            walk(nxt)

    by_id = nodes_by_id(wf)
    for edge in wf.edges or []:
        source = by_id.get(edge.source) or WorkflowNode()
        if edge.condition is not None or (
            source.default_target and source.default_target == edge.target
        ):
            walk(edge.target)
    warnings: list[str] = []
    for node in wf.nodes or []:
        if (
            branched.get(node.id)
            and incoming.get(node.id, 0) > 1
            and node.join_rule in ("", "all_success")
        ):
            warnings.append(
                f"节点 {node.id} 是条件分支的汇合点，all_success 会在上游跳过时跳过此节点"
            )
    return warnings


def nodes_by_id(wf: WorkflowDefinition) -> dict[str, WorkflowNode]:
    return {node.id: node for node in wf.nodes or []}


def validate_workflow_routing(wf: WorkflowDefinition) -> None:
    validate_routing(wf)


async def validate_workflow_routing_with_store(store: Any, wf: WorkflowDefinition) -> None:
    resolved: dict[tuple[str, str], list[ArtifactContract]] = {}

    async def _resolve_for(node: WorkflowNode) -> list[ArtifactContract]:
        contracts = list(node.artifact_outputs or [])
        if node.type == "agent":
            role = await _workflow_agent(store, wf, node.agent_id)
            if role is not None:
                contracts = merge_artifact_contracts(
                    role.artifact_outputs, node.artifact_outputs
                )
        return contracts

    # Resolve every agent node referenced by artifact conditions first, then run
    # the synchronous validator with a cache lookup.
    for edge in wf.edges or []:
        if edge.condition is None or edge.condition.type != "artifact":
            continue
        source = nodes_by_id(wf).get(edge.source)
        if source is None:
            continue
        key = (wf.id, source.id)
        if key not in resolved:
            resolved[key] = await _resolve_for(source)

    def resolve(current_wf: WorkflowDefinition, node: WorkflowNode) -> list[ArtifactContract]:
        return resolved.get((current_wf.id, node.id), list(node.artifact_outputs or []))

    validate_routing_with_artifacts(wf, resolve)


def normalize_workflow_routing_edge_ids(wf: WorkflowDefinition | None) -> None:
    if wf is None:
        return
    used: dict[str, bool] = {}
    for edge in wf.edges or []:
        if edge.id:
            used[edge.source + "\x00" + edge.id] = True
    counts: dict[str, int] = {}
    for i, edge in enumerate(wf.edges or []):
        key = edge.source + "\x00" + edge.id
        if edge.id and counts.get(key, 0) == 0:
            counts[key] = 1
            continue
        base = "edge-" + edge.source + "-" + str(i + 1)
        candidate = base
        n = 2
        while used.get(edge.source + "\x00" + candidate):
            candidate = base + "-" + str(n)
            n += 1
        edge.id = candidate
        used[edge.source + "\x00" + candidate] = True
        counts[edge.source + "\x00" + candidate] = 1


def propagate_skipped(wf: WorkflowDefinition, run: Run) -> bool:
    changed = False
    while True:
        one_pass = False
        for node in wf.nodes or []:
            nr = (run.nodes or {}).get(node.id)
            if nr is None or nr.status != "pending":
                continue
            _ready, skip, reason = node_readiness(wf, run, node)
            if not skip:
                continue
            nr.status = "skipped"
            nr.skip_reason = reason
            nr.finished_at = _utcnow()
            one_pass = True
            changed = True
        if not one_pass:
            break
    return changed


__all__ = [
    "MAX_SOP_NESTING",
    "capture_routing_role_fingerprints",
    "checked_routing_role",
    "decide_node_route",
    "decide_route",
    "frozen_artifact_contract_sources",
    "guard_routing_role_drift",
    "json_equal",
    "json_pointer",
    "legacy_routing_role_fingerprint",
    "mark_legacy_routing_replays",
    "matches_routing_role_fingerprint",
    "merge_artifact_contracts",
    "missing_route_decision",
    "missing_route_decision_message",
    "missing_routing_role_fingerprint",
    "node_readiness",
    "nodes_by_id",
    "normalize_workflow_routing_edge_ids",
    "propagate_skipped",
    "route_edge_key",
    "route_edge_selected",
    "route_labels",
    "routing_artifact_names",
    "routing_artifacts_for_node",
    "routing_role_fingerprint",
    "validate_join_rule",
    "validate_routing",
    "validate_routing_with_artifacts",
    "validate_workflow_routing",
    "validate_workflow_routing_with_store",
    "workflow_routing_warnings",
]