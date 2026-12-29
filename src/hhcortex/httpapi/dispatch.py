"""Issue dispatch helpers.

Dispatch is shared by the issue route, schedules and bot flows. :class:`DispatchDeps` holds the dependencies; callers can either pass an explicit deps object/store/engine or configure a module default with :func:`configure_dispatch`.
"""

from __future__ import annotations

import contextvars
import copy
import dataclasses
import hashlib
import logging
import time
from typing import Any

from . import gin_helpers as gh

logger = logging.getLogger(__name__)

MAX_DISPATCH_CLARIFICATION_BYTES = 16 << 10

_CLARIFICATION_HEADINGS = (
    "## 慧核 澄清结论",
    "## HHCortex 澄清结论",
    "## AgentFlow 澄清结论",
    "## HHCortex clarification conclusion",
    "## HHCortex clarification conclusion",
)

_BOT_START_ORIGIN: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "hhcortex_httpapi_bot_start_origin", default=None
)


@dataclasses.dataclass
class DispatchRequest:
    """Issue dispatch request value."""

    language: str = ""
    issue_id: str = ""
    workflow_id: str = ""
    schedule_job_id: str = ""
    trigger_origin: str = ""
    workspace_run_id: str = ""
    rerun: bool = False
    trigger_user_id: int = 0
    chat_origin: Any = None
    clarification: str = ""


@dataclasses.dataclass
class DispatchDeps:
    """Minimal dependency bundle for issue dispatch."""

    repo: Any = None
    engine: Any = None
    sync: Any = None
    server: Any = None

    @property
    def store(self) -> Any:
        return self.repo


@dataclasses.dataclass
class IssueDispatchPlan:
    project: Any
    workflow_id: str = ""
    repositories: list[Any] = dataclasses.field(default_factory=list)
    execution: Any = None


_DEFAULT_DEPS: DispatchDeps | None = None


def configure_dispatch(
    deps: Any = None,
    *,
    store: Any = None,
    repo: Any = None,
    engine: Any = None,
    server: Any = None,
) -> DispatchDeps:
    """Set the fallback dependencies used by bare ``dispatch_issue`` calls."""
    global _DEFAULT_DEPS
    resolved_store, resolved_engine, resolved_server = _unpack_deps(
        deps, store=store if store is not None else repo, engine=engine, server=server
    )
    _DEFAULT_DEPS = DispatchDeps(
        repo=resolved_store,
        engine=resolved_engine,
        sync=getattr(deps, "sync", None) or getattr(server, "sync", None),
        server=resolved_server,
    )
    return _DEFAULT_DEPS


def get_dispatch_deps() -> DispatchDeps | None:
    return _DEFAULT_DEPS


def set_dispatch_deps(deps: Any) -> DispatchDeps:
    return configure_dispatch(deps)


def _is_store_like(value: Any) -> bool:
    if value is None or isinstance(value, (str, bytes, int, float, bool)):
        return False
    return hasattr(value, "issues") and hasattr(value, "tasks")


def _unpack_deps(
    d: Any = None,
    *,
    store: Any = None,
    engine: Any = None,
    server: Any = None,
) -> tuple[Any, Any, Any]:
    resolved_store = store
    resolved_engine = engine
    resolved_server = server
    if d is not None:
        if resolved_server is None and hasattr(d, "handlers") and hasattr(d, "store"):
            resolved_server = d
        if resolved_store is None:
            candidate = getattr(d, "repo", None)
            if candidate is None:
                candidate = getattr(d, "store", None)
            if candidate is not None:
                resolved_store = candidate
            elif _is_store_like(d):
                resolved_store = d
        if resolved_engine is None:
            resolved_engine = getattr(d, "engine", None)
    if resolved_server is not None:
        if resolved_store is None:
            resolved_store = getattr(resolved_server, "store", None)
            if resolved_store is None:
                resolved_store = getattr(resolved_server, "repo", None)
        if resolved_engine is None:
            resolved_engine = getattr(resolved_server, "engine", None)
    if _DEFAULT_DEPS is not None:
        if resolved_store is None:
            resolved_store = _DEFAULT_DEPS.repo
        if resolved_engine is None:
            resolved_engine = _DEFAULT_DEPS.engine
        if resolved_server is None:
            resolved_server = _DEFAULT_DEPS.server
    return resolved_store, resolved_engine, resolved_server


@dataclasses.dataclass
class _BotStartContext:
    base: Any
    origin: Any


def with_bot_start_origin(ctx: Any = None, origin: Any = None) -> Any:
    """Mark a dispatch start as requested in an IM conversation."""
    if (
        origin is None
        and ctx is not None
        and not isinstance(ctx, (dict, _BotStartContext))
        and (hasattr(ctx, "conversation_id") or hasattr(ctx, "ConversationID"))
    ):
        # Tolerate a single-argument call carrying only the origin.
        origin = ctx
        ctx = None
    _BOT_START_ORIGIN.set(origin)
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["_hhcortex_bot_start_origin"] = origin
        return out
    if ctx is None:
        return _BotStartContext(None, origin)
    return _BotStartContext(ctx, origin)


def bot_start_origin_from(ctx: Any = None) -> tuple[Any, bool]:
    """Return the bot chat origin attached by :func:`with_bot_start_origin`."""
    if isinstance(ctx, _BotStartContext):
        if ctx.origin is not None:
            return ctx.origin, True
    elif isinstance(ctx, dict) and "_hhcortex_bot_start_origin" in ctx:
        origin = ctx.get("_hhcortex_bot_start_origin")
        if origin is not None:
            return origin, True
    elif ctx is not None and hasattr(ctx, "scope"):
        scope = getattr(ctx, "scope", None)
        state = scope.get("state") if isinstance(scope, dict) else None
        if isinstance(state, dict) and state.get("_hhcortex_bot_start_origin") is not None:
            return state["_hhcortex_bot_start_origin"], True
    origin = _BOT_START_ORIGIN.get()
    if origin is not None:
        return origin, True
    try:
        from hhcortex.domain.models import BotChatOrigin

        return BotChatOrigin(), False
    except Exception:
        return None, False


def _attr(value: Any, name: str, default: Any = "") -> Any:
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


async def _call_method(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        fn = getattr(obj, name, None)
        if callable(fn):
            return await gh.await_maybe(fn(*args))
    return default


def _is_issue_not_found(err: BaseException) -> bool:
    if type(err).__name__ == "IssueNotFoundError":
        return True
    try:
        from hhcortex.repo.issues import IssueNotFoundError

        return isinstance(err, IssueNotFoundError)
    except Exception:
        return False


def _is_workspace_in_use(err: BaseException) -> bool:
    if type(err).__name__ == "WorkspaceInUseError":
        return True
    try:
        from hhcortex.repo.errors import WorkspaceInUseError

        if isinstance(err, WorkspaceInUseError):
            return True
    except Exception:
        pass
    message = str(err)
    return message.startswith("workspace is in use;") or "工作区正在使用或保存" in message


def _lang(language: Any) -> str:
    if language is None:
        return ""
    return str(language)


# --- Branch selection helpers ---


def normalize_issue_base_branch(raw: str) -> str:
    from hhcortex.domain.workflow import valid_git_branch_name

    branch = (raw or "").strip()
    if branch == "":
        return ""
    if not valid_git_branch_name(branch):
        raise ValueError(
            "工作分支名称无效，请填写已有分支名称，例如 feature/my-feature"
        )
    return branch


def issue_shared_branch(branch: str, repository: Any) -> bool:
    branch = (branch or "").strip()
    if branch == "":
        return False
    default_branch = str(_attr(repository, "default_branch", "") or "").strip()
    integrate_branch = str(_attr(repository, "integrate_branch", "") or "").strip()
    for shared in (default_branch, integrate_branch, "master", "main"):
        if branch == shared:
            return True
    return False


def validate_issue_base_branch_repositories(branch: str, repositories: list[Any]) -> None:
    if branch == "":
        return
    if len(repositories) == 0:
        raise ValueError("指定已有工作分支前请先选择代码仓库")
    if len(repositories) > 1:
        raise ValueError(
            "baseBranch 仅支持单个代码仓库；多个仓库请通过 repositoryBranches 分别指定继续开发分支"
        )
    if issue_shared_branch(branch, repositories[0]):
        raise ValueError(
            f"不能直接在共享分支 {branch} 上开发，请填写已有功能分支或留空从配置主分支新建工作分支"
        )


def normalize_issue_repository_branches(issue: Any, repositories: list[Any]) -> None:
    branches_map = getattr(issue, "repository_branches", None)
    if branches_map is None:
        branch = normalize_issue_base_branch(str(getattr(issue, "base_branch", "") or ""))
        issue.base_branch = branch
        validate_issue_base_branch_repositories(branch, repositories)
        return
    bound = {str(_attr(repo, "id", "")): repo for repo in repositories}
    branches: dict[str, str] = {}
    for raw_id in sorted(branches_map):
        raw = str(branches_map[raw_id] or "")
        repository = bound.get(raw_id)
        if repository is None:
            raise ValueError(f"继续开发分支指定了未绑定的代码仓库 {raw_id}")
        try:
            branch = normalize_issue_base_branch(raw)
            validate_issue_base_branch_repositories(branch, [repository])
        except ValueError as err:
            name = str(_attr(repository, "name", "") or "")
            raise ValueError(f"仓库 {name}：{err}") from None
        if branch != "":
            branches[raw_id] = branch
    issue.repository_branches = branches
    issue.base_branch = ""
    if len(repositories) == 1:
        issue.base_branch = branches.get(str(_attr(repositories[0], "id", "")), "")


def legacy_issue_default_branch(branch: str, repository: Any) -> bool:
    return issue_shared_branch(branch, repository)


def repository_run_context(repository: Any) -> Any:
    from hhcortex.domain.models import RepositoryContext

    default_branch = str(_attr(repository, "default_branch", "") or "")
    return RepositoryContext(
        repository_id=str(_attr(repository, "id", "") or ""),
        provider=str(_attr(repository, "provider", "") or ""),
        name=str(_attr(repository, "name", "") or ""),
        gongfeng_project_id=str(_attr(repository, "gongfeng_project_id", "") or ""),
        web_url=str(_attr(repository, "web_url", "") or ""),
        clone_url=str(_attr(repository, "clone_url", "") or ""),
        base_branch=default_branch,
        default_branch=default_branch,
        local_path=str(_attr(repository, "local_path", "") or ""),
        pipeline_project_id=int(_attr(repository, "pipeline_project_id", 0) or 0),
        pipeline_def_id=int(_attr(repository, "pipeline_def_id", 0) or 0),
        pipeline_url_pattern=str(_attr(repository, "pipeline_url_pattern", "") or ""),
    )


def strip_url_credentials(raw: str) -> str:
    try:
        from hhcortex.domain.clone_url import strip_url_credentials as helper

        return helper(raw)
    except Exception:
        return raw


def task_status_from_run(run_status: str) -> str:
    return {
        "queued": "queued",
        "running": "running",
        "waiting": "running",
        "succeeded": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    }.get(run_status, "")


# ---------------------------------------------------------------------------
# Run input building


def _split_after_newline(text: str) -> list[str]:
    out: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        index = text.find("\n", start)
        if index < 0:
            out.append(text[start:])
            break
        out.append(text[start : index + 1])
        start = index + 1
    return out


def split_clarification_description(description: str) -> tuple[str, str]:
    offset = 0
    for line in _split_after_newline(description or ""):
        heading = line.rstrip(" \t\r\n")
        if heading in _CLARIFICATION_HEADINGS:
            return (
                (description or "")[:offset].rstrip(" \t\r\n"),
                (description or "")[offset + len(line) :].strip(),
            )
        offset += len(line)
    return description or "", ""


def issue_run_input(issue: Any, agreed: str = "", language: Any = None) -> tuple[str, Any]:
    from hhcortex.domain.issue import (
        ClarificationReady,
        issue_identity_block_for,
    )
    from hhcortex.domain.models import ClarificationInput

    lang = _lang(language) or "zh"
    description, embedded = split_clarification_description(
        str(getattr(issue, "description", "") or "")
    )
    input_text = str(getattr(issue, "title", "") or "") + "\n\n" + description
    block = issue_identity_block_for(issue, lang)
    if block != "":
        input_text += "\n\n" + block
    clarification = getattr(issue, "clarification", None)
    status = str(getattr(clarification, "status", "") or "")
    ready = status == ClarificationReady or status == ""
    clarified = ""
    if ready:
        summary = str(getattr(clarification, "summary", "") or "").strip()
        if summary == "":
            summary = embedded
        if summary != "":
            clarified = "\n\nClarification summary:\n" + summary
    agreed_clean = (agreed or "").strip()
    if agreed_clean != "":
        clarified += (
            "\n\nClarification agreed with the user in the AI workspace conversation "
            "(the user's answers are part of the requirement; do not ask them again):\n"
            + agreed_clean
        )
    if clarified != "":
        pass
    elif not ready:
        return input_text, ClarificationInput(status="not_ready")
    else:
        return input_text, ClarificationInput(status="missing")
    digest = hashlib.sha256(clarified.encode("utf-8")).digest()
    out = ClarificationInput(status="included", revision=digest[:6].hex())
    if agreed_clean != "":
        out.source = "conversation"
    return input_text + clarified, out


def primary_task_id(issue_id: str, workflow_id: str) -> str:
    payload = (issue_id or "").strip() + "\n" + (workflow_id or "").strip()
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return "task-primary-" + digest[:12].hex()


def append_sop_handoff(issue: Any, project: Any, workflow_id: str, input_text: str) -> str:
    from hhcortex.domain.models import IssueSOPBinding
    from hhcortex.domain.workflow import resolve_sop_bindings

    bindings = resolve_sop_bindings(issue, project)
    index = -1
    current = IssueSOPBinding()
    for i, binding in enumerate(bindings):
        if binding.workflow_id == workflow_id:
            index = i
            current = binding
            break
    if index < 0:
        return input_text
    prev: list[Any] = []
    if current.depends_on:
        want = set(current.depends_on)
        for binding in bindings:
            if binding.id in want:
                prev.append(binding)
    elif index > 0:
        prev.append(bindings[index - 1])
    if not prev:
        return input_text
    input_text += "\n\nHandoff from previous LOOP steps on this requirement:"
    for binding in prev:
        input_text += "\n- " + binding.workflow_id
        if current.handoff:
            input_text += " → expected artifacts: " + ", ".join(current.handoff)
    input_text += "\nContinue from those deliverables; do not redo the previous LOOP."
    return input_text


# ---------------------------------------------------------------------------
# Issue loading / planning


async def load_issue_for_dispatch(
    d: Any,
    issue_id: str,
    after_reopen: bool = False,
    lang: Any = None,
    *,
    store: Any = None,
    engine: Any = None,
) -> tuple[Any, int]:
    from hhcortex.domain import issue as issue_domain

    resolved_store, _engine, _server = _unpack_deps(d, store=store, engine=engine)
    if resolved_store is None:
        raise RuntimeError("dispatch store is not configured")
    issues_repo = resolved_store.issues
    issue = await gh.await_maybe(issues_repo.issue(issue_id))
    if issue is None:
        raise gh.HTTPError(404, "issue not found")
    reason = issue_domain.issue_execution_blocked_reason(issue)
    allowed_reopen = (
        after_reopen
        and issue_domain.issue_delivery_locked(issue)
        and not issue_domain.issue_manually_closed(issue)
        and not issue_domain.issue_tracker_closed(issue)
        and str(getattr(issue, "close_source", "") or "") != "external"
    )
    if reason and not allowed_reopen:
        raise gh.HTTPError(409, reason)
    unmet = await gh.await_maybe(issues_repo.unmet_issue_prerequisites(issue))
    reason = issue_domain.issue_prerequisites_blocked_reason(unmet, _lang(lang) or "zh")
    if reason:
        raise gh.HTTPError(409, reason)
    try:
        responsible = await gh.await_maybe(issues_repo.responsible_user(issue))
    except Exception as err:
        raise gh.HTTPError(409, str(err)) from None
    user_id = int(getattr(responsible, "id", 0) or 0)
    return issue, user_id


async def plan_issue_dispatch(
    d: Any,
    req: Any,
    issue: Any,
    responsible_user_id: int,
    *,
    store: Any = None,
    engine: Any = None,
) -> IssueDispatchPlan:
    from hhcortex.domain import issue as issue_domain
    from hhcortex.domain import models
    from hhcortex.domain.workflow import (
        normalize_integrate_branch,
        resolve_sop_binding,
        resolve_sop_bindings,
    )
    from hhcortex.repo.bot_chat import bot_issue_origin_id  # noqa: F401 - lazy import check
    from hhcortex.repo.catalog import default_workflow_id, project_issue_workflow_id

    resolved_store, _engine, _server = _unpack_deps(d, store=store, engine=engine)
    if resolved_store is None:
        raise RuntimeError("dispatch store is not configured")
    request = req if isinstance(req, DispatchRequest) else _request_from(req)
    run_user_id = responsible_user_id
    if request.trigger_user_id > 0:
        user = await gh.await_maybe(resolved_store.users.user(request.trigger_user_id))
        if user is not None and int(getattr(user, "id", 0) or 0) > 0:
            run_user_id = int(getattr(user, "id", 0) or 0)
    scheduled = request.schedule_job_id.strip() != ""
    if issue_domain.issue_without_sop(issue):
        if scheduled:
            raise gh.HTTPError(409, "该需求不使用 LOOP")
        if request.workflow_id.strip() == "":
            raise gh.HTTPError(400, "该需求不使用 LOOP，请先选择要运行的 LOOP")
    project = await gh.await_maybe(resolved_store.projects.project(issue.project_id))
    if project is None:
        project = models.Project()
    workflow_id = request.workflow_id.strip()
    if workflow_id == "":
        workflow_id = str(getattr(issue, "workflow_id", "") or "")
    if workflow_id == "":
        playbook = resolve_sop_bindings(issue, project)
        if len(playbook) > 0:
            workflow_id = playbook[0].workflow_id
    if workflow_id == "":
        wf = await gh.await_maybe(
            resolved_store.catalog.workflow(project_issue_workflow_id(issue.project_id))
        )
        if wf is not None and str(getattr(wf, "id", "") or "") != "":
            workflow_id = str(getattr(wf, "id", "") or "")
    if workflow_id == "":
        workflow_id = default_workflow_id(issue.source, issue.kind)
    if workflow_id == "":
        workflow_id = str(getattr(project, "workflow_id", "") or "")
    if workflow_id == "":
        raise gh.HTTPError(400, "issue requires a workflow (bind to LOOP first)")
    wf = await gh.await_maybe(resolved_store.catalog.workflow(workflow_id))
    if wf is not None:
        if (
            not bool(getattr(wf, "generic", False))
            and not bool(getattr(wf, "shared", False))
            and str(getattr(wf, "project_id", "") or "") != ""
            and str(getattr(wf, "project_id", "") or "") != issue.project_id
        ):
            raise gh.HTTPError(403, "不能运行其他项目的私有 LOOP")
        if str(getattr(wf, "status", "") or "") == "archived":
            raise gh.HTTPError(409, "该 LOOP 已归档，请先恢复或选择其他流程")
    if getattr(issue, "sop_bindings", None) is not None:
        binding, ok = resolve_sop_binding(issue, project, workflow_id)
        if ok and binding is not None and int(binding.assignee_user_id or 0) > 0:
            user = await gh.await_maybe(resolved_store.users.user(binding.assignee_user_id))
            if user is not None and int(getattr(user, "id", 0) or 0) > 0:
                run_user_id = int(getattr(user, "id", 0) or 0)
    has_same_sop = await gh.await_maybe(
        resolved_store.issues.issue_has_task_for_workflow(issue.id, workflow_id)
    )
    if scheduled and await gh.await_maybe(resolved_store.issues.issue_has_task(issue.id)):
        raise gh.HTTPError(409, "该需求已经跑过 LOOP")
    if not scheduled and not request.rerun and has_same_sop:
        raise gh.HTTPError(409, "该需求的这条 LOOP 已经跑过，如需重新执行请明确选择重新运行")
    if request.rerun and not has_same_sop:
        raise gh.HTTPError(400, "该需求尚未运行这条 LOOP，不能使用重新运行")
    repository_ids = issue_domain.issue_effective_repository_ids(issue)
    if len(repository_ids) == 0 and str(getattr(project, "default_repository_id", "") or "").strip() != "":
        repository_ids = [str(project.default_repository_id or "")]
    bound_repositories: list[Any] = []
    for repository_id in repository_ids:
        repository = await gh.await_maybe(resolved_store.catalog.repository(repository_id))
        if repository is None or str(getattr(repository, "project_id", "") or "") != issue.project_id:
            raise gh.HTTPError(400, "bound repository is invalid")
        bound_repositories.append(repository)
    branch_selection = copy.deepcopy(issue)
    if len(bound_repositories) > 0 and legacy_issue_default_branch(
        str(getattr(branch_selection, "base_branch", "") or ""), bound_repositories[0]
    ):
        branch_selection.base_branch = ""
    try:
        normalize_issue_repository_branches(branch_selection, bound_repositories)
    except ValueError as err:
        raise gh.HTTPError(400, str(err)) from None
    repositories: list[Any] = []
    for repository in bound_repositories:
        rc = repository_run_context(repository)
        selected_work_branch = issue_domain.issue_work_branch_for_repository(
            branch_selection, str(_attr(repository, "id", "") or "")
        )
        if selected_work_branch != "":
            rc.work_branch = selected_work_branch
            rc.require_existing_work_branch = True
        if scheduled and not rc.require_existing_work_branch:
            integ = normalize_integrate_branch(str(_attr(repository, "integrate_branch", "") or ""))
            if integ != "":
                rc.integrate_branch = integ
                rc.base_branch = integ
        repositories.append(rc)
    execution = models.TelemetryContext(
        language=request.language,
        project_id=issue.project_id,
        issue_id=issue.id,
        tapdid=issue_domain.issue_requirement_tapd_id(issue),
        responsible_user_id=run_user_id,
        issue_number=int(getattr(issue, "number", 0) or 0),
        schedule_job_id=request.schedule_job_id.strip(),
        workspace_run_id=request.workspace_run_id,
        issue_runner_id=str(getattr(issue, "execution_runner_id", "") or "").strip(),
    )
    return IssueDispatchPlan(
        project=project,
        workflow_id=workflow_id,
        repositories=repositories,
        execution=execution,
    )


# ---------------------------------------------------------------------------
# Dispatch


def _request_from(req: Any) -> DispatchRequest:
    if isinstance(req, DispatchRequest):
        return req
    if req is None:
        return DispatchRequest()
    if isinstance(req, dict):
        def pick(*names: str, default: Any = "") -> Any:
            for name in names:
                if name in req:
                    return req[name]
            lowered = {str(k).lower(): v for k, v in req.items()}
            for name in names:
                value = lowered.get(name.lower())
                if value is not None:
                    return value
            return default

        return DispatchRequest(
            language=str(pick("language", "Language", default="") or ""),
            issue_id=str(pick("issue_id", "issueId", "IssueID", default="") or ""),
            workflow_id=str(pick("workflow_id", "workflowId", "WorkflowID", default="") or ""),
            schedule_job_id=str(pick("schedule_job_id", "scheduleJobId", "ScheduleJobID", default="") or ""),
            trigger_origin=str(pick("trigger_origin", "triggerOrigin", "TriggerOrigin", default="") or ""),
            workspace_run_id=str(
                pick("workspace_run_id", "workspaceRunId", "WorkspaceRunID", default="") or ""
            ),
            rerun=bool(pick("rerun", "Rerun", default=False)),
            trigger_user_id=int(pick("trigger_user_id", "triggerUserId", "TriggerUserID", default=0) or 0),
            chat_origin=pick("chat_origin", "chatOrigin", "ChatOrigin", default=None),
            clarification=str(pick("clarification", "Clarification", default="") or ""),
        )
    return DispatchRequest(
        language=str(getattr(req, "language", "") or ""),
        issue_id=str(getattr(req, "issue_id", getattr(req, "IssueID", "")) or ""),
        workflow_id=str(getattr(req, "workflow_id", getattr(req, "WorkflowID", "")) or ""),
        schedule_job_id=str(
            getattr(req, "schedule_job_id", getattr(req, "ScheduleJobID", "")) or ""
        ),
        trigger_origin=str(
            getattr(req, "trigger_origin", getattr(req, "TriggerOrigin", "")) or ""
        ),
        workspace_run_id=str(
            getattr(req, "workspace_run_id", getattr(req, "WorkspaceRunID", "")) or ""
        ),
        rerun=bool(getattr(req, "rerun", getattr(req, "Rerun", False))),
        trigger_user_id=int(
            getattr(req, "trigger_user_id", getattr(req, "TriggerUserID", 0)) or 0
        ),
        chat_origin=getattr(req, "chat_origin", getattr(req, "ChatOrigin", None)),
        clarification=str(
            getattr(req, "clarification", getattr(req, "Clarification", "")) or ""
        ),
    )


def _run_field(run: Any, name: str, default: Any = "") -> Any:
    if isinstance(run, dict):
        camel = name
        if name in run:
            return run[name]
        for key, value in run.items():
            if str(key).lower() == camel.lower():
                return value
        return default
    return getattr(run, name, default)


def _run_repository(run: Any) -> Any:
    from hhcortex.domain import models

    repository = _run_field(run, "repository", None)
    if repository is None:
        return models.RepositoryContext()
    if isinstance(repository, dict):
        return models.RepositoryContext.from_wire(repository)
    return repository


async def _find_engine_method(engine: Any, names: tuple[str, ...]) -> Any:
    if engine is None:
        return None
    for name in names:
        fn = getattr(engine, name, None)
        if callable(fn):
            return fn
    return None


async def dispatch_issue(
    d: Any = None,
    req: Any = None,
    *,
    issue_id: str | None = None,
    workflow_id: str = "",
    schedule_job_id: str = "",
    trigger_origin: str = "",
    language: str = "",
    workspace_run_id: str = "",
    rerun: bool = False,
    trigger_user_id: int = 0,
    chat_origin: Any = None,
    clarification: str = "",
    store: Any = None,
    engine: Any = None,
    server: Any = None,
) -> Any:
    """Dispatch an issue into a run.

    Supports ``dispatch_issue(deps, DispatchRequest(...))`` as well as keyword
    calls from the schedule handler (with deps configured via
    :func:`configure_dispatch` or passed as ``store``/``engine``/``server``).
    """
    from hhcortex.domain import issue as issue_domain
    from hhcortex.domain import models
    from hhcortex.domain.issue import IssueSOPUse
    from hhcortex.domain.project import assign_repository_dirs
    from hhcortex.repo.bot_chat import bot_issue_origin_id

    deps = None
    request = None
    if isinstance(d, (DispatchRequest, dict)):
        request = _request_from(d)
        deps = None
    elif d is not None and not isinstance(d, str):
        deps = d
        if req is not None:
            request = _request_from(req)
    else:
        if d is not None:
            issue_id = str(d)
        if req is not None:
            request = _request_from(req)
    if request is None:
        request = DispatchRequest(
            language=language,
            issue_id=issue_id or "",
            workflow_id=workflow_id,
            schedule_job_id=schedule_job_id,
            trigger_origin=trigger_origin,
            workspace_run_id=workspace_run_id,
            rerun=bool(rerun),
            trigger_user_id=int(trigger_user_id or 0),
            chat_origin=chat_origin,
            clarification=clarification,
        )
    else:
        if issue_id is not None and request.issue_id == "":
            request.issue_id = issue_id
        if language and request.language == "":
            request.language = language
        if workspace_run_id and request.workspace_run_id == "":
            request.workspace_run_id = workspace_run_id
        if rerun:
            request.rerun = True
        if trigger_origin and request.trigger_origin == "":
            request.trigger_origin = trigger_origin
        if schedule_job_id and request.schedule_job_id == "":
            request.schedule_job_id = schedule_job_id
        if workflow_id and request.workflow_id == "":
            request.workflow_id = workflow_id
        if trigger_user_id and request.trigger_user_id == 0:
            request.trigger_user_id = int(trigger_user_id)
        if chat_origin is not None and request.chat_origin is None:
            request.chat_origin = chat_origin
        if clarification and request.clarification == "":
            request.clarification = clarification
    resolved_store, resolved_engine, _resolved_server = _unpack_deps(
        deps, store=store, engine=engine, server=server
    )
    if resolved_store is None:
        raise RuntimeError("dispatch store is not configured")
    if resolved_engine is None:
        raise RuntimeError("dispatch engine is not configured")
    deps_obj = DispatchDeps(repo=resolved_store, engine=resolved_engine, server=_resolved_server)

    issue, responsible_user_id = await load_issue_for_dispatch(
        deps_obj, request.issue_id, False, request.language
    )
    if int(getattr(issue, "assignee_user_id", 0) or 0) == 0:

        def assign_owner(current: Any) -> None:
            if int(getattr(current, "assignee_user_id", 0) or 0) == 0:
                current.assignee_user_id = responsible_user_id

        try:
            issue = await gh.await_maybe(resolved_store.issues.patch_issue(issue.id, assign_owner))
        except Exception as err:  # issue removal maps to 404
            if _is_issue_not_found(err):
                raise gh.HTTPError(404, str(err)) from None
            raise
    plan = await plan_issue_dispatch(deps_obj, request, issue, responsible_user_id)
    project, plan_workflow_id, repositories = plan.project, plan.workflow_id, plan.repositories
    scheduled = str(getattr(plan.execution, "schedule_job_id", "") or "") != ""
    input_text, clarification_input = issue_run_input(issue, request.clarification, request.language)
    assign_repository_dirs(repositories)
    if len(repositories) > 0 and request.workspace_run_id == "":
        if len(repositories) == 1:
            input_text += (
                "\n\nRepository context (frozen): the repository is checked out in a "
                "first-level subdirectory; LOOP deliverables stay at the workspace root"
            )
        else:
            input_text += (
                "\n\nRepository context (frozen, multi-repository): every repository below "
                "is checked out side by side; treat them as equals"
            )
        for rc in repositories:
            input_text += (
                f"\n- repository: {rc.name} ({rc.gongfeng_project_id})\n"
                f"  - provider: {rc.provider}\n"
                f"  - base branch: {rc.base_branch}\n"
                f"  - clone URL: {strip_url_credentials(rc.clone_url)}\n"
                f"  - local directory: ./{rc.workspace_dir} (code changes for this "
                "repository MUST be written inside this directory)"
            )
            input_text += f"\n  - merge request target branch: {rc.base_branch}"
            if rc.require_existing_work_branch:
                input_text += (
                    f"\n  - existing work branch: {rc.work_branch} (continue directly on "
                    "this remote branch; do not create or rename a work branch; fail if "
                    f"the branch does not exist; create or update its MR targeting {rc.base_branch})"
                )
            else:
                input_text += (
                    " (the platform prepares the work branch from this baseline. "
                    "Target the baseline when opening the MR.)"
                )
            if scheduled and str(rc.integrate_branch or "").strip() != "":
                input_text += (
                    f"\n  - scheduled integration branch: {rc.integrate_branch}\n"
                    f"  - configured main branch: {rc.default_branch}\n"
                    "  - before this LOOP starts, AgentFlow merges the configured main "
                    "branch into the integration baseline (never the other way); the "
                    "workspace is checked out from that baseline. After the LOOP, only "
                    "the work branch is merged back to the integration baseline. Humans "
                    "merge the baseline into the configured main branch."
                )
        input_text += (
            "\n- LOOP deliverables (fix-plan.md and other reports not tied to one "
            "repository) go to the workspace root, never inside a repository directory"
            "\n- do not write to any host absolute path"
        )
    input_text = append_sop_handoff(issue, project, plan_workflow_id, input_text)
    task_id = primary_task_id(issue.id, plan_workflow_id)
    dispatch_mode = "primary"
    if scheduled:
        dispatch_mode = "scheduled"
    if request.rerun:
        task_id, dispatch_mode = f"task-{time.time_ns()}", "rerun"
    trigger = request.trigger_origin.strip()
    if trigger == "":
        trigger = "timer" if scheduled else "manual"
    display_repository = (
        copy.deepcopy(repositories[0]) if repositories else models.RepositoryContext()
    )
    task = models.Task(
        id=task_id,
        issue_id=issue.id,
        agent_id=str(getattr(issue, "assignee_id", "") or ""),
        workflow_id=plan_workflow_id,
        status="queued",
        repository=display_repository,
        dispatch_mode=dispatch_mode,
        schedule_job_id=request.schedule_job_id.strip(),
        trigger_origin=trigger,
    )
    try:
        stored, created = await gh.await_maybe(resolved_store.issues.reserve_issue_dispatch(task))
    except Exception as err:  # issue removal maps to 404
        if _is_issue_not_found(err):
            raise gh.HTTPError(404, str(err)) from None
        raise
    if not created:
        if scheduled:
            raise gh.HTTPError(409, "该需求的这条 LOOP 已经跑过")
        raise gh.HTTPError(
            409, "该需求的这条 LOOP 正在创建或已经完成首次执行，请选择重新运行"
        )
    if request.workspace_run_id == "":
        def mark_in_progress(current: Any) -> None:
            current.latest_task_id = stored.id
            current.status = "in_progress"

        try:
            await gh.await_maybe(resolved_store.issues.patch_issue(issue.id, mark_in_progress))
        except Exception:
            task.status = "failed"
            try:
                await gh.await_maybe(resolved_store.tasks.put_task(task))
            except Exception:
                pass
            raise
    execution = copy.deepcopy(plan.execution)
    execution.task_id = task_id
    execution.clarification_input = clarification_input
    origin = request.chat_origin
    if origin is not None and (
        str(_attr(origin, "project_id", "") or "") == issue.project_id
    ):
        origin.issue_id = issue.id
        origin.run_id = ""
        try:
            await _record_bot_origin(resolved_store, origin)
        except Exception as err:
            logger.warning("bot chat origin of issue %s not recorded: %s", issue.id, err)
        else:
            execution.bot_origin_id = bot_issue_origin_id(
                str(_attr(origin, "conversation_id", "") or ""), issue.id
            )
    starter = await _find_engine_method(
        resolved_engine,
        (
            "start_with_repositories_context",
            "StartWithRepositoriesContext",
            "start_with_repositories",
            "StartWithRepositories",
        ),
    )
    if starter is None:
        raise AttributeError("engine start_with_repositories_context is not available")
    try:
        run = await gh.await_maybe(starter(plan_workflow_id, input_text, repositories, execution))
    except Exception as err:  # classified below
        if request.workspace_run_id != "":
            try:
                await gh.await_maybe(resolved_store.tasks.release_task_reservation(task.id))
            except Exception as release_err:
                raise ExceptionGroup("dispatch start failed", [err, release_err]) from err
            if _is_workspace_in_use(err):
                raise gh.HTTPError(409, str(err)) from None
            raise
        task.status = "failed"
        try:
            await gh.await_maybe(resolved_store.tasks.put_task(task))
        except Exception:
            pass

        def mark_blocked(current: Any) -> None:
            if current.latest_task_id == task.id:
                current.status = "blocked"

        try:
            await gh.await_maybe(resolved_store.issues.patch_issue(issue.id, mark_blocked))
        except Exception:
            pass
        raise
    run_id = str(_run_field(run, "id", "") or "")
    if execution.bot_origin_id != "" and origin is not None:
        origin.run_id = run_id
        try:
            await _record_bot_origin(resolved_store, origin)
        except Exception as err:
            logger.warning("bot chat origin of run %s not recorded: %s", run_id, err)
    already_started = (
        str(getattr(issue, "workflow_id", "") or "").strip() != ""
        and issue.workflow_id != plan_workflow_id
        and await gh.await_maybe(
            resolved_store.issues.issue_has_task_for_workflow(issue.id, issue.workflow_id)
        )
    )

    def update_issue(current: Any) -> None:
        if request.workspace_run_id != "":
            current.latest_task_id = stored.id
            current.status = "in_progress"
        if issue_domain.issue_without_sop(current):
            current.sop_mode = IssueSOPUse
            current.automation_state = "eligible"
        bindings = getattr(current, "sop_bindings", None) or []
        if len(bindings) > 1:
            if str(getattr(current, "workflow_id", "") or "").strip() == "":
                current.workflow_id = plan_workflow_id
        elif not already_started and current.workflow_id == issue.workflow_id:
            current.workflow_id = plan_workflow_id
            if len(bindings) == 1:
                bindings[0].workflow_id = plan_workflow_id

    await gh.await_maybe(resolved_store.issues.patch_issue(issue.id, update_issue))
    supersede = await _find_engine_method(
        resolved_engine, ("supersede_issue_runs", "SupersedeIssueRuns")
    )
    if supersede is not None:
        try:
            await gh.await_maybe(supersede(issue.id, run_id))
        except Exception as err:
            logger.warning("supersede issue %s runs failed: %s", issue.id, err)
    task.run_id = run_id
    task.status = task_status_from_run(str(_run_field(run, "status", "") or ""))
    task.repository = _run_repository(run)
    await gh.await_maybe(resolved_store.tasks.put_task(task))
    stored = await gh.await_maybe(resolved_store.tasks.task(task.id))
    return stored if stored is not None else models.Task()


async def _record_bot_origin(store: Any, origin: Any) -> None:
    for owner in (getattr(store, "assistant", None), getattr(store, "bot_chat", None), store):
        if owner is None:
            continue
        fn = getattr(owner, "record_bot_chat_origin", None) or getattr(
            owner, "RecordBotChatOrigin", None
        )
        if callable(fn):
            await gh.await_maybe(fn(origin))
            return


__all__ = [
    "MAX_DISPATCH_CLARIFICATION_BYTES",
    "DispatchDeps",
    "DispatchRequest",
    "IssueDispatchPlan",
    "append_sop_handoff",
    "bot_start_origin_from",
    "configure_dispatch",
    "dispatch_issue",
    "get_dispatch_deps",
    "issue_run_input",
    "issue_shared_branch",
    "legacy_issue_default_branch",
    "load_issue_for_dispatch",
    "normalize_issue_base_branch",
    "normalize_issue_repository_branches",
    "plan_issue_dispatch",
    "primary_task_id",
    "repository_run_context",
    "set_dispatch_deps",
    "split_clarification_description",
    "task_status_from_run",
    "validate_issue_base_branch_repositories",
    "with_bot_start_origin",
]