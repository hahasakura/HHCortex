"""Run, node-run and artifact helpers."""

from __future__ import annotations

import datetime as dt
import re

from hhcortex.gofmt import go_quote

from .models import (
    Artifact,
    NodeRun,
    RepositoryContext,
    Run,
    _JSONDecodeError,
)

RunKindWorkspace = "workspace"
ConversationWorkspaceWorkflowID = "conversation-workspace"
RunOutputPreviewChars = 2500
RunFailureTailChars = 600

QuestionActivities = ("等待人工确认", "Waiting for human confirmation")


class RunDecodeError(_JSONDecodeError):
    """Raised when JSON cannot be decoded into a Run."""


def run_is_workspace(run: Run) -> bool:
    return run.kind == RunKindWorkspace


def run_failed_before_auto_assignment(run: Run) -> bool:
    return (
        run.status == "failed"
        and run.execution_context.execution_pool == "project-auto"
        and run.execution_context.execution_mode == ""
    )


def run_is_personal_workspace(run: Run) -> bool:
    return run_is_workspace(run) and run.execution_context.project_id == ""


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def run_live_workspace(run: Run) -> bool:
    return (
        run_is_workspace(run)
        and not run.cancel_requested
        and _is_zero_time(run.workspace_cleaned_at)
        and run.status in ("running", "waiting")
    )


def run_human_editable(run: Run) -> bool:
    if not _is_zero_time(run.workspace_cleaned_at):
        return False
    if run.status in ("succeeded", "failed", "cancelled"):
        return True
    if run.status in ("running", "waiting"):
        return not run.cancel_requested
    return False


def run_historical_group(run: Run) -> bool:
    return not run_is_workspace(run) and run.workflow_snapshot.collaboration_mode == "group"


def run_has_active_node(run: Run) -> bool:
    for nr in run.nodes.values():
        if nr is not None and nr.status in ("running", "pending_input"):
            return True
    return False


def _repository_context_is_zero(value: RepositoryContext) -> bool:
    if value is None:
        return True
    return (
        (value.repository_id or "").strip() == ""
        and (value.clone_url or "").strip() == ""
        and (value.gongfeng_project_id or "").strip() == ""
        and (value.local_path or "").strip() == ""
    )


def run_repository_contexts(run: Run) -> list[RepositoryContext]:
    if run.repositories:
        return list(run.repositories)
    if not _repository_context_is_zero(run.repository):
        return [run.repository]
    return []


def run_uses_conversation_workspace(run: Run) -> bool:
    return (
        run.execution_context.execution_pinned
        and run.execution_context.workspace_run_id != ""
        and not run_is_workspace(run)
    )


def _lift_legacy_run_sandbox_id(run: Run) -> None:
    if run.sandbox_id != "":
        return
    for node in run.nodes.values():
        if node is None or (node.sandbox_id or "").strip() == "":
            continue
        if run.sandbox_id != "" and run.sandbox_id != node.sandbox_id:
            raise RunDecodeError(
                f"run {go_quote(run.id)} has conflicting legacy node sandbox ids "
                f"{go_quote(run.sandbox_id)} and {go_quote(node.sandbox_id)}"
            )
        run.sandbox_id = node.sandbox_id


def run_from_wire(data: object) -> Run:
    """Decode a Run and lift the shared sandbox instance from legacy node runs."""
    try:
        run = Run.from_wire(data)
    except RunDecodeError:
        raise
    except _JSONDecodeError as exc:
        raise RunDecodeError(str(exc)) from exc
    _lift_legacy_run_sandbox_id(run)
    return run


def node_run_question(node: NodeRun | None) -> str:
    if node is None or node.status != "waiting_approval" or node.gate_result is None:
        return ""
    if node.gate_result.decision != "human":
        return ""
    if node.activity not in QuestionActivities:
        return ""
    return (node.gate_result.action_required or "").strip()


def run_artifact_is_stale(run: Run, artifact: Artifact) -> bool:
    node = run.nodes.get(artifact.node_id)
    if node is None:
        return False
    if node.status not in ("succeeded", "waiting_approval"):
        return True
    return node.attempt != artifact.attempt and not (artifact.attempt == 0 and node.attempt == 1)


def run_mark_stale_artifacts(run: Run) -> None:
    for artifact in run.artifacts:
        artifact.stale = run_artifact_is_stale(run, artifact)


_DURATION_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(ns|us|µs|μs|ms|s|m|h)$")


def parse_go_duration(raw: str) -> int:
    """Parse a duration string into nanoseconds."""
    if raw == "0":
        return 0
    text = raw
    sign = 1
    if text.startswith(("+", "-")):
        if text[0] == "-":
            sign = -1
        text = text[1:]
    units = {
        "ns": 1,
        "us": 1000,
        "µs": 1000,
        "μs": 1000,
        "ms": 1_000_000,
        "s": 1_000_000_000,
        "m": 60 * 1_000_000_000,
        "h": 3600 * 1_000_000_000,
    }
    total = 0
    while text:
        match = _DURATION_RE.match(text)
        if match is None:
            raise ValueError(f"time: invalid duration {go_quote(raw)}")
        total += int(float(match.group(1)) * units[match.group(2)])
        text = text[match.end():]
    return sign * total


__all__ = [
    "ConversationWorkspaceWorkflowID",
    "QuestionActivities",
    "RunDecodeError",
    "RunFailureTailChars",
    "RunKindWorkspace",
    "RunOutputPreviewChars",
    "node_run_question",
    "parse_go_duration",
    "run_artifact_is_stale",
    "run_failed_before_auto_assignment",
    "run_from_wire",
    "run_has_active_node",
    "run_historical_group",
    "run_human_editable",
    "run_is_personal_workspace",
    "run_is_workspace",
    "run_live_workspace",
    "run_mark_stale_artifacts",
    "run_repository_contexts",
    "run_uses_conversation_workspace",
]