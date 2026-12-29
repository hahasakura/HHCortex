"""Shared LOOP run conversation views."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from . import gin_helpers as gh
from .assistant_preferences import current_user, handler_repo, repo_call

ASSISTANT_CLOCK = timezone(timedelta(hours=8), name="Asia/Shanghai")
RUN_HEADLINE_RUNES = 60
RUN_KIND_WORKSPACE = "workspace"
FREE_COLLABORATION_WORKFLOW_ID = "free-collaboration"
CONVERSATION_WORKSPACE_WORKFLOW_ID = "conversation-workspace"
EXECUTION_MODE_CLOUD = "cloud"
EXECUTION_MODE_RUNNER = "runner"


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def root_run_conversation(item: Any) -> bool:
    return (
        bool(_get(item, "shared", default=False))
        and str(_get(item, "run_id", "runID", "") or "").strip() != ""
        and not str(_get(item, "id", default="") or "").startswith("sop-branch-")
    )


def _session_wire(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    to_wire = getattr(item, "to_wire", None)
    if callable(to_wire):
        return dict(to_wire())
    return dict(gh._wire_value(item))


def run_session_status_label(status: str) -> str:
    return {
        "running": "运行中",
        "waiting": "待处理",
        "succeeded": "已完成",
        "failed": "运行失败",
        "cancelled": "已取消",
        "pending": "排队中",
        "queued": "排队中",
    }.get(status, "")


def run_headline(text: str) -> str:
    for line in (text or "").split("\n"):
        stripped = line.strip().lstrip("#>*-•· \t")
        stripped = " ".join(stripped.replace("**", "").split())
        if not stripped:
            continue
        if len(stripped) > RUN_HEADLINE_RUNES:
            return stripped[:RUN_HEADLINE_RUNES].strip() + "…"
        return stripped
    return ""


def _as_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def run_started_label(value: Any) -> str:
    dt = _as_dt(value)
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    local = dt.astimezone(ASSISTANT_CLOCK)
    return f"{local.month}月{local.day}日 {local.hour:02d}:{local.minute:02d}"


def _run_started_seconds(value: Any) -> str:
    dt = _as_dt(value)
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    local = dt.astimezone(ASSISTANT_CLOCK)
    return f"{local.month}月{local.day}日 {local.hour:02d}:{local.minute:02d}:{local.second:02d}"


def short_workflow_name(name: str) -> str:
    name = (name or "").strip()
    for suffix in ("（HHCortex / 慧核）", "(HHCortex / 慧核)", "（慧核）", "(慧核)", "（HHCortex）", "(HHCortex)"):
        if name.endswith(suffix):
            name = name[: -len(suffix)].strip()
    for suffix in (" LOOP", " SOP"):
        if name.endswith(suffix):
            return name[: -len(suffix)].strip()
    return name


def sop_run(meta: Any) -> bool:
    kind = str(_get(meta, "kind", default="") or "")
    workflow_id = str(_get(meta, "workflow_id", "workflowID", "") or "")
    return kind != RUN_KIND_WORKSPACE and workflow_id not in (
        FREE_COLLABORATION_WORKFLOW_ID,
        CONVERSATION_WORKSPACE_WORKFLOW_ID,
    )


def run_task_title(meta: Any, issue: Any) -> str:
    title = run_headline(str(_get(issue, "title", default="") or ""))
    if title:
        number = int(_get(issue, "number", default=0) or 0)
        return f"#{number} {title}" if number > 0 else title
    return run_headline(str(_get(meta, "input", default="") or ""))


def run_session_display_title(meta: Any, issue: Any) -> str:
    title = run_task_title(meta, issue)
    if title:
        return title
    sop = short_workflow_name(str(_get(meta, "workflow_name", "workflowName", "") or "")) or "LOOP 运行"
    started = run_started_label(_get(meta, "created_at", "createdAt", None))
    return f"{sop} · {started}" if started else sop


async def _store_call(handler: Any, attr: str, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    repo = handler_repo(handler)
    targets = []
    if repo is not None:
        targets.append(getattr(repo, attr, None))
        targets.append(repo)
        targets.append(getattr(repo, "assistant", None))
    for target in targets:
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                return await gh.await_maybe(fn(*args))
    return default


async def _run_metas(handler: Any, run_ids: list[str]) -> dict[str, Any]:
    if not run_ids:
        return {}
    value = await _store_call(handler, "runs", ("sidebar_run_metas", "SidebarRunMetas"), run_ids, default={})
    return value or {}


async def _message_counts(handler: Any, session_ids: list[str]) -> dict[str, int]:
    if not session_ids:
        return {}
    value = await _store_call(handler, "assistant", ("assistant_session_message_counts", "AssistantSessionMessageCounts"), session_ids, default={})
    return value or {}


async def _issue_identities(handler: Any, issue_ids: list[str]) -> dict[str, Any]:
    if not issue_ids:
        return {}
    repo = handler_repo(handler)
    value = None
    if repo is not None:
        issues = getattr(repo, "issues", None)
        for target in (issues, repo):
            if target is None:
                continue
            fn = getattr(target, "issue_sidebar_identities", None) or getattr(target, "IssueSidebarIdentities", None)
            if callable(fn):
                value = await gh.await_maybe(fn(issue_ids))
                break
    if value is None:
        try:
            value = await _store_call(handler, "issues", ("issue_sidebar_identities",), issue_ids, default={})
        except Exception:
            value = {}
    return value or {}


def _apply_run_meta(view: dict[str, Any], meta: Any, issue: Any, message_count: int, counted: bool) -> None:
    is_sop = sop_run(meta)
    if is_sop:
        status = str(_get(meta, "status", default="") or "")
        view["runStatus"] = status
        label = run_session_status_label(status)
        if label:
            view["runStatusLabel"] = label
        sop_name = short_workflow_name(str(_get(meta, "workflow_name", "workflowName", "") or ""))
        if sop_name:
            view["sopName"] = sop_name
    if counted:
        view["messageCount"] = message_count
    if not bool(view.get("titleEdited")) and not bool(view.get("titleGenerated")):
        if is_sop:
            view["displayTitle"] = run_session_display_title(meta, issue)
        else:
            view["displayTitle"] = run_task_title(meta, issue)
    if not view.get("participants"):
        uid = int(_get(meta, "responsible_user_id", "responsibleUserID", 0) or 0)
        if not uid:
            uid = int(view.get("userId", 0) or 0)
        if uid:
            view["participants"] = [{"id": uid}]


def _with_part(title: str, part: str) -> str:
    if not part or part in title:
        return title
    return title + " · " + part


def _disambiguate(views: list[dict[str, Any]], metas: dict[str, Any]) -> None:
    def derived(v: dict[str, Any]) -> bool:
        return bool(v.get("displayTitle")) and not v.get("titleEdited") and not v.get("titleGenerated")

    steps = []

    def step_sop(title: str, meta: Any) -> str:
        if not sop_run(meta):
            return title
        return _with_part(title, short_workflow_name(str(_get(meta, "workflow_name", "workflowName", "") or "")))

    def step_started(title: str, meta: Any) -> str:
        return _with_part(title, run_started_label(_get(meta, "created_at", "createdAt", None)))

    def step_seconds(title: str, meta: Any) -> str:
        minute = run_started_label(_get(meta, "created_at", "createdAt", None))
        if not minute or not title.endswith(minute):
            return title
        return title[: -len(minute)] + _run_started_seconds(_get(meta, "created_at", "createdAt", None))

    steps.extend([step_sop, step_started, step_seconds])
    for step in steps:
        taken: dict[str, int] = {}
        for view in views:
            if derived(view):
                title = str(view.get("displayTitle", ""))
                taken[title] = taken.get(title, 0) + 1
        for view in views:
            if derived(view):
                title = str(view.get("displayTitle", ""))
                if taken.get(title, 0) > 1:
                    meta = metas.get(str(view.get("runId", "") or ""))
                    view["displayTitle"] = step(title, meta)


async def decorate_run_sessions(handler: Any, items: list[Any]) -> list[dict[str, Any]]:
    run_ids: list[str] = []
    session_ids: list[str] = []
    for item in items:
        if not root_run_conversation(item):
            continue
        run_ids.append(str(_get(item, "run_id", "runID", "") or ""))
        session_ids.append(str(_get(item, "id", default="") or ""))
    metas = await _run_metas(handler, run_ids)
    counts = await _message_counts(handler, session_ids)
    issue_ids = [str(_get(meta, "issue_id", "issueID", "") or "").strip() for meta in metas.values()]
    issue_ids = [value for value in issue_ids if value]
    issues = await _issue_identities(handler, issue_ids)
    views: list[dict[str, Any]] = []
    for item in items:
        view = _session_wire(item)
        run_id = str(_get(item, "run_id", "runID", "") or "")
        meta = metas.get(run_id)
        if meta is not None and root_run_conversation(item):
            issue_id = str(_get(meta, "issue_id", "issueID", "") or "")
            message_count, counted = counts.get(str(_get(item, "id", default="") or ""), (0, False)) if isinstance(counts.get(str(_get(item, "id", default="") or "")), tuple) else (counts.get(str(_get(item, "id", default="") or ""), 0), str(_get(item, "id", default="") or "") in counts)
            _apply_run_meta(view, meta, issues.get(issue_id), int(message_count or 0), bool(counted))
        views.append(view)
    _disambiguate(views, metas)
    return views


async def decorate_run_session_view(handler: Any, item: Any) -> dict[str, Any]:
    view = _session_wire(item)
    if not root_run_conversation(item):
        return view
    run_id = str(_get(item, "run_id", "runID", "") or "")
    session_id = str(_get(item, "id", default="") or "")
    metas = await _run_metas(handler, [run_id])
    counts = await _message_counts(handler, [session_id])
    meta = metas.get(run_id)
    if meta is None:
        return view
    issue_id = str(_get(meta, "issue_id", "issueID", "") or "").strip()
    issues = await _issue_identities(handler, [issue_id]) if issue_id else {}
    count_val = counts.get(session_id)
    if isinstance(count_val, tuple):
        count, counted = count_val[0], bool(count_val[1])
    else:
        count, counted = count_val or 0, session_id in counts
    _apply_run_meta(view, meta, issues.get(issue_id), int(count or 0), bool(counted))
    return view


def _legacy_conversation_scope(handler: Any, request: Any, session_id: str, run_id: str, project_id: str, user_id: int) -> Any:
    async def _impl() -> tuple[int, bool, Exception | None]:
        try:
            return (int(user_id), False, None)
        except Exception as exc:
            return (0, False, exc)

    return _impl()


class AssistantSessionRunsMixin:
    async def conversation_scope(self, request: Any, session_id: str, run_id: str = "", project_id: str = "", user_id: int = 0) -> tuple[int, bool, Exception | None]:
        try:
            from .assistant_native_approval import conversation_scope as native_scope

            owner, _shared = await native_scope(self, request, session_id, run_id, project_id, user_id)
            return owner, _shared, None
        except Exception as exc:
            if isinstance(exc, TypeError):
                owner, shared = _identity_scope(user_id)
                return owner, shared, None
            return 0, False, exc

    async def conversation_read_scope(self, request: Any, session_id: str, user_id: int) -> tuple[int, bool, bool, Exception | None]:
        owner, shared, err = await self.conversation_scope(request, session_id, "", "", user_id)
        if err is None:
            return owner, shared, False, None
        project_session = await repo_call(self, ("project_assistant_session", "ProjectAssistantSession"), session_id, default=None)
        if project_session is not None:
            refs = _get(project_session, "knowledge_refs", "knowledgeRefs", []) or []
            restricted = bool(_get(project_session, "knowledge_restricted", "knowledgeRestricted", False))
            if not refs and not restricted:
                return int(_get(project_session, "user_id", "userID", 0) or 0), True, True, None
        return 0, False, False, err

    async def run_conversation(self, request: Any) -> Any:
        user = await current_user(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        params = getattr(getattr(request, "state", None), "path_params", {}) or {}
        run_id = params.get("id", "")
        run = await _store_call(self, "runs", ("run_state", "RunState"), run_id, default=None)
        if run is None:
            return gh.json_response({"error": "运行不存在"}, 404)
        execution = _get(run, "execution_context", "executionContext", None)
        project = str(_get(execution, "project_id", "projectID", "") or "") if execution is not None else ""
        if not project:
            return gh.json_response({"error": "运行未绑定项目，不能创建共享会话"}, 403)
        try:
            from .assistant_preferences import _project_allowed

            allowed = await _project_allowed(self, request, project, user.id)
        except Exception:
            allowed = False
        if not allowed:
            return gh.json_response({"error": "无权访问项目"}, 403)
        snapshot = _get(run, "workflow_snapshot", "workflowSnapshot", None)
        title = str(_get(snapshot, "name", default="") or "") if snapshot is not None else ""
        if not title:
            title = str(_get(run, "workflow_id", "workflowID", "") or "")
        pool = str(_get(execution, "execution_mode", "executionMode", "") or "")
        runner_id = str(_get(execution, "execution_runner_id", "executionRunnerID", "") or "")
        if pool != EXECUTION_MODE_RUNNER:
            pool = EXECUTION_MODE_CLOUD
        from hhcortex.domain.models import AssistantExecutionTarget

        target = AssistantExecutionTarget(pool=pool, runner_id=runner_id)
        try:
            session = await _store_call(
                self,
                "assistant",
                ("ensure_run_assistant_session", "EnsureRunAssistantSession"),
                run_id,
                project,
                title,
                user.id,
                target,
            )
        except Exception:
            return gh.json_response({"error": "读取共享会话失败"}, 500)
        if session is None:
            return gh.json_response({"error": "读取共享会话失败"}, 500)
        issue_id = str(_get(execution, "issue_id", "issueID", "") or "") if execution is not None else ""
        if issue_id:
            try:
                session.issue_id = issue_id
            except Exception:
                pass
        payload = self.sanitize_assistant_session_for_viewer(session, user.id)
        return gh.json_response(payload, 200, {"Cache-Control": "no-store"})

    def sanitize_assistant_session_for_viewer(self, session: Any, viewer_id: int) -> Any:
        try:
            from .assistant_proposals import sanitize_session_for_viewer

            return sanitize_session_for_viewer(session, viewer_id)
        except Exception:
            if hasattr(session, "to_wire"):
                return session.to_wire()
            return session


def _identity_scope(user_id: int) -> tuple[int, bool]:
    return int(user_id), False


def _route_proxy(server: Any, method: str) -> Any:
    async def endpoint(request: Any) -> Any:
        handler = server.handlers.get("assistant")
        if handler is None:
            from .assistant import AssistantHandlers

            handler = AssistantHandlers(server)
            server.handlers["assistant"] = handler
            server.assistant = handler
        return await getattr(handler, method)(request)

    return endpoint


def register_routes(server: Any) -> None:
    server.add_route("GET", "/api/runs/:id/conversation", _route_proxy(server, "run_conversation"))


__all__ = [
    "AssistantSessionRunsMixin",
    "decorate_run_session_view",
    "decorate_run_sessions",
    "register_routes",
    "root_run_conversation",
    "run_headline",
    "run_session_status_label",
    "short_workflow_name",
    "sop_run",
]