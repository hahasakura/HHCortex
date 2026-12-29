"""Issue deletion-view serialization."""

from __future__ import annotations

from typing import Any

from .business_permissions import repo_call


def _block_wire(block: Any) -> dict[str, Any] | None:
    if block is None:
        return None
    to_wire = getattr(block, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    out: dict[str, Any] = {
        "code": str(getattr(block, "code", "") or ""),
        "reason": str(getattr(block, "reason", "") or ""),
    }
    run_id = str(getattr(block, "run_id", "") or "")
    if run_id != "":
        out["runId"] = run_id
    task_id = str(getattr(block, "task_id", "") or "")
    if task_id != "":
        out["taskId"] = task_id
    return out


def _empty_state() -> Any:
    from hhcortex.repo.issues import IssueDeletionState

    return IssueDeletionState()


def _state_requires_force(state: Any) -> bool:
    method = getattr(state, "requires_force", None)
    if callable(method):
        return bool(method())
    return bool(getattr(state, "has_history", False) or getattr(state, "successful", False))


def issue_deletion_view_wire(issue: Any, state: Any) -> dict[str, Any]:
    base = issue.to_wire() if callable(getattr(issue, "to_wire", None)) else dict(issue)
    block = getattr(state, "block", None)
    allowed = block is None
    out = dict(base)
    out["deletionAllowed"] = allowed
    if _state_requires_force(state):
        out["deletionRequiresForce"] = True
    wire_block = _block_wire(block)
    if wire_block is not None:
        out["deletionBlock"] = wire_block
    out["closureAllowed"] = allowed
    return out


async def issue_deletion_views(handler: Any, issues: list[Any] | None) -> list[dict[str, Any]] | None:
    states = await repo_call(
        handler,
        "issues",
        ("issue_deletion_states", "IssueDeletionStates"),
        list(issues or []),
        default={},
    )
    if states is None:
        states = {}
    if issues is None:
        return None
    out: list[dict[str, Any]] = []
    for issue in issues:
        state = states.get(getattr(issue, "id", ""))
        if state is None:
            state = _empty_state()
        out.append(issue_deletion_view_wire(issue, state))
    return out


__all__ = ["issue_deletion_view_wire", "issue_deletion_views"]