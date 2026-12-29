"""Bot pending-draft LOOP and repository selection helpers."""

from __future__ import annotations

from .constants import BotDraftDefaultSOP
from .models import BotDraftSOP, BotPendingDraft


def draft_sop_allows_repository(sop: BotDraftSOP | None, id: str) -> bool:
    """Whether a repository may be chosen (the project default always may)."""
    if sop is None:
        return False
    if id == BotDraftDefaultSOP:
        return True
    return any(repository.id == id for repository in sop.repositories)


def pending_draft_selected_repository(draft: BotPendingDraft) -> str:
    """Effective repository selection of the card: the pick, else the
    repository the model named, else the project default."""
    if draft.repo_choice != "":
        return draft.repo_choice
    if draft.sop is not None and draft.sop.repository_id != "":
        return draft.sop.repository_id
    return BotDraftDefaultSOP


def draft_sop_allows(sop: BotDraftSOP | None, id: str) -> bool:
    """Whether a LOOP may be chosen (the default always may)."""
    if sop is None:
        return False
    if id == BotDraftDefaultSOP:
        return True
    return any(workflow.id == id for workflow in sop.workflows)


def pending_draft_selected(draft: BotPendingDraft) -> str:
    """Effective card selection: the pick, else the LOOP the model named,
    else the project default."""
    if draft.choice != "":
        return draft.choice
    if draft.sop is not None and draft.sop.workflow_id != "":
        return draft.sop.workflow_id
    return BotDraftDefaultSOP


__all__ = [
    "draft_sop_allows",
    "draft_sop_allows_repository",
    "pending_draft_selected",
    "pending_draft_selected_repository",
]