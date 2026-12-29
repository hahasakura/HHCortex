"""Apply run-eval recommendations to workflow and agent definitions."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from hhcortex.domain import models
from hhcortex.domain.run_eval import normalize_run_eval_action
from hhcortex.gofmt import go_quote

from ._errors import RunevalError

_INT_PREFIX = re.compile(r"^[+-]?\d+")


def _go_sprint(value: Any) -> str:
    if value is None:
        return "<nil>"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value == int(value):
            return str(int(value))
        return repr(value)
    return str(value)


def apply_recommendation(
    rec: models.RunEvalRecommendation,
    workflow: models.WorkflowDefinition | None,
    agent: models.AgentDefinition | None,
) -> None:
    action = normalize_run_eval_action(rec.target, rec.action)
    if action == "workflow.update_node":
        if workflow is None:
            raise RunevalError("workflow is required")
        update_workflow_node(workflow, rec)
        return
    if action == "agent.upsert_gate":
        if agent is None:
            raise RunevalError("agent is required")
        upsert_agent_gate(agent, rec, False)
        return
    if action == "agent.remove_gate":
        if agent is None:
            raise RunevalError("agent is required")
        upsert_agent_gate(agent, rec, True)
        return
    if action in ("agent.append_instructions", "agent.append_task_prompt"):
        # append_instructions predates the merged role prompt; both land there.
        if agent is None:
            raise RunevalError("agent is required")
        agent.prompt = append_agent_text(agent.prompt, rec)
        return
    raise RunevalError(f"unsupported recommendation action {go_quote(action)}")


def recommendation_text(rec: models.RunEvalRecommendation) -> str:
    text = (rec.text or "").strip()
    if text != "":
        return text
    if not rec.set:
        return ""
    for key in ("text", "instructionsDelta"):
        value, ok = string_from(rec.set, key)
        if ok:
            return value
    return ""


def append_agent_text(dst: str, rec: models.RunEvalRecommendation) -> str:
    text = recommendation_text(rec)
    if text == "":
        raise RunevalError("append text is empty")
    if text in (dst or ""):
        return dst
    if (dst or "").strip() == "":
        return text
    return (dst or "").strip() + "\n\n" + text


def update_workflow_node(
    workflow: models.WorkflowDefinition, rec: models.RunEvalRecommendation
) -> None:
    node, index, ok = find_node(workflow, rec.node_id)
    if not ok:
        raise RunevalError(f"node {go_quote(rec.node_id)} not found")
    if rec.set is None:
        raise RunevalError("update_node requires set")
    node = replace(node)
    value, ok = int_from(rec.set, "maxAttempts")
    if ok:
        if value < 1:
            raise RunevalError("maxAttempts must be >= 1")
        node.max_attempts = value
    value, ok = int_from(rec.set, "maxReworks")
    if ok:
        if value < 0:
            raise RunevalError("maxReworks must be >= 0")
        node.max_reworks = value
    text, ok = string_from(rec.set, "onFailure")
    if ok:
        if not allowed_node_failure(text):
            raise RunevalError(f"unsupported onFailure {go_quote(text)}")
        node.on_failure = text
    text, ok = string_from(rec.set, "retryStrategy")
    if ok:
        if not allowed_retry(text):
            raise RunevalError(f"unsupported retryStrategy {go_quote(text)}")
        node.retry_strategy = text
    workflow.nodes[index] = node


def upsert_agent_gate(
    agent: models.AgentDefinition, rec: models.RunEvalRecommendation, remove: bool
) -> None:
    gates = apply_gate_list(agent.verification or [], rec, remove)
    agent.verification = gates


def apply_gate_list(
    gates: list[models.VerificationGate] | None,
    rec: models.RunEvalRecommendation,
    remove: bool,
) -> list[models.VerificationGate]:
    gate_id = recommendation_gate_id(rec)
    if gate_id == "":
        raise RunevalError("gate id is required")
    if remove:
        return remove_gate(gates or [], gate_id)
    return upsert_gate(gates, gate_id, rec)


def recommendation_gate_id(rec: models.RunEvalRecommendation) -> str:
    gate_id = ""
    if rec.set:
        gate_id, _ = string_from(rec.set, "gateId")
    if rec.gate is not None and (rec.gate.id or "").strip() != "":
        gate_id = (rec.gate.id or "").strip()
    return gate_id


def remove_gate(
    gates: list[models.VerificationGate], gate_id: str
) -> list[models.VerificationGate]:
    found = False
    out: list[models.VerificationGate] = []
    for gate in gates:
        if gate.id == gate_id:
            found = True
            continue
        out.append(gate)
    if not found:
        raise RunevalError(f"gate {go_quote(gate_id)} not found")
    return out


def upsert_gate(
    gates: list[models.VerificationGate] | None,
    gate_id: str,
    rec: models.RunEvalRecommendation,
) -> list[models.VerificationGate]:
    gate = models.VerificationGate(id=gate_id, mode="command", required=True)
    if rec.gate is not None:
        gate = replace(rec.gate, id=gate_id)
    if gate.mode == "":
        gate.mode = "command"
    if gate.on_failure != "" and not allowed_gate_failure(gate.on_failure):
        raise RunevalError(f"unsupported gate onFailure {go_quote(gate.on_failure)}")
    if gates is None:
        gates = []
    for i, existing in enumerate(gates):
        if existing.id == gate_id:
            gates[i] = gate
            return gates
    return [*gates, gate]


def find_node(
    workflow: models.WorkflowDefinition, node_id: str
) -> tuple[models.WorkflowNode, int, bool]:
    want = (node_id or "").strip()
    for i, node in enumerate(workflow.nodes):
        if node.id == want:
            return node, i, True
    return models.WorkflowNode(), -1, False


def int_from(set_map: dict[str, Any] | None, key: str) -> tuple[int, bool]:
    if not set_map or key not in set_map:
        return 0, False
    raw = set_map[key]
    if isinstance(raw, bool):
        return 0, False
    if isinstance(raw, int):
        return raw, True
    if isinstance(raw, float):
        return int(raw), True
    if isinstance(raw, str):
        match = _INT_PREFIX.match(raw.strip())
        if match:
            return int(match.group(0)), True
    return 0, False


def string_from(set_map: dict[str, Any] | None, key: str) -> tuple[str, bool]:
    if not set_map or key not in set_map:
        return "", False
    value = _go_sprint(set_map[key]).strip()
    if value == "" or value == "<nil>":
        return "", False
    return value, True


def allowed_node_failure(value: str) -> bool:
    return value == "fail" or value == "reject"


def allowed_gate_failure(value: str) -> bool:
    return value in ("loop", "reject", "fail", "human")


def allowed_retry(value: str) -> bool:
    return value in ("targeted_fix", "full_redo", "")


def clone_id(base: str, project_id: str) -> str:
    base = (base or "").strip()
    project_id = (project_id or "").strip()
    if project_id == "":
        return base + "-copy"
    return base + "-" + project_id


CloneID = clone_id
ApplyRecommendation = apply_recommendation
recommendationText = recommendation_text
appendAgentText = append_agent_text
updateWorkflowNode = update_workflow_node
upsertAgentGate = upsert_agent_gate
applyGateList = apply_gate_list
recommendationGateID = recommendation_gate_id
removeGate = remove_gate
upsertGate = upsert_gate
findNode = find_node
intFrom = int_from
stringFrom = string_from
allowedNodeFailure = allowed_node_failure
allowedGateFailure = allowed_gate_failure
allowedRetry = allowed_retry