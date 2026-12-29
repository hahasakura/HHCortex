"""Conversation workspace/SOP binding helpers."""

from __future__ import annotations

import contextvars
import logging
from typing import Any

from . import gin_helpers as gh

logger = logging.getLogger(__name__)

CHAT_SESSION_HEADER = "X-AgentFlow-Chat-Session"
_CONVERSATION_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hhcortex_conversation_session", default=""
)


def with_conversation_session(ctx: Any, session_id: str) -> Any:
    session_id = str(session_id or "").strip()
    if session_id == "":
        return ctx
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["conversationSession"] = session_id
        return out
    if ctx is None:
        _CONVERSATION_VAR.set(session_id)
        return ctx
    try:
        ctx.conversation_session = session_id
        return ctx
    except Exception:
        _CONVERSATION_VAR.set(session_id)
        return ctx


def conversation_session_token(session_id: str) -> Any:
    """Set the conversation session context var and return a reset token."""
    session_id = str(session_id or "").strip()
    if session_id == "":
        return None
    return _CONVERSATION_VAR.set(session_id)


def reset_conversation_session(token: Any) -> None:
    if token is not None:
        _CONVERSATION_VAR.reset(token)


def _conversation_from(ctx: Any) -> str:
    if isinstance(ctx, dict):
        value = ctx.get("conversationSession")
        if value:
            return str(value)
    if ctx is not None:
        value = getattr(ctx, "conversation_session", "")
        if value:
            return str(value)
    return _CONVERSATION_VAR.get()


def _repo_of(d: Any) -> Any:
    return getattr(d, "repo", None) or getattr(d, "store", None)


def _run_is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace

        return run_is_workspace(run)
    except Exception:
        return getattr(run, "kind", "") == "workspace"


def _run_is_personal_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_personal_workspace

        return run_is_personal_workspace(run)
    except Exception:
        return False


def _run_historical_group(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_historical_group

        return run_historical_group(run)
    except Exception:
        return False


def _terminal_run_status(status: str) -> bool:
    try:
        from hhcortex.domain.run_eval import terminal_run_status

        return terminal_run_status(status)
    except Exception:
        return (status or "").strip() in ("succeeded", "failed", "cancelled")


async def _assistant_storage_owner(store: Any, session_id: str, fallback: int) -> int:
    for name in ("shared_assistant_session", "project_assistant_session"):
        fn = getattr(store, name, None)
        if not callable(fn):
            continue
        try:
            session = await gh.await_maybe(fn(session_id))
        except Exception:
            session = None
        if session is not None:
            uid = int(getattr(session, "user_id", 0) or 0)
            if uid:
                return uid
    return fallback


def _header(request: Any, name: str, default: str = "") -> str:
    return gh.header(request, name, default)


async def request_conversation(
    d: Any, request: Any, user_id: int, project_id: str
) -> Any:
    """Return the ordinary conversation of projectID a request was made from."""
    ctx = getattr(request, "scope", None) if not isinstance(request, dict) else None
    session_id = ""
    if request is not None and hasattr(request, "state"):
        try:
            session_id = _conversation_from(request.state)
        except Exception:
            session_id = ""
    if not session_id and ctx is not None:
        session_id = _conversation_from(ctx)
    if not session_id:
        session_id = _conversation_from(request)
    if not session_id:
        session_id = _header(request, CHAT_SESSION_HEADER, "").strip()
    if session_id == "" or not user_id:
        return None
    repo = _repo_of(d)
    if repo is None:
        return None
    owner = await _assistant_storage_owner(repo, session_id, int(user_id))
    session = await gh.await_maybe(repo.assistant_session(owner, session_id))
    if session is None:
        return None
    if getattr(session, "shared", False) or getattr(session, "run_id", "") != "":
        return None
    if getattr(session, "project_id", "") != project_id:
        return None
    return session


async def dispatch_conversation_workspace(d: Any, request: Any, user_id: int, project_id: str) -> str:
    if project_id == "":
        return ""
    session = await request_conversation(d, request, user_id, project_id)
    if session is None or getattr(session, "workspace_run_id", "") == "" or getattr(session, "archived", False):
        return ""
    repo = _repo_of(d)
    run = await gh.await_maybe(repo.run_state(session.workspace_run_id))
    if run is None or not _run_is_workspace(run) or not conversation_may_bind(session, run, project_id):
        return ""
    return str(getattr(run, "id", ""))


async def link_dispatching_conversation(d: Any, request: Any, user_id: int, issue: Any) -> None:
    session = await request_conversation(d, request, user_id, getattr(issue, "project_id", ""))
    if session is None or getattr(session, "issue_id", "") != "":
        return
    repo = _repo_of(d)
    fn = getattr(repo, "link_assistant_session_issue", None)
    if not callable(fn):
        return
    try:
        await gh.await_maybe(fn(int(session.user_id), session.id, getattr(issue, "id", "")))
    except Exception as exc:
        logger.warning(
            "link conversation %s to dispatched issue %s: %s",
            getattr(session, "id", ""),
            getattr(issue, "id", ""),
            exc,
        )


def borrowable_sop_run(run: Any, project_id: str) -> bool:
    """Whether a top-level LOOP run of projectID can lend its workspace."""
    if project_id == "" or not getattr(run, "id", ""):
        return False
    if _run_is_workspace(run) or _run_historical_group(run):
        return False
    ec = getattr(run, "execution_context", None)
    return (
        str(getattr(ec, "parent_run_id", "") or "") == ""
        and str(getattr(ec, "project_id", "") or "") == project_id
    )


def own_workspace_run_ids(conv: Any) -> list[str]:
    ids = list(getattr(conv, "own_workspace_run_ids", None) or [])
    workspace_run_id = str(getattr(conv, "workspace_run_id", "") or "")
    if workspace_run_id and workspace_run_id not in ids:
        ids.append(workspace_run_id)
    return ids


def conversation_may_bind(conv: Any, run: Any, project_id: str) -> bool:
    ec = getattr(run, "execution_context", None)
    if _run_is_personal_workspace(run) and (
        str(getattr(conv, "project_id", "") or "") != ""
        or bool(getattr(conv, "shared", False))
        or str(getattr(conv, "run_id", "") or "") != ""
        or int(getattr(conv, "user_id", 0) or 0) <= 0
        or int(getattr(conv, "user_id", 0) or 0) != int(getattr(ec, "responsible_user_id", 0) or 0)
    ):
        return False
    if _run_is_workspace(run):
        return (
            str(getattr(ec, "project_id", "") or "") == project_id
            and not _terminal_run_status(str(getattr(run, "status", "") or ""))
            and str(getattr(run, "id", "")) in own_workspace_run_ids(conv)
        )
    return borrowable_sop_run(run, project_id)


async def sop_workspace_read_only(d: Any, request: Any, conv: Any, project_id: str, user_id: int) -> bool:
    repo = _repo_of(d)
    run = await gh.await_maybe(repo.run_state(getattr(conv, "workspace_run_id", "")))
    if run is None or _run_is_workspace(run):
        return False
    try:
        from . import project_access as pa

        server = getattr(d, "server", d)
        allowed = await pa.project_writer_allowed(request, server, project_id, user_id)
    except Exception:
        allowed = True
    return not allowed


async def load_turn_workspace(d: Any, session: Any, conv: Any) -> None:
    """Start a conversation turn in the workspace the conversation is bound to."""
    workspace_mu = getattr(session, "workspace_mu", None)
    if workspace_mu is not None and hasattr(workspace_mu, "__enter__"):
        with workspace_mu:
            await _load_turn_workspace_locked(d, session, conv)
        return
    await _load_turn_workspace_locked(d, session, conv)


async def _load_turn_workspace_locked(d: Any, session: Any, conv: Any) -> None:
    try:
        session.workspace_run_id = ""
    except Exception:
        pass
    repo = _repo_of(d)
    fn = getattr(repo, "run_state", None)
    run = None
    if callable(fn):
        try:
            run = await gh.await_maybe(fn(getattr(conv, "workspace_run_id", "")))
        except Exception:
            run = None
    if run is not None and conversation_may_bind(conv, run, str(getattr(session, "project_id", "") or "")):
        try:
            session.workspace_run_id = getattr(run, "id", "")
        except Exception:
            pass


def last_message_references(messages: list[Any]) -> list[Any]:
    if not messages:
        return []
    return list(getattr(messages[-1], "references", None) or [])


async def turn_issues(
    d: Any, project_id: str, linked_issue_id: str, refs: list[Any]
) -> list[Any]:
    ids: list[str] = []
    for ref in refs or []:
        if getattr(ref, "type", "") == "issue":
            ids.append(str(getattr(ref, "id", "")))
    if linked_issue_id:
        ids.append(linked_issue_id)
    repo = _repo_of(d)
    fn = getattr(repo, "issue", None)
    issues: list[Any] = []
    seen: set[str] = set()
    for issue_id in ids:
        if issue_id in seen or not callable(fn):
            continue
        issue = await gh.await_maybe(fn(issue_id))
        if issue is not None and getattr(issue, "project_id", "") == project_id:
            seen.add(issue_id)
            issues.append(issue)
    return issues


async def issue_sop_run(d: Any, project_id: str, issue_id: str) -> Any:
    repo = _repo_of(d)
    fn = getattr(repo, "latest_issue_sop_run", None)
    if not callable(fn):
        return None
    run = await gh.await_maybe(fn(issue_id))
    if run is not None and borrowable_sop_run(run, project_id):
        return run
    return None


withConversationSession = with_conversation_session
requestConversation = request_conversation
dispatchConversationWorkspace = dispatch_conversation_workspace
linkDispatchingConversation = link_dispatching_conversation
borrowableSOPRun = borrowable_sop_run
ownWorkspaceRunIDs = own_workspace_run_ids
conversationMayBind = conversation_may_bind
sopWorkspaceReadOnly = sop_workspace_read_only
loadTurnWorkspace = load_turn_workspace
lastMessageReferences = last_message_references
turnIssues = turn_issues
issueSOPRun = issue_sop_run


def register_routes(server: Any) -> None:
    return


__all__ = [
    "CHAT_SESSION_HEADER",
    "borrowable_sop_run",
    "conversation_may_bind",
    "dispatch_conversation_workspace",
    "issue_sop_run",
    "last_message_references",
    "link_dispatching_conversation",
    "load_turn_workspace",
    "own_workspace_run_ids",
    "register_routes",
    "request_conversation",
    "sop_workspace_read_only",
    "turn_issues",
    "with_conversation_session",
]