"""Conversation requirement linking and delivery MR bookkeeping."""

from __future__ import annotations

import time
from dataclasses import dataclass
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


def _set(obj: Any, *names: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[names[0]] = value
        return
    for name in names:
        if hasattr(obj, name):
            setattr(obj, name, value)
            return
    setattr(obj, names[-1], value)


def _truncate_runes(value: str, limit: int) -> str:
    try:
        from hhcortex.domain._util import truncate_runes

        return truncate_runes(value, limit)
    except Exception:
        return value[:limit]


def _run_is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace

        return bool(run_is_workspace(run))
    except Exception:
        return str(_get(run, "kind", "Kind", default="")) in {"workspace", "conversation_workspace"}


def _issue_completed(issue: Any) -> bool:
    try:
        from hhcortex.domain.issue import issue_completed

        return bool(issue_completed(issue))
    except Exception:
        status = str(_get(issue, "status", "Status", default="")).strip().lower()
        return status in {"done", "completed", "closed"}


def _run_repository_contexts(run: Any) -> list[Any]:
    try:
        from hhcortex.domain.run import run_repository_contexts

        return list(run_repository_contexts(run))
    except Exception:
        value = _get(run, "repositories", "Repositories", default=None) or []
        if isinstance(value, dict):
            return list(value.values())
        return list(value)


@dataclass
class ConversationRequirement:
    title: str = ""
    description: str = ""

    @property
    def Title(self) -> str:
        return self.title

    @property
    def Description(self) -> str:
        return self.description


def conversation_requirement_issue(session: Any, run: Any, conv: Any, requirement: ConversationRequirement) -> Any:
    try:
        from hhcortex.domain.models import Issue, IssueOperation

        issue = Issue(
            id=f"issue-{time.time_ns()}",
            project_id=str(_get(session, "project_id", "ProjectID", default="") or ""),
            title=_truncate_runes(requirement.title or "", 200),
            description=requirement.description or "",
            status="in_progress",
            priority="medium",
            kind="requirement",
            source="local",
            automation_state="ignored",
            assignee_user_id=int(_get(session, "user_id", "UserID", default=0) or 0),
            conversation_session_id=str(_get(session, "chat_session_id", "ChatSessionID", default="") or ""),
        )
        repository_ids: list[str] = []
        for context in _run_repository_contexts(run):
            repo_id = str(_get(context, "repository_id", "RepositoryID", default="") or "")
            if repo_id:
                repository_ids.append(repo_id)
        issue.repository_ids = repository_ids
        if repository_ids:
            issue.repository_id = repository_ids[0]
        user = _get(session, "user", "User", default=None)
        actor = str(_get(user, "chinese_name", "ChineseName", default="") or "").strip()
        if not actor:
            actor = str(_get(user, "login_name", "LoginName", default="") or "")
        run_id = str(_get(run, "id", "ID", default="") or "")
        detail = "对话中识别为需求并创建，在对话工作区 " + run_id + " 直接改代码"
        title = str(_get(conv, "title", "Title", default="") or "").strip()
        if title:
            detail = "对话「" + _truncate_runes(title, 40) + "」中识别为需求并创建，在对话工作区 " + run_id + " 直接改代码"
        operation = IssueOperation(
            at=None,
            actor=actor,
            actor_user_id=int(_get(session, "user_id", "UserID", default=0) or 0),
            action="create",
            detail=detail,
        )
        issue.operations = list(getattr(issue, "operations", None) or [])
        issue.operations.append(operation)
        return issue
    except Exception:
        return {
            "id": f"issue-{time.time_ns()}",
            "projectId": _get(session, "project_id", "ProjectID", default=""),
            "title": _truncate_runes(requirement.title or "", 200),
            "description": requirement.description or "",
            "status": "in_progress",
            "priority": "medium",
            "kind": "requirement",
            "source": "local",
            "automationState": "ignored",
            "assigneeUserId": _get(session, "user_id", "UserID", default=0),
            "conversationSessionId": _get(session, "chat_session_id", "ChatSessionID", default=""),
        }


async def _sub(store: Any, attr: str, names: tuple[str, ...], *args: Any) -> Any:
    if store is None:
        return None
    target = getattr(store, attr, None) or store
    for name in names:
        fn = getattr(target, name, None)
        if callable(fn):
            return await gh.await_maybe(fn(*args))
    return None


def _parse_repository_url(raw: str) -> Any:
    try:
        from hhcortex.domain.project import parse_repository_url

        return parse_repository_url(raw)
    except Exception:
        return None


def repository_for_mr_project(repositories: list[Any], project: str) -> tuple[Any, bool]:
    for repo in repositories or []:
        for raw in (
            str(_get(repo, "clone_url", "CloneURL", default="") or ""),
            str(_get(repo, "web_url", "WebURL", default="") or ""),
        ):
            info = _parse_repository_url(raw)
            if info is not None and str(_get(info, "project", "Project", default="")).lower() == project.lower():
                return repo, True
    return None, False


class AssistantConversationIssueMixin:
    """Conversation requirement helpers attached to AssistantHandlers."""

    async def open_conversation_issue(self, project_id: str, issue_id: str) -> Any:
        issue_id = (issue_id or "").strip()
        if not issue_id:
            return None
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        issue = await _sub(store, "issues", ("issue", "Issue"), issue_id)
        if issue is None:
            return None
        if str(_get(issue, "project_id", "ProjectID", default="")) != project_id:
            return None
        if _issue_completed(issue) or str(_get(issue, "status", "Status", default="")).lower() == "cancelled":
            return None
        return issue

    async def link_conversation_requirement(
        self,
        session: Any,
        run: Any,
        requirement: Any,
        prefer_session: bool,
    ) -> tuple[Any, bool, BaseException | None]:
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        project_id = str(_get(session, "project_id", "ProjectID", default="") or "")
        run_id = str(_get(run, "id", "ID", default="") or "")
        execution = _get(run, "execution_context", "ExecutionContext", default=None)
        if not _run_is_workspace(run) or str(_get(execution, "project_id", "ProjectID", default="")) != project_id:
            issue = await _sub(store, "issues", ("issue", "Issue"), str(_get(execution, "issue_id", "IssueID", default="")))
            return issue, False, None
        current = await _sub(store, "runs", ("run_state", "RunState"), run_id)
        if current is not None:
            run = current
            execution = _get(run, "execution_context", "ExecutionContext", default=None)
        existing_issue_id = str(_get(execution, "issue_id", "IssueID", default="") or "")
        if existing_issue_id:
            issue = await _sub(store, "issues", ("issue", "Issue"), existing_issue_id)
            if issue is not None:
                return issue, False, None
        conv = None
        chat_session_id = str(_get(session, "chat_session_id", "ChatSessionID", default="") or "")
        chat_owner_id = int(_get(session, "chat_owner_id", "ChatOwnerID", default=0) or 0)
        if chat_session_id:
            conv = await _sub(store, "assistant", ("assistant_session", "AssistantSession"), chat_owner_id, chat_session_id)
        title = str(_get(requirement, "title", "Title", default="") or "")
        description = str(_get(requirement, "description", "Description", default="") or "")
        if not title or prefer_session:
            conv_issue_id = str(_get(conv, "issue_id", "IssueID", default="")) if conv is not None else ""
            issue = await self.open_conversation_issue(project_id, conv_issue_id)
            if issue is not None:
                linked = await _sub(
                    store,
                    "runs",
                    ("link_conversation_run_issue", "LinkConversationRunIssue"),
                    run_id,
                    str(_get(issue, "id", "ID", default="")),
                )
                if not linked:
                    return issue, False, None
                return issue, False, None
        if not title:
            return None, False, None
        issue = conversation_requirement_issue(session, run, conv, ConversationRequirement(title, description))
        try:
            await _sub(store, "issues", ("put_issue", "PutIssue"), issue)
        except Exception as exc:
            return None, False, exc
        try:
            await _sub(
                store,
                "runs",
                ("link_conversation_run_issue", "LinkConversationRunIssue"),
                run_id,
                str(_get(issue, "id", "ID", default="")),
            )
        except Exception as exc:
            return issue, True, exc
        if chat_session_id and chat_owner_id != 0:
            try:
                await _sub(
                    store,
                    "assistant",
                    ("link_assistant_session_issue", "LinkAssistantSessionIssue"),
                    chat_owner_id,
                    chat_session_id,
                    str(_get(issue, "id", "ID", default="")),
                )
            except Exception:
                pass
        stored = await _sub(store, "issues", ("issue", "Issue"), str(_get(issue, "id", "ID", default="")))
        return (stored if stored is not None else issue), True, None

    async def record_conversation_mrs(self, issue_id: str, delivered: list[Any], repositories: list[Any]) -> None:
        issue_id = (issue_id or "").strip()
        if not issue_id:
            return
        store = getattr(self, "repo", None) or getattr(self, "store", None)
        mrs: list[Any] = []
        for item in delivered:
            url = str(_get(item, "url", "URL", default="") or "")
            try:
                from hhcortex.domain.mr import parse_delivery_mr_url

                parsed = parse_delivery_mr_url(url)
            except Exception:
                parsed = None
            if not parsed or len(parsed) < 4 or not parsed[3]:
                continue
            project, iid, normalized_url = str(parsed[0]), int(parsed[1]), str(parsed[2])
            try:
                from hhcortex.domain.models import DeliveryMR

                mr = DeliveryMR(
                    repository=str(_get(item, "repository", "Repository", default="") or ""),
                    project=project,
                    iid=iid,
                    url=normalized_url,
                    state="opened",
                    target_branch=str(_get(item, "target_branch", "TargetBranch", default="") or ""),
                )
            except Exception:
                mr = {
                    "repository": _get(item, "repository", "Repository", default=""),
                    "project": project,
                    "iid": iid,
                    "url": normalized_url,
                    "state": "opened",
                    "targetBranch": _get(item, "target_branch", "TargetBranch", default=""),
                }
            repo, ok = repository_for_mr_project(repositories, project)
            if ok and repo is not None:
                _set(mr, "repository_id", "RepositoryID", value=_get(repo, "id", "ID", default=""))
                if not _get(mr, "repository", "Repository", default=""):
                    _set(mr, "repository", "Repository", value=_get(repo, "name", "Name", default=""))
            if not _get(mr, "repository", "Repository", default=""):
                _set(mr, "repository", "Repository", value=project)
            await _sub(
                store,
                "delivery",
                ("ensure_mr_delivery_state", "EnsureMRDeliveryState"),
                project,
                iid,
                normalized_url,
                issue_id,
            )
            await _sub(
                store,
                "delivery",
                ("set_mr_delivery_registered_by", "SetMRDeliveryRegisteredBy"),
                project,
                iid,
                int(_get(item, "registered_by", "RegisteredBy", default=0) or 0),
            )
            mrs.append(mr)
        if not mrs:
            return

        def _patch(issue: Any) -> None:
            existing: list[Any] = []
            for candidate in list(_get(issue, "delivery_mrs", "DeliveryMRs", default=[]) or []):
                existing.append(candidate)
            single = _get(issue, "delivery_mrurl", "DeliveryMRURL", default="")
            existing_urls = {
                str(_get(item, "url", "URL", default="")) for item in existing if item is not None
            }
            if single:
                existing_urls.add(str(single))
            for mr in mrs:
                url = str(_get(mr, "url", "URL", default=""))
                if url not in existing_urls:
                    existing.append(mr)
                    existing_urls.add(url)
            _set(issue, "delivery_mrs", "DeliveryMRs", value=existing)
            repo_ids = list(_get(issue, "repository_ids", "RepositoryIDs", default=[]) or [])
            for mr in mrs:
                repo_id = str(_get(mr, "repository_id", "RepositoryID", default="") or "")
                if repo_id and repo_id not in repo_ids:
                    repo_ids.append(repo_id)
            _set(issue, "repository_ids", "RepositoryIDs", value=repo_ids)
            if not str(_get(issue, "repository_id", "RepositoryID", default="") or "") and repo_ids:
                _set(issue, "repository_id", "RepositoryID", value=repo_ids[0])
            if not _issue_completed(issue) and str(_get(issue, "status", "Status", default="")).lower() != "in_review":
                _set(issue, "status", "Status", value="in_review")

        await _sub(store, "issues", ("patch_issue", "PatchIssue"), issue_id, _patch)


async def attribute_conversation_usage(
    deps: Any,
    session: Any,
    model: str,
    usage: Any,
) -> None:
    if session is None:
        return
    try:
        from .assistant_workspace import session_conversation_workspace

        run_id = session_conversation_workspace(session)
    except Exception:
        run_id = str(_get(session, "workspace_run_id", "workspaceRunID", default="") or "")
    if not run_id:
        return
    store = getattr(deps, "repo", None) or getattr(deps, "store", None)
    if usage is not None:
        try:
            await _sub(
                store,
                "runs",
                ("add_conversation_run_usage", "AddConversationRunUsage"),
                run_id,
                model,
                usage,
            )
        except Exception:
            pass
    session_id = str(_get(session, "chat_session_id", "ChatSessionID", default="") or "")
    owner_id = int(_get(session, "chat_owner_id", "ChatOwnerID", default=0) or 0)
    if not session_id or owner_id == 0:
        return
    run = await _sub(store, "runs", ("run_state", "RunState"), run_id)
    execution = _get(run, "execution_context", "ExecutionContext", default=None) if run is not None else None
    if (
        run is None
        or not _run_is_workspace(run)
        or str(_get(execution, "project_id", "ProjectID", default=""))
        != str(_get(session, "project_id", "ProjectID", default=""))
        or not str(_get(execution, "issue_id", "IssueID", default="") or "").strip()
    ):
        return
    conv = await _sub(store, "assistant", ("assistant_session", "AssistantSession"), owner_id, session_id)
    if conv is not None and str(_get(conv, "issue_id", "IssueID", default="") or ""):
        return
    try:
        await _sub(
            store,
            "assistant",
            ("link_assistant_session_issue", "LinkAssistantSessionIssue"),
            owner_id,
            session_id,
            str(_get(execution, "issue_id", "IssueID", default="")),
        )
    except Exception:
        return


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "AssistantConversationIssueMixin",
    "ConversationRequirement",
    "attribute_conversation_usage",
    "conversation_requirement_issue",
    "register_routes",
    "repository_for_mr_project",
]