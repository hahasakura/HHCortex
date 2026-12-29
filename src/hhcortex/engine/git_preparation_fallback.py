"""First-agent fallback detection for repository preparation."""

from __future__ import annotations


def first_repository_agent(wf, node) -> bool:
    if getattr(node, "type", "") != "agent" or getattr(node, "run_on_workspace_rebuild", False):
        return False
    by_id = {n.id: n for n in getattr(wf, "nodes", [])}
    seen: set[str] = set()

    def initial(node_id: str) -> bool:
        if node_id in seen:
            return True
        seen.add(node_id)
        for edge in getattr(wf, "edges", []):
            if edge.target != node_id:
                continue
            parent = by_id.get(edge.source)
            if parent is None:
                continue
            if not getattr(parent, "run_on_workspace_rebuild", False) and getattr(parent, "type", "") != "approval":
                return False
            if not initial(parent.id):
                return False
        return True

    return initial(node.id)


firstRepositoryAgent = first_repository_agent


class GitPreparationFallbackMixin:
    pass


__all__ = ["GitPreparationFallbackMixin", "firstRepositoryAgent", "first_repository_agent"]