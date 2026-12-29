"""English prompt localisation for run evaluation."""

from __future__ import annotations

from dataclasses import replace

from hhcortex.domain import models
from hhcortex.domain.run_eval import default_run_eval_policy

from ._gojson import go_json_marshal, sorted_map

_TRANSLATIONS = (
    (
        "Control flow",
        "Did nodes loop or repeat rework? Did attempts or reworks exceed configured limits?",
    ),
    (
        "Latency and waiting",
        "Did one node use most of the time? Does wall time substantially exceed execution time due to idle time or queuing?",
    ),
    (
        "Tool efficiency",
        "Did tools fail repeatedly, read the same material without progress, or run without producing results?",
    ),
    (
        "Token efficiency",
        "Are tokens concentrated in one node, or are large inputs rarely cached?",
    ),
    (
        "Error recovery",
        "Did errors or gate failures recur without a meaningful correction?",
    ),
    (
        "Delivery completeness",
        "Did the run succeed with all expected outputs and verification or delivery signals?",
    ),
)

_INSTRUCTIONS = """Use info, warn, or error for finding severity. Cite a concrete nodeId and trace sequence or event. Start the summary with the outcome and the most consequential problem or next action. Recommendations may be empty. Give each one a plain-language title and rationale.
For an applicable recommendation use actual targetId and nodeId values from the facts, with complete changes. For a workflow use update_node and set only maxAttempts, maxReworks, onFailure or retryStrategy. For a role use append_task_prompt with the full text, upsert_gate with the complete gate, or remove_gate with gate.id. Do not rewrite an entire LOOP or role, edit edges, or delete nodes. If no executable action is justified, provide only the title, rationale and relevant nodeId.
Dimensions:
"""


def english_prompt(
    policy: models.RunEvalPolicy, facts: models.RunEvalFacts
) -> tuple[str, str]:
    parts: list[str] = [
        (
            "You evaluate a HHCortex LOOP run from its structured facts and trace digest. "
            "Write the findings, summary and recommendations in English. "
            "Return a single JSON object and no Markdown.\n"
        )
    ]
    scores = {dim.id: 0 for dim in policy.dimensions}
    example_map = {
        "dimensions": {key: scores[key] for key in sorted(scores)},
        "findings": [
            models.RunEvalFinding(severity="warn", dimension="control").to_wire()
        ],
        "recommendations": [],
        "summary": "",
    }
    parts.append(go_json_marshal(example_map))
    parts.append(
        f"\nThe passing threshold is {policy.threshold}. "
        "Score every dimension with an integer from 0 to 100. "
        "The server computes the weighted score.\n"
    )
    parts.append(_INSTRUCTIONS)
    defaults = default_run_eval_policy().dimensions
    for source_dim in policy.dimensions:
        # Local copies keep the caller's saved policy untouched.
        dim = replace(source_dim)
        for default_dim, translation in zip(defaults, _TRANSLATIONS):
            if dim.id != default_dim.id:
                continue
            if dim.name == default_dim.name:
                dim.name = translation[0]
            if dim.question == default_dim.question:
                dim.question = translation[1]
            break
        parts.append(
            f"- {dim.id} ({dim.name}, weight {dim.weight}): {dim.question}\n"
        )
    wire = facts.to_wire()
    if isinstance(wire.get("eventTypes"), dict):
        wire["eventTypes"] = sorted_map(wire["eventTypes"])
    raw = go_json_marshal(wire)
    return "".join(parts), "Evaluate this LOOP run. facts=" + raw


englishPrompt = english_prompt