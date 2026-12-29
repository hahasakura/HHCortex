"""Issue dependency helpers and automatic dependent dispatch."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .business_permissions import repo_call, server_of

LOGGER = logging.getLogger("hhcortex.httpapi")

ISSUE_DEPENDENCY_DISPATCH_INTERVAL = 30.0
ISSUE_DEPENDENCY_TRIGGER_ORIGIN = "dependency"


def _req_field(req: Any, name: str, default: Any = None) -> Any:
    if isinstance(req, dict):
        return req.get(name, default)
    return getattr(req, name, default)


def apply_issue_relation_edit(v: Any, req: Any, existing: Any, found: bool) -> None:
    parent_id = _req_field(req, "parent_id")
    if parent_id is not None:
        v.parent_id = parent_id
    elif found:
        v.parent_id = getattr(existing, "parent_id", "")
    depends_on = _req_field(req, "depends_on")
    if depends_on is not None:
        v.depends_on = list(depends_on)
    elif found:
        v.depends_on = list(getattr(existing, "depends_on", None) or [])
    auto_dispatch = _req_field(req, "auto_dispatch")
    if auto_dispatch is not None:
        v.auto_dispatch = bool(auto_dispatch)
    elif found:
        v.auto_dispatch = bool(getattr(existing, "auto_dispatch", False))
    try:
        from hhcortex.domain.issue import normalize_issue_relations

        normalize_issue_relations(v)
    except Exception:
        v.parent_id = str(getattr(v, "parent_id", "") or "").strip()
        seen: set[str] = set()
        out: list[str] = []
        for raw in getattr(v, "depends_on", None) or []:
            value = str(raw or "").strip()
            if value != "" and value not in seen:
                seen.add(value)
                out.append(value)
        v.depends_on = out


def _issue_completed(issue: Any) -> bool:
    try:
        from hhcortex.domain.issue import issue_completed

        return bool(issue_completed(issue))
    except Exception:
        return str(getattr(issue, "status", "") or "").strip().lower() in ("done", "closed", "completed")


def _issue_without_sop(issue: Any) -> bool:
    try:
        from hhcortex.domain.issue import issue_without_sop

        return bool(issue_without_sop(issue))
    except Exception:
        return str(getattr(issue, "sop_mode", "") or "").strip().lower() == "none"


def _execution_blocked_reason(issue: Any) -> str:
    try:
        from hhcortex.domain.issue import issue_execution_blocked_reason

        return str(issue_execution_blocked_reason(issue) or "")
    except Exception:
        return ""


def _unmet_prerequisites(issue: Any, project_issues: list[Any]) -> list[Any]:
    try:
        from hhcortex.domain.issue import unmet_issue_prerequisites

        return list(unmet_issue_prerequisites(issue, project_issues))
    except Exception:
        return []


def auto_dispatch_ready(issue: Any, project_issues: list[Any]) -> bool:
    if (
        not bool(getattr(issue, "auto_dispatch", False))
        or _issue_completed(issue)
        or str(getattr(issue, "status", "") or "") == "cancelled"
        or _issue_without_sop(issue)
        or _execution_blocked_reason(issue) != ""
    ):
        return False
    issue_id = str(getattr(issue, "id", "") or "")
    declared = len(getattr(issue, "depends_on", None) or []) > 0
    if not declared:
        for other in project_issues:
            if (
                str(getattr(other, "parent_id", "") or "").strip() == issue_id
                and getattr(other, "id", "") != issue_id
                and str(getattr(other, "status", "") or "") != "cancelled"
            ):
                declared = True
                break
    return declared and len(_unmet_prerequisites(issue, project_issues)) == 0


async def started_elsewhere(handler: Any, issue_id: str) -> bool:
    current = await repo_call(handler, "issues", ("issue", "Issue"), issue_id, default=None)
    if current is None:
        return False
    latest_task_id = str(getattr(current, "latest_task_id", "") or "")
    if latest_task_id == "":
        return False
    task = await repo_call(handler, "tasks", ("task", "Task"), latest_task_id, default=None)
    if task is None:
        return False
    return str(getattr(task, "status", "") or "") != "failed"


async def record_dependency_operation(handler: Any, issue_id: str, detail: str) -> None:
    async def patch(current: Any) -> None:
        try:
            from hhcortex.domain.issue import append_issue_operation
            from hhcortex.domain.models import IssueOperation

            append_issue_operation(
                current,
                IssueOperation(actor="慧核", action="dispatch", detail=detail),
            )
        except Exception:
            ops = list(getattr(current, "operations", None) or [])
            ops.append({"actor": "慧核", "action": "dispatch", "detail": detail})
            current.operations = ops

    try:
        await repo_call(handler, "issues", ("patch_issue", "PatchIssue"), issue_id, patch, default=None)
    except Exception as err:
        LOGGER.warning("issue %s: record automatic start: %s", issue_id, err)


async def dispatch_ready_dependents(handler: Any, reported: dict[str, str] | None) -> list[Any]:
    from .dispatch import DispatchRequest, dispatch_issue

    if reported is None:
        reported = {}
    issues = await repo_call(handler, "issues", ("issues", "Issues"), default=[])
    by_project: dict[str, list[Any]] = {}
    for issue in list(issues or []):
        by_project.setdefault(str(getattr(issue, "project_id", "") or ""), []).append(issue)
    started: list[Any] = []
    for project_issues in by_project.values():
        for issue in project_issues:
            issue_id = str(getattr(issue, "id", "") or "")
            if not auto_dispatch_ready(issue, project_issues):
                continue
            if await repo_call(
                handler, "issues", ("issue_has_task", "IssueHasTask"), issue_id, default=False
            ):
                continue
            try:
                task = await dispatch_issue(
                    server_of(handler),
                    DispatchRequest(issue_id=issue_id, trigger_origin=ISSUE_DEPENDENCY_TRIGGER_ORIGIN),
                )
            except Exception as err:
                message = str(err)
                if await started_elsewhere(handler, issue_id) or reported.get(issue_id) == message:
                    continue
                reported[issue_id] = message
                LOGGER.warning("issue %s: automatic start after prerequisites failed: %s", issue_id, err)
                await record_dependency_operation(handler, issue_id, "自动触发 LOOP 失败：" + message)
                continue
            reported.pop(issue_id, None)
            await record_dependency_operation(handler, issue_id, "前置需求全部完成，自动触发 LOOP")
            started.append(task)
    return started


async def start_dependency_dispatcher(handler: Any) -> asyncio.Task[Any] | None:
    """Schedule the periodic dependency sweeper (best-effort helper)."""

    async def loop() -> None:
        reported: dict[str, str] = {}
        while True:
            await asyncio.sleep(ISSUE_DEPENDENCY_DISPATCH_INTERVAL)
            try:
                await dispatch_ready_dependents(handler, reported)
            except Exception:
                LOGGER.exception("issue dependency dispatcher sweep failed")

    try:
        return asyncio.create_task(loop())
    except Exception:
        return None


__all__ = [
    "ISSUE_DEPENDENCY_DISPATCH_INTERVAL",
    "ISSUE_DEPENDENCY_TRIGGER_ORIGIN",
    "apply_issue_relation_edit",
    "auto_dispatch_ready",
    "dispatch_ready_dependents",
    "record_dependency_operation",
    "start_dependency_dispatcher",
    "started_elsewhere",
]