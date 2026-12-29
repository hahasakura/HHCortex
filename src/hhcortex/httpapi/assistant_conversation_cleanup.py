"""Deleted conversation requirement and workspace settlement."""

from __future__ import annotations

from typing import Any

from . import gin_helpers as gh


def _get(obj: Any, *names: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _run_is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace

        return bool(run_is_workspace(run))
    except Exception:
        return str(_get(run, "kind", "Kind", default="")) in {"workspace", "conversation_workspace"}


def _terminal_run_status(status: str) -> bool:
    try:
        from hhcortex.domain.run_eval import terminal_run_status

        return bool(terminal_run_status(status))
    except Exception:
        return (status or "").strip() in {
            "completed",
            "failed",
            "cancelled",
            "canceled",
            "skipped",
            "timed_out",
            "timeout",
            "rejected",
        }


def _issue_completed(issue: Any) -> bool:
    try:
        from hhcortex.domain.issue import issue_completed

        return bool(issue_completed(issue))
    except Exception:
        status = str(_get(issue, "status", "Status", default="")).strip().lower()
        return status in {"done", "completed", "closed"}


def _issue_delivery_locked(issue: Any) -> bool:
    try:
        from hhcortex.domain.issue import issue_delivery_locked

        return bool(issue_delivery_locked(issue))
    except Exception:
        return bool(_get(issue, "delivery_locked", "DeliveryLocked", default=False))


def _issue_delivery_mrs(issue: Any) -> list[Any]:
    value = _get(issue, "delivery_mrs", "DeliveryMRs", default=None)
    if value:
        return list(value)
    single = _get(issue, "delivery_mrurl", "DeliveryMRURL", default="")
    if single:
        return [single]
    return []


def conversation_issue_delivered(issue: Any) -> bool:
    return (
        _issue_completed(issue)
        or _issue_delivery_locked(issue)
        or len(_issue_delivery_mrs(issue)) > 0
        or str(_get(issue, "status", "Status", default="")).strip().lower() == "in_review"
    )


async def _sub(store: Any, attr: str, names: tuple[str, ...], *args: Any) -> Any:
    if store is None:
        return None
    target = getattr(store, attr, None) or store
    for name in names:
        fn = getattr(target, name, None)
        if callable(fn):
            return await gh.await_maybe(fn(*args))
    return None


def _own_workspace_run_ids(conv: Any) -> list[str]:
    try:
        from .assistant_workspace_open import own_workspace_run_ids

        return own_workspace_run_ids(conv)
    except Exception:
        ids = list(_get(conv, "own_workspace_run_ids", "OwnWorkspaceRunIDs", default=[]) or [])
        bound = str(_get(conv, "workspace_run_id", "WorkspaceRunID", default="") or "")
        if bound and bound not in ids:
            ids.append(bound)
        return [str(item) for item in ids]


class AssistantConversationCleanupMixin:
    """Deleted conversation settlement helpers attached to AssistantHandlers."""

    async def delete_conversation(self, user_id: int, session_id: str) -> None:
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        conv = await _sub(store, "assistant", ("assistant_session", "AssistantSession"), user_id, session_id)
        await _delete_assistant_conversation(store, user_id, session_id)
        if conv is not None:
            await self.settle_deleted_conversation(conv)
            queue = getattr(self, "queue_conversation_attachments", None) or getattr(
                self, "queueConversationAttachments", None
            )
            if callable(queue):
                await gh.await_maybe(queue(conv))

    async def settle_deleted_conversation(self, conv: Any) -> None:
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        workspaces: dict[str, list[str]] = {}
        issues: list[str] = []

        def _track(issue_id: str) -> None:
            if issue_id not in workspaces:
                workspaces[issue_id] = []
                issues.append(issue_id)

        for run_id in _own_workspace_run_ids(conv):
            run = await _sub(store, "runs", ("run_state", "RunState"), run_id)
            if run is None or not _run_is_workspace(run):
                continue
            execution = _get(run, "execution_context", "ExecutionContext", default=None)
            issue_id = str(_get(execution, "issue_id", "IssueID", default="") or "").strip()
            if not issue_id:
                await self.discard_conversation_workspace(run_id)
                continue
            _track(issue_id)
            workspaces[issue_id].append(run_id)
        conv_issue_id = str(_get(conv, "issue_id", "IssueID", default="") or "").strip()
        if conv_issue_id:
            _track(conv_issue_id)
        conv_id = _get(conv, "id", "ID", default="")
        conv_project = _get(conv, "project_id", "ProjectID", default="")
        for issue_id in issues:
            issue = await _sub(store, "issues", ("issue", "Issue"), issue_id)
            if issue is not None and conversation_issue_delivered(issue):
                for run_id in workspaces[issue_id]:
                    await self.end_conversation_workspace(run_id)
                continue
            for run_id in workspaces[issue_id]:
                await self.discard_conversation_workspace(run_id)
            if (
                issue is not None
                and _get(issue, "conversation_session_id", "ConversationSessionID", default="") == conv_id
                and _get(issue, "project_id", "ProjectID", default="") == conv_project
            ):
                await self.delete_conversation_issue(issue)

    async def delete_conversation_issue(self, issue: Any) -> None:
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        issue_id = str(_get(issue, "id", "ID", default="") or "")
        try:
            dispatched = bool(await _sub(store, "tasks", ("issue_has_tasks", "IssueHasTasks"), issue_id))
        except Exception:
            return
        if dispatched:
            return
        try:
            run_ids = list(
                await _sub(store, "issues", ("issue_deletion_runs", "IssueDeletionRuns"), issue_id, 2) or []
            )
        except Exception:
            return
        for run_id in run_ids:
            run = await _sub(store, "runs", ("run_state", "RunState"), str(run_id))
            if run is not None and not _run_is_workspace(run):
                return
        engine = getattr(self, "engine", None)
        if run_ids and engine is None:
            return
        for run_id in run_ids:
            deleter = getattr(engine, "delete_run", None) or getattr(engine, "DeleteRun", None)
            if not callable(deleter):
                return
            try:
                await gh.await_maybe(deleter(str(run_id)))
            except Exception:
                return
        try:
            await _sub(store, "issues", ("delete_issue", "DeleteIssue"), issue_id)
        except Exception:
            return

    async def end_conversation_workspace(self, run_id: str) -> bool:
        run_id = (run_id or "").strip()
        engine = getattr(self, "engine", None)
        if not run_id or engine is None:
            return False
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        run = await _sub(store, "runs", ("run_state", "RunState"), run_id)
        if run is None or not _run_is_workspace(run) or bool(_get(run, "pause_requested", "PauseRequested", default=False)):
            return False
        try:
            in_use = bool(await _sub(store, "runs", ("has_workspace_sop_runs", "HasWorkspaceSOPRuns"), run_id))
        except Exception:
            return False
        if in_use:
            return False
        status = str(_get(run, "status", "Status", default="") or "")
        if _terminal_run_status(status):
            return True
        busy = status != "waiting"
        nodes = _get(run, "nodes", "Nodes", default=None)
        if isinstance(nodes, dict):
            node_values = list(nodes.values())
        elif isinstance(nodes, list):
            node_values = nodes
        else:
            node_values = []
        for node in node_values:
            node_status = str(_get(node, "status", "Status", default="") or "")
            busy = busy or node_status in {"running", "waiting_approval"}
        if busy:
            return False
        cancel = getattr(engine, "cancel", None) or getattr(engine, "Cancel", None)
        if not callable(cancel):
            return False
        try:
            await gh.await_maybe(cancel(run_id))
        except Exception:
            return False
        return True

    async def discard_conversation_workspace(self, run_id: str) -> None:
        if not await self.end_conversation_workspace(run_id):
            return
        engine = getattr(self, "engine", None)
        deleter = getattr(engine, "delete_run", None) or getattr(engine, "DeleteRun", None)
        if callable(deleter):
            try:
                await gh.await_maybe(deleter(run_id))
            except Exception:
                return


async def _delete_assistant_conversation(store: Any, user_id: int, session_id: str) -> None:
    normalized = (session_id or "").strip()
    if store is None or not normalized:
        raise FileNotFoundError("assistant session not found")
    try:
        await _sub(store, "assistant", ("delete_assistant_session", "DeleteAssistantSession"), user_id, normalized)
    except Exception as exc:
        raise FileNotFoundError("assistant session not found") from exc


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "AssistantConversationCleanupMixin",
    "conversation_issue_delivered",
    "register_routes",
]