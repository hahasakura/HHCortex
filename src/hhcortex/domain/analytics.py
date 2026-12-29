"""Analytics filter scope matching."""

from __future__ import annotations

from .models import AnalyticsFilter, Run


def matches_project(filter: AnalyticsFilter, id: str) -> bool:
    """Treat a non-None empty scope as no projects, never as all projects.

    ``AnalyticsFilter.project_ids is None`` means unrestricted; an explicit
    empty list means no projects match.
    """
    if filter.project_id != "" and filter.project_id != id:
        return False
    if filter.project_ids is None:
        return True
    return id in filter.project_ids


def matches_personal_session(filter: AnalyticsFilter, project_id: str, owner_user_id: int) -> bool:
    """Whether an assistant session belongs to the filter's project scope or
    the caller's own project-less personal scope."""
    if project_id.strip() != "":
        return matches_project(filter, project_id)
    if filter.project_id.strip() != "":
        return False
    if filter.personal_owner_id > 0:
        return owner_user_id == filter.personal_owner_id
    if filter.personal_owner_id < 0:
        return False
    return matches_project(filter, "")


def matches_personal_run(
    filter: AnalyticsFilter, project_id: str, is_workspace: bool, responsible_user_id: int
) -> bool:
    """Whether a run belongs to the filter's project scope or the caller's own
    project-less personal conversation workspace."""
    if project_id.strip() != "":
        return matches_project(filter, project_id)
    if filter.project_id.strip() != "":
        return False
    if filter.personal_owner_id > 0:
        return is_workspace and responsible_user_id == filter.personal_owner_id
    if filter.personal_owner_id < 0:
        return False
    return matches_project(filter, "")


def run_in_window(filter: AnalyticsFilter, run: Run) -> bool:
    """Check whether a run falls inside the analytics time window."""
    from .run_timing import _utc

    created = _utc(run.created_at)
    start = _utc(filter.from_)
    end = _utc(filter.to)
    if start is not None and created is not None and created < start:
        return False
    return not (end is not None and created is not None and created > end)


def run_matches_user(run: Run, user_id: str, assignee_user_id: int) -> bool:
    """Check whether a run belongs to the selected analytics user."""
    want = (user_id or "").strip()
    if want == "":
        return True
    if str(run.execution_context.responsible_user_id) == want:
        return True
    return assignee_user_id != 0 and str(assignee_user_id) == want


__all__ = [
    "matches_personal_run",
    "matches_personal_session",
    "matches_project",
    "run_in_window",
    "run_matches_user",
]