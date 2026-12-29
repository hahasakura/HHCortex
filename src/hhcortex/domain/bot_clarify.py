"""Chat clarification session helpers."""

from __future__ import annotations

from .constants import (
    BotClarifyAnalyzing,
    BotClarifyAsking,
    BotClarifyConcluded,
    BotClarifyPaused,
    BotClarifySaving,
)
from .models import BotClarifyQuestion, BotClarifySession, Issue, Project

_ACTIVE_STATUSES = {
    BotClarifyAnalyzing,
    BotClarifyAsking,
    BotClarifyPaused,
    BotClarifyConcluded,
    BotClarifySaving,
}


def bot_clarify_active(status: str) -> bool:
    """Whether a session still occupies its conversation and requirement."""
    return status in _ACTIVE_STATUSES


def session_question(session: BotClarifySession, n: int) -> BotClarifyQuestion | None:
    """Return question n of the current round."""
    for question in session.questions:
        if question.n == n:
            return question
    return None


def session_answer_count(session: BotClarifySession) -> int:
    """Number of answers collected in the current round."""
    return len(session.general) + sum(len(q.answers) for q in session.questions)


def session_unanswered(session: BotClarifySession) -> list[int]:
    """Numbers of questions without an answer."""
    return [q.n for q in session.questions if len(q.answers) == 0]


def session_all_answered(session: BotClarifySession) -> bool:
    """Whether every question of the round has an answer."""
    return len(session.questions) > 0 and len(session_unanswered(session)) == 0


def question_labels(ns: list[int]) -> str:
    """Format question numbers as ``Q1、Q3``."""
    return "、".join(f"Q{n}" for n in ns)


def clarify_save_allowed(project: Project, issue: Issue, session: BotClarifySession, user_id: int) -> bool:
    """Whether a platform user may save a chat clarification into the requirement.

    Allowed: the requirement's responsible person (assignee, or project owner
    when nobody is assigned), the member who started the clarification, and
    project maintainers (the owner included).
    """
    if user_id <= 0:
        return False
    if (
        user_id == session.starter_user_id
        or user_id == project.owner_id
        or (issue.assignee_user_id != 0 and issue.assignee_user_id == user_id)
    ):
        return True
    for member in project.members or []:
        if member.user_id == user_id and (member.role or "").strip().lower() == "maintainer":
            return True
    return False


__all__ = [
    "bot_clarify_active",
    "clarify_save_allowed",
    "question_labels",
    "session_all_answered",
    "session_answer_count",
    "session_question",
    "session_unanswered",
]