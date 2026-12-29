"""Structured facts and digest built from a run."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import replace

from hhcortex.domain import models

MAX_DIGEST_EVENTS = 400
MAX_DIGEST_MESSAGE = 200
MAX_FACT_INPUT = 800
MAX_ERROR_TEXT = 160
MAX_TOOL_REPEATS = 12
MAX_ERROR_FACTS = 12

maxDigestEvents = MAX_DIGEST_EVENTS
maxDigestMessage = MAX_DIGEST_MESSAGE
maxFactInput = MAX_FACT_INPUT
maxErrorText = MAX_ERROR_TEXT
maxToolRepeats = MAX_TOOL_REPEATS
maxErrorFacts = MAX_ERROR_FACTS
max_digest_events = MAX_DIGEST_EVENTS
max_digest_message = MAX_DIGEST_MESSAGE
max_fact_input = MAX_FACT_INPUT
max_error_text = MAX_ERROR_TEXT
max_tool_repeats = MAX_TOOL_REPEATS
max_error_facts = MAX_ERROR_FACTS


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def _naive_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def build_facts(run: models.Run, catalog: models.RunEvalCatalog) -> models.RunEvalFacts:
    snapshot = run.workflow_snapshot or models.WorkflowDefinition()
    facts = models.RunEvalFacts(
        run_id=run.id,
        workflow_id=run.workflow_id,
        workflow_name=snapshot.name,
        status=run.status,
        input=clip(run.input, MAX_FACT_INPUT),
        project_id=run.execution_context.project_id,
        usage=run.usage,
        tool_calls=run.tool_calls,
        artifact_count=len(run.artifacts or []),
        event_count=len(run.events or []),
        telemetry_count=len(run.telemetry or []),
        event_types={},
        editable_catalog=catalog if catalog is not None else models.RunEvalCatalog(),
    )
    if facts.artifact_count == 0:
        facts.artifact_count = run.artifact_count
    facts.wall_duration_ms = elapsed_ms(run.created_at, run.updated_at)

    node_meta: dict[str, models.WorkflowNode] = {}
    for node in snapshot.nodes or []:
        node_meta[node.id] = node

    artifact_count: dict[str, int] = {}
    for art in run.artifacts or []:
        artifact_count[art.node_id] = artifact_count.get(art.node_id, 0) + 1

    lifecycle: dict[str, int] = {}
    verification: dict[str, int] = {}
    tool_counts: dict[str, models.RunEvalToolRepeat] = {}
    error_counts: dict[str, models.RunEvalErrorFact] = {}
    digest: list[models.RunEvalDigestEvent] = []
    for ev in run.telemetry or []:
        if ev.category == "lifecycle":
            if ev.phase == "start" or "start" in (ev.name or "").lower():
                lifecycle[ev.node_id] = lifecycle.get(ev.node_id, 0) + 1
        elif ev.category == "verification":
            verification[ev.node_id] = verification.get(ev.node_id, 0) + 1
        elif ev.category == "tool":
            bump_tool_repeat(tool_counts, ev)
        elif ev.category == "error":
            text = ev.message
            if ev.error is not None and ev.error.message != "":
                text = ev.error.message
            bump_error(error_counts, ev.node_id, text)
        if keep_digest(ev) and len(digest) < MAX_DIGEST_EVENTS:
            digest.append(digest_event(ev))

    for ev in run.events or []:
        facts.event_types[ev.type] = facts.event_types.get(ev.type, 0) + 1
        if ev.type in ("reject", "retry", "rework") and ev.node_id != "":
            facts.ping_pong = append_unique(
                facts.ping_pong, ev.node_id + ":" + ev.type
            )
        if (ev.message or "").strip() != "" and ev.type in ("error", "failed", "reject"):
            bump_error(error_counts, ev.node_id, ev.message)

    run_nodes = run.nodes or {}
    for node_id in ordered_node_ids(run):
        nr = run_nodes.get(node_id)
        meta = node_meta.get(node_id) or models.WorkflowNode()
        fact = models.RunEvalNodeFact(
            node_id=node_id,
            name=meta.name,
            type=meta.type,
            max_attempts=meta.max_attempts,
            max_reworks=meta.max_reworks,
            artifacts=artifact_count.get(node_id, 0),
            lifecycle=lifecycle.get(node_id, 0),
            verification=verification.get(node_id, 0),
            agent_id=meta.agent_id,
        )
        if nr is not None:
            fact.status = nr.status
            fact.attempt = nr.attempt
            fact.rework_count = nr.rework_count
            fact.tool_calls = nr.tool_calls
            fact.usage = nr.usage
            fact.error = clip(nr.error, MAX_ERROR_TEXT)
            fact.duration_ms = elapsed_ms(nr.started_at, nr.finished_at)
            facts.exec_duration_ms += fact.duration_ms
        facts.nodes.append(fact)

    facts.tool_repeats = ranked_tools(tool_counts)
    facts.errors = ranked_errors(error_counts)
    facts.digest = digest
    return facts


def elapsed_ms(start: dt.datetime | None, end: dt.datetime | None) -> int:
    """Non-negative milliseconds between start and end; a zero end means now."""
    if _is_zero_time(start):
        return 0
    if _is_zero_time(end):
        end = dt.datetime.now(dt.UTC)
    start_naive = _naive_utc(start)
    end_naive = _naive_utc(end)
    delta = end_naive - start_naive
    ms = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
    if ms < 0:
        return 0
    return ms


def ordered_node_ids(run: models.Run) -> list[str]:
    snapshot = run.workflow_snapshot or models.WorkflowDefinition()
    ids: list[str] = []
    seen: set[str] = set()
    for node in snapshot.nodes or []:
        ids.append(node.id)
        seen.add(node.id)
    for node_id in run.nodes or {}:
        if node_id not in seen:
            ids.append(node_id)
            seen.add(node_id)
    return ids


def keep_digest(ev: models.TelemetryEvent) -> bool:
    if ev.category in (
        "lifecycle",
        "tool",
        "verification",
        "error",
        "usage",
        "delivery",
        "sandbox",
    ):
        return ev.phase != "progress"
    return ev.level == "error" or ev.error is not None


def digest_event(ev: models.TelemetryEvent) -> models.RunEvalDigestEvent:
    item = models.RunEvalDigestEvent(
        sequence=ev.sequence,
        node_id=ev.node_id,
        category=ev.category,
        name=ev.name,
        phase=ev.phase,
        message=clip(ev.message, MAX_DIGEST_MESSAGE),
    )
    if not _is_zero_time(ev.timestamp):
        stamp = _naive_utc(ev.timestamp)
        item.time = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
    if ev.tool is not None:
        item.tool = ev.tool.name
    if ev.error is not None:
        item.error = clip(ev.error.message, MAX_DIGEST_MESSAGE)
    return item


def bump_error(
    bag: dict[str, models.RunEvalErrorFact], node_id: str, text: str
) -> None:
    normalized = clip(" ".join((text or "").split()), MAX_ERROR_TEXT)
    if normalized == "":
        return
    key = node_id + "\x00" + normalized
    item = bag.get(key)
    if item is None:
        item = models.RunEvalErrorFact(node_id=node_id, text=normalized)
        bag[key] = item
    item.count += 1


def bump_tool_repeat(
    bag: dict[str, models.RunEvalToolRepeat], ev: models.TelemetryEvent
) -> None:
    name = ev.name
    if ev.tool is not None and ev.tool.name != "":
        name = ev.tool.name
    if name == "":
        name = "tool"
    key = ev.node_id + "\x00" + name
    item = bag.get(key)
    if item is None:
        item = models.RunEvalToolRepeat(node_id=ev.node_id, tool=name)
        bag[key] = item
    if ev.phase in ("", "start", "finish"):
        item.count += 1
    if ev.error is not None or ev.phase == "error" or ev.level == "error":
        item.failed += 1


def ranked_tools(
    bag: dict[str, models.RunEvalToolRepeat],
) -> list[models.RunEvalToolRepeat]:
    out: list[models.RunEvalToolRepeat] = []
    for item in bag.values():
        if item.count < 3 and item.failed < 2:
            continue
        out.append(replace(item))
    out.sort(key=lambda item: (-item.failed, -item.count))
    if len(out) > MAX_TOOL_REPEATS:
        out = out[:MAX_TOOL_REPEATS]
    return out


def ranked_errors(
    bag: dict[str, models.RunEvalErrorFact],
) -> list[models.RunEvalErrorFact]:
    out = [replace(item) for item in bag.values()]
    out.sort(key=lambda item: -item.count)
    if len(out) > MAX_ERROR_FACTS:
        out = out[:MAX_ERROR_FACTS]
    return out


def append_unique(values: list[str] | None, value: str) -> list[str]:
    if values is None:
        values = []
    if value in values:
        return values
    return [*values, value]


def clip(value: str, n: int) -> str:
    value = (value or "").strip()
    if n <= 0 or len(value) <= n:
        return value
    return value[:n] + "…"


def build_catalog(
    run: models.Run,
    resolve_agent: Callable[[str], tuple[models.AgentDefinition, bool]] | None,
) -> models.RunEvalCatalog:
    snapshot = run.workflow_snapshot or models.WorkflowDefinition()
    out = models.RunEvalCatalog(workflow_id=snapshot.id, generic=snapshot.generic)
    seen_agents: set[str] = set()
    for node in snapshot.nodes or []:
        out.nodes.append(
            models.RunEvalCatalogNode(
                id=node.id,
                name=node.name,
                type=node.type,
                agent_id=node.agent_id,
                max_attempts=node.max_attempts,
                max_reworks=node.max_reworks,
                on_failure=node.on_failure,
                retry_strategy=node.retry_strategy,
            )
        )
        if node.agent_id == "" or node.agent_id in seen_agents or resolve_agent is None:
            continue
        resolved = resolve_agent(node.agent_id)
        if isinstance(resolved, tuple) and len(resolved) == 2:
            agent, ok = resolved
        else:
            agent, ok = resolved, resolved is not None
        if not ok or agent is None:
            continue
        seen_agents.add(agent.id)
        out.agents.append(
            models.RunEvalCatalogAgent(
                id=agent.id,
                name=agent.name,
                project_id=agent.project_id,
                shared=agent.shared,
                prompt=clip(agent.prompt, 400),
                verification=list(agent.verification or []),
            )
        )
    return out


BuildFacts = build_facts
elapsedMs = elapsed_ms
orderedNodeIDs = ordered_node_ids
keepDigest = keep_digest
digestEvent = digest_event
bumpError = bump_error
bumpToolRepeat = bump_tool_repeat
rankedTools = ranked_tools
rankedErrors = ranked_errors
appendUnique = append_unique
BuildCatalog = build_catalog