from __future__ import annotations

from hhcortex.domain.models import Run
from hhcortex.domain.run import run_repository_contexts


def workspace_run_id(r: Run) -> str:
    """Return the run whose workspace r executes in."""
    execution = getattr(r, "execution_context", None)
    workspace_id = (getattr(execution, "workspace_run_id", "") or "").strip()
    if workspace_id:
        return workspace_id
    return r.id


def shares_workspace(r: Run) -> bool:
    """Report whether r is a child LOOP working in another run's checkout."""
    return workspace_run_id(r) != r.id


def node_control_key(r: Run, node_id: str) -> str:
    """Name a node's own control paths in the checkout."""
    if not shares_workspace(r):
        return node_id
    return r.id + "--" + node_id


def has_code_workspace(r: Run) -> bool:
    """Report whether losing r's workspace loses code changes."""
    if shares_workspace(r):
        return True
    for rc in run_repository_contexts(r):
        if (getattr(rc, "repository_id", "") or "").strip():
            return True
    return False


def has_workspace_progress(r: Run, node_id: str) -> bool:
    """Report whether nodes other than node_id already changed the workspace."""
    if shares_workspace(r):
        return True
    for nid, nr in (r.nodes or {}).items():
        if nid != node_id and nr is not None and nr.status == "succeeded":
            return True
    return False


class WorkspaceOwnerMixin:
    """Engine methods for workspace ownership."""

    async def workspace_bind(self, r: Run) -> tuple[str, str]:
        """Return the (host, root) holding r's workspace."""
        if shares_workspace(r):
            owner = await self.repo.runs.run_state(workspace_run_id(r))
            if owner is not None and (owner.workspace_root or "").strip() != "":
                return owner.workspace_host, owner.workspace_root
        return r.workspace_host, r.workspace_root


__all__ = [
    "WorkspaceOwnerMixin",
    "has_code_workspace",
    "has_workspace_progress",
    "node_control_key",
    "shares_workspace",
    "workspace_run_id",
]