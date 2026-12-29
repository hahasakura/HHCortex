"""Runeval recommendation application and gate tests."""

from __future__ import annotations

import pytest

from hhcortex.domain import models
from hhcortex.runeval import (
    RunevalError,
    append_agent_text,
    apply_gate_list,
    apply_recommendation,
    recommendation_gate_id,
    remove_gate,
    upsert_gate,
)


def test_recommendation_gate_id_prefers_gate_id():
    cases = [
        ("empty", models.RunEvalRecommendation(), ""),
        (
            "set only",
            models.RunEvalRecommendation(set={"gateId": " g1 "}),
            "g1",
        ),
        (
            "gate wins",
            models.RunEvalRecommendation(
                set={"gateId": "g1"},
                gate=models.VerificationGate(id=" g2 "),
            ),
            "g2",
        ),
        (
            "blank gate falls back",
            models.RunEvalRecommendation(
                set={"gateId": "g1"},
                gate=models.VerificationGate(id="  "),
            ),
            "g1",
        ),
    ]
    for name, rec, want in cases:
        assert recommendation_gate_id(rec) == want, name


def test_remove_gate():
    gates = [
        models.VerificationGate(id="a"),
        models.VerificationGate(id="b"),
        models.VerificationGate(id="c"),
    ]
    out = remove_gate(gates, "b")
    assert len(out) == 2
    assert out[0].id == "a"
    assert out[1].id == "c"
    orig = [models.VerificationGate(id="a")]
    with pytest.raises(RunevalError) as exc_info:
        remove_gate(orig, "missing")
    assert str(exc_info.value) == 'gate "missing" not found'
    assert len(orig) == 1


def test_upsert_gate():
    out = upsert_gate(None, "new", models.RunEvalRecommendation())
    assert len(out) == 1
    assert out[0].id == "new"
    assert out[0].mode == "command"
    assert out[0].required
    gates = [
        models.VerificationGate(id="x", name="old"),
        models.VerificationGate(id="y"),
    ]
    out = upsert_gate(
        gates,
        "x",
        models.RunEvalRecommendation(
            gate=models.VerificationGate(
                id="ignored", name="new", on_failure="loop"
            )
        ),
    )
    assert len(out) == 2
    assert out[0].id == "x"
    assert out[0].name == "new"
    assert out[0].mode == "command"
    assert not out[0].required
    with pytest.raises(RunevalError) as exc_info:
        upsert_gate(
            None,
            "z",
            models.RunEvalRecommendation(
                gate=models.VerificationGate(on_failure="bad")
            ),
        )
    assert str(exc_info.value) == 'unsupported gate onFailure "bad"'


def test_apply_gate_list_requires_id():
    for remove in (False, True):
        with pytest.raises(RunevalError) as exc_info:
            apply_gate_list(None, models.RunEvalRecommendation(), remove)
        assert str(exc_info.value) == "gate id is required"


def test_apply_recommendation_branches():
    wf = models.WorkflowDefinition(
        nodes=[models.WorkflowNode(id="n", max_attempts=1)]
    )
    cases = [
        (
            "missing workflow",
            models.RunEvalRecommendation(target="workflow", action="update_node"),
            None,
            None,
        ),
        (
            "missing node",
            models.RunEvalRecommendation(
                target="workflow",
                action="update_node",
                node_id="x",
                set={},
            ),
            wf,
            None,
        ),
        (
            "missing set",
            models.RunEvalRecommendation(
                target="workflow", action="update_node", node_id="n", set=None
            ),
            wf,
            None,
        ),
        (
            "bad attempts",
            models.RunEvalRecommendation(
                target="workflow",
                action="update_node",
                node_id="n",
                set={"maxAttempts": 0},
            ),
            wf,
            None,
        ),
        (
            "bad reworks",
            models.RunEvalRecommendation(
                target="workflow",
                action="update_node",
                node_id="n",
                set={"maxReworks": -1},
            ),
            wf,
            None,
        ),
        (
            "bad failure",
            models.RunEvalRecommendation(
                target="workflow",
                action="update_node",
                node_id="n",
                set={"onFailure": "oops"},
            ),
            wf,
            None,
        ),
        (
            "bad retry",
            models.RunEvalRecommendation(
                target="workflow",
                action="update_node",
                node_id="n",
                set={"retryStrategy": "oops"},
            ),
            wf,
            None,
        ),
        (
            "missing agent",
            models.RunEvalRecommendation(
                target="agent", action="append_instructions", text="x"
            ),
            None,
            None,
        ),
        (
            "unsupported",
            models.RunEvalRecommendation(action="wat"),
            wf,
            models.AgentDefinition(),
        ),
    ]
    for _name, rec, workflow, agent in cases:
        with pytest.raises(RunevalError):
            apply_recommendation(rec, workflow, agent)
    rec = models.RunEvalRecommendation(
        target="workflow",
        action="update_node",
        node_id="n",
        set={
            "maxAttempts": "3",
            "maxReworks": 2.0,
            "onFailure": "reject",
            "retryStrategy": "targeted_fix",
        },
    )
    apply_recommendation(rec, wf, None)
    assert wf.nodes[0].max_attempts == 3


def test_agent_text_and_gate_branches():
    agent = models.AgentDefinition()
    append_rec = models.RunEvalRecommendation(
        target="agent",
        action="append_task_prompt",
        set={"instructionsDelta": "constraint"},
    )
    apply_recommendation(append_rec, None, agent)
    apply_recommendation(append_rec, None, agent)
    assert agent.prompt == "constraint"
    with pytest.raises(RunevalError):
        apply_recommendation(
            models.RunEvalRecommendation(
                target="agent", action="append_task_prompt"
            ),
            None,
            agent,
        )
    agent.prompt = append_agent_text(
        agent.prompt, models.RunEvalRecommendation(text="first")
    )
    agent.prompt = append_agent_text(
        agent.prompt, models.RunEvalRecommendation(text="second")
    )
    agent.prompt = append_agent_text(
        agent.prompt, models.RunEvalRecommendation(text="second")
    )
    assert agent.prompt.count("second") == 1
    for rec in (
        models.RunEvalRecommendation(target="agent", action="upsert_gate"),
        models.RunEvalRecommendation(
            target="agent",
            action="upsert_gate",
            gate=models.VerificationGate(id="g", on_failure="bad"),
        ),
    ):
        with pytest.raises(RunevalError):
            apply_recommendation(rec, None, agent)
    gate = models.RunEvalRecommendation(
        target="agent", action="upsert_gate", set={"gateId": "g"}
    )
    apply_recommendation(gate, None, agent)
    apply_recommendation(gate, None, agent)
    assert len(agent.verification) == 1
    with pytest.raises(RunevalError):
        apply_recommendation(
            models.RunEvalRecommendation(
                target="agent",
                action="remove_gate",
                set={"gateId": "missing"},
            ),
            None,
            agent,
        )
    apply_recommendation(
        models.RunEvalRecommendation(
            target="agent", action="remove_gate", set={"gateId": "g"}
        ),
        None,
        agent,
    )
    assert len(agent.verification) == 0