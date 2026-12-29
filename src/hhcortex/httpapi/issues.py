"""Issue collection, write, import and helper handlers.

The ``/api/issues/:id`` sub-resource
methods live in :mod:`hhcortex.httpapi.issue_routes` and are mixed into
:class:`IssuesHandlers` so both modules share one handler instance.
"""

from __future__ import annotations

import copy
import datetime as dt
import re
import time
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from . import project_access as pa
from .assistant_engines import assistant_engine_options
from .assistant_models import (
    assistant_engine_models,
    personal_code_buddy_catalog,
    selectable_code_buddy_models,
)
from .bot_chat_actor import bot_chat_actor_from
from .business_permissions import repo_call, server_of, store_of
from .issue_attachments import IssueAttachmentsMixin, read_issue_attachments
from .issue_base_branch import (
    inherit_issue_repository_branches,
    invalidate_issue_clarify_session_on_repository_change,
    normalize_issue_repository_branches,
    normalize_legacy_issue_base_branch,
)
from .issue_deletion_view import issue_deletion_views
from .issue_dependencies import apply_issue_relation_edit
from .issue_images import (
    IssueWriteRequest,
    decode_issue_write,
    issue_image_response,
    read_issue_images,
)
from .issue_routes import IssueRoute, IssueRoutesMixin, issueRoutes
from .issue_runner import bind_issue_runner
from .language import request_language
from .server import HandlerBase
from .tasks import tasks_handlers

ISSUE_LIST_MAX_LIMIT = 200
ISSUE_LIST_DEFAULT_LIMIT = 50

CLARIFICATION_HEADING = "## 慧核 澄清结论"
LEGACY_CLARIFICATION_HEADING = "## HHCortex 澄清结论"
AGENTFLOW_CLARIFICATION_HEADING = "## AgentFlow 澄清结论"
ENGLISH_CLARIFICATION_HEADING = "## HHCortex clarification conclusion"
LEGACY_ENGLISH_CLARIFICATION_HEADING = "## HHCortex clarification conclusion"

clarificationHeading = CLARIFICATION_HEADING
legacyClarificationHeading = LEGACY_CLARIFICATION_HEADING
agentflowClarificationHeading = AGENTFLOW_CLARIFICATION_HEADING
englishClarificationHeading = ENGLISH_CLARIFICATION_HEADING
legacyEnglishClarificationHeading = LEGACY_ENGLISH_CLARIFICATION_HEADING


@dataclass
class ImportTAPDRequest:
    """Import request payload for TAPD issues."""

    project_id: str = ""
    url: str = ""
    workflow_id: str = ""
    repository_id: str = ""
    repository_ids: list[str] = field(default_factory=list)
    base_branch: str | None = None
    repository_branches: dict[str, str] | None = None

    @classmethod
    def from_wire(cls, data: Any) -> ImportTAPDRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise TypeError("json: cannot unmarshal request")
        req = cls()
        string_fields = (
            ("project_id", "projectId"),
            ("url", "url"),
            ("workflow_id", "workflowId"),
            ("repository_id", "repositoryId"),
        )
        for attr, wire in string_fields:
            value = data.get(wire)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"json: cannot unmarshal {type(value).__name__} into {wire}")
            setattr(req, attr, value or "")
        raw_ids = data.get("repositoryIds")
        if raw_ids is not None:
            if not isinstance(raw_ids, list) or any(not isinstance(item, str) for item in raw_ids):
                raise ValueError("json: cannot unmarshal repositoryIds")
            req.repository_ids = [str(item) for item in raw_ids]
        raw_base = data.get("baseBranch")
        if raw_base is not None:
            if not isinstance(raw_base, str):
                raise ValueError("json: cannot unmarshal baseBranch")
            req.base_branch = raw_base
        raw_branches = data.get("repositoryBranches")
        if raw_branches is not None:
            if not isinstance(raw_branches, dict) or any(
                not isinstance(value, str) for value in raw_branches.values()
            ):
                raise ValueError("json: cannot unmarshal repositoryBranches")
            req.repository_branches = {str(key): str(value) for key, value in raw_branches.items()}
        return req


def tapd_import_repository_ids(primary: str, ids: list[str] | None) -> list[str]:
    """Trim and deduplicate repositories; the legacy primary goes first."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in ids or []:
        ident = str(raw or "").strip()
        if ident == "" or ident in seen:
            continue
        seen.add(ident)
        out.append(ident)
    primary_id = (primary or "").strip()
    if primary_id != "" and primary_id not in seen:
        out = [primary_id, *out]
    return out


async def apply_tapd_import_repositories(
    handler: Any,
    issue: Any,
    previous: Any,
    probe: Any,
    explicit_branches: bool,
) -> None:
    """Write the validated repository selection back onto the imported issue."""
    if explicit_branches or getattr(issue, "repository_id", "") != getattr(probe, "repository_id", ""):
        issue.base_branch = getattr(probe, "base_branch", "")
    issue.repository_ids = list(getattr(probe, "repository_ids", None) or [])
    issue.repository_id = getattr(probe, "repository_id", "")
    if explicit_branches:
        branches = getattr(probe, "repository_branches", None)
        issue.repository_branches = copy.deepcopy(branches) if branches is not None else None
    else:
        await inherit_issue_repository_branches(handler, issue, previous)
        await normalize_legacy_issue_base_branch(handler, issue)


def merge_issue_edit(v: Any, existing: Any) -> Any:
    """Fill fields the editor left empty from the stored issue."""
    if not v.project_id:
        v.project_id = existing.project_id
    if not v.title:
        v.title = existing.title
    if not v.latest_task_id:
        v.latest_task_id = existing.latest_task_id
    if not v.source:
        v.source = existing.source
    if v.external_ref is None:
        v.external_ref = existing.external_ref
    if len(v.repository_ids) == 0 and v.repository_id == "":
        v.repository_ids = list(existing.repository_ids or [])
        v.repository_id = existing.repository_id
    if not v.base_branch:
        v.base_branch = existing.base_branch
    if not v.kind:
        v.kind = existing.kind
    if not (v.sop_mode or "").strip():
        v.sop_mode = existing.sop_mode
    if not v.assignee_id:
        v.assignee_id = existing.assignee_id
    if not v.assignee_type:
        v.assignee_type = existing.assignee_type
    if v.assignee_user_id == 0:
        v.assignee_user_id = existing.assignee_user_id
    if not v.workflow_id:
        v.workflow_id = existing.workflow_id
    if v.sop_bindings is None and existing.sop_bindings is not None:
        v.sop_bindings = list(existing.sop_bindings)
    if not v.playbook_id:
        v.playbook_id = existing.playbook_id
    if (
        v.clarification.status == ""
        and (v.clarification.summary or "").strip() == ""
        and len(v.clarification.history) == 0
    ):
        v.clarification = copy.deepcopy(existing.clarification)
    v.operations = copy.deepcopy(list(existing.operations or []))
    return v


def validate_manual_tapd_id(v: Any, sync_target: str) -> None:
    """Reject a hand-entered TAPD ID on a synced ticket or non-numeric input."""
    tapd_id = getattr(v, "tapd_id", "") or ""
    if tapd_id == "":
        return
    source = str(getattr(v, "source", "") or "").casefold()
    target = str(sync_target or "").casefold()
    if (
        getattr(v, "external_ref", None) is not None
        or source in ("tapd", "gongfeng")
        or target in ("tapd", "gongfeng")
    ):
        raise gh.HTTPError(
            400,
            "手动 TAPD ID 仅用于平台需求；同步单请使用原始外部 ID",
        )
    for digit in tapd_id:
        if digit < "0" or digit > "9":
            raise gh.HTTPError(400, "TAPD ID 只能包含数字")


def actor_label(user: Any) -> tuple[str, int]:
    if user is None:
        return "", 0
    name = str(getattr(user, "login_name", "") or "").strip()
    cn = str(getattr(user, "chinese_name", "") or "").strip()
    user_id = int(getattr(user, "id", 0) or 0)
    if name != "" and cn != "":
        return name + "(" + cn + ")", user_id
    if cn != "":
        return cn, user_id
    return name, user_id


async def record_issue_operation(
    handler: Any,
    request: Request,
    issue: Any,
    action: str,
    detail: str,
    changes: Any = None,
) -> None:
    """Append one issue audit entry."""
    if issue is None:
        return
    user = None
    try:
        user = await ac.request_user(request, True, server_of(handler))
    except Exception:
        user = None
    actor, actor_id = actor_label(user)
    from hhcortex.domain.issue import append_issue_operation
    from hhcortex.domain.models import IssueOperation

    if changes is None:
        change_list: list[Any] = []
    elif isinstance(changes, (list, tuple)):
        change_list = list(changes)
    else:
        change_list = [changes]
    op = IssueOperation(
        actor=actor,
        actor_user_id=actor_id,
        action=action,
        detail=detail,
        changes=change_list,
    )
    try:
        chat, ok = bot_chat_actor_from(request)
    except Exception:
        chat, ok = None, False
    if ok and chat is not None:
        op.actor_channel = str(getattr(chat, "channel", "") or "")
        op.actor_sender = str(getattr(chat, "sender_id", "") or "")
        op.actor_sender_name = str(getattr(chat, "sender_name", "") or "")
    append_issue_operation(issue, op)


async def append_stored_operation(
    handler: Any,
    request: Request,
    issue_id: str,
    action: str,
    detail: str,
) -> Any:
    """Reload an issue, append one audit entry and persist it."""
    stored = await repo_call(handler, "issues", ("issue", "Issue"), issue_id, default=None)
    if stored is None:
        raise ValueError("issue not found")
    await record_issue_operation(handler, request, stored, action, detail)
    await repo_call(handler, "issues", ("put_issue", "PutIssue"), stored, default=None)
    saved = await repo_call(handler, "issues", ("issue", "Issue"), issue_id, default=None)
    return saved


def issue_status_name(status: str) -> str:
    mapping = {
        "backlog": "待规划",
        "todo": "待处理",
        "in_progress": "进行中",
        "in_review": "评审中",
        "done": "已完成",
        "closed": "已关闭",
        "blocked": "已阻塞",
        "cancelled": "已取消",
    }
    if status in mapping:
        return mapping[status]
    if (status or "").strip() == "":
        return "未设置"
    return status


def issue_change_prefix(before: list[str], after: list[str]) -> int:
    limit = min(len(before), len(after))
    prefix = 0
    while prefix < limit and before[prefix] == after[prefix]:
        prefix += 1
    return prefix


def issue_field_change(field: str, before: str, after: str) -> Any:
    from hhcortex.domain.models import IssueFieldChange

    max_runes = 4096
    old_runes = list(before or "")
    new_runes = list(after or "")
    if len(old_runes) <= max_runes and len(new_runes) <= max_runes:
        return IssueFieldChange(field=field, before=before, after=after)
    prefix = issue_change_prefix(old_runes, new_runes)
    start = max(0, prefix - 80)

    def excerpt(value: list[str]) -> str:
        return "".join(value[start : min(start + max_runes, len(value))])

    return IssueFieldChange(
        field=field,
        before=excerpt(old_runes),
        after=excerpt(new_runes),
        truncated=True,
    )


def issue_audit_repository_ids(issue: Any) -> list[str]:
    ids = list(getattr(issue, "repository_ids", None) or [])
    repository_id = str(getattr(issue, "repository_id", "") or "")
    if len(ids) == 0 and repository_id != "":
        return [repository_id]
    return ids


def issue_description_changes(before: str, after: str) -> tuple[str, str]:
    if before == after:
        return "", ""
    old_runes = list(before or "")
    new_runes = list(after or "")
    limit = min(len(old_runes), len(new_runes))
    prefix = issue_change_prefix(old_runes, new_runes)
    suffix = 0
    while (
        suffix < limit - prefix
        and old_runes[len(old_runes) - suffix - 1] == new_runes[len(new_runes) - suffix - 1]
    ):
        suffix += 1

    def quote(runes: list[str]) -> str:
        end = len(runes) - suffix
        changed = runes[prefix:end] if end > prefix else []
        if len(changed) == 0:
            return "空"
        value = "".join(changed[:180])
        if len(changed) > 180:
            value += "…"
        return gh.go_quote(value)

    return quote(old_runes), quote(new_runes)


def issue_change_detail(before: Any, after: Any) -> tuple[str, list[Any]]:
    parts: list[str] = []
    changes: list[Any] = []

    def change(label: str, from_value: str, to_value: str) -> None:
        if from_value == to_value:
            return
        changes.append(issue_field_change(label, from_value, to_value))
        before_value = from_value
        after_value = to_value
        if label == "描述":
            before_value, after_value = issue_description_changes(before_value, after_value)
        if before_value == "":
            before_value = "未设置"
        if after_value == "":
            after_value = "清除"
        parts.append(
            f"{label} {gh.clip_run_text(before_value, 240)} → {gh.clip_run_text(after_value, 240)}"
        )

    def assignee(issue: Any) -> str:
        user_id = int(getattr(issue, "assignee_user_id", 0) or 0)
        if user_id > 0:
            return "用户 " + str(user_id)
        return str(getattr(issue, "assignee_id", "") or "")

    def branch(name: str) -> str:
        if not name:
            return "自动新建"
        return name

    def runner(ident: str) -> str:
        if not ident:
            return "跟随 LOOP"
        return ident

    if before.status != after.status and after.status != "":
        change("状态", issue_status_name(before.status), issue_status_name(after.status))
    change("标题", (before.title or "").strip(), (after.title or "").strip())
    change("描述", (before.description or "").strip(), (after.description or "").strip())
    change("责任人", assignee(before), assignee(after))
    change("关联 LOOP", before.workflow_id, after.workflow_id)
    change("统计关联 TAPD ID", before.tapd_id, after.tapd_id)
    change("继续开发分支", branch(before.base_branch), branch(after.base_branch))
    before_repo_ids = list(before.repository_ids or [])
    after_repo_ids = list(after.repository_ids or [])
    if before_repo_ids != after_repo_ids or before.repository_id != after.repository_id:
        change(
            "代码仓库",
            "、".join(issue_audit_repository_ids(before)),
            "、".join(issue_audit_repository_ids(after)),
        )
    before_branches = before.repository_branches or {}
    after_branches = after.repository_branches or {}
    if before_branches != after_branches:
        branches: dict[str, str] = {}
        branches.update(before_branches)
        branches.update(after_branches)
        for repository in sorted(branches):
            change(
                "工作分支（" + repository + "）",
                branch(before_branches.get(repository, "")),
                branch(after_branches.get(repository, "")),
            )
    change("执行机器", runner(before.execution_runner_id), runner(after.execution_runner_id))
    change("优先级", before.priority, after.priority)
    change("项目", before.project_id, after.project_id)
    change("父需求", before.parent_id, after.parent_id)
    change("前置需求", "、".join(before.depends_on or []), "、".join(after.depends_on or []))
    if bool(before.auto_dispatch) != bool(after.auto_dispatch):
        change(
            "启动方式",
            "前置完成后自动启动" if before.auto_dispatch else "手动启动",
            "前置完成后自动启动" if after.auto_dispatch else "手动启动",
        )
    if before.automation_state != after.automation_state:
        change(
            "定时 LOOP",
            "不参与" if before.automation_state == "ignored" else "参与",
            "不参与" if after.automation_state == "ignored" else "参与",
        )
    return "\n".join(parts), changes


def promote_clarified_issue_todo(issue: Any) -> None:
    if (issue.status or "").strip().lower() in ("", "backlog"):
        issue.status = "todo"


def _split_keep_newline(description: str) -> list[str]:
    lines: list[str] = []
    start = 0
    while start < len(description):
        index = description.find("\n", start)
        if index < 0:
            lines.append(description[start:])
            break
        lines.append(description[start : index + 1])
        start = index + 1
    return lines


def split_clarification_description(description: str) -> tuple[str, str]:
    description = description or ""
    offset = 0
    for line in _split_keep_newline(description):
        heading = line.rstrip(" \t\r\n")
        if heading in (
            CLARIFICATION_HEADING,
            LEGACY_CLARIFICATION_HEADING,
            AGENTFLOW_CLARIFICATION_HEADING,
            ENGLISH_CLARIFICATION_HEADING,
            LEGACY_ENGLISH_CLARIFICATION_HEADING,
        ):
            body = description[:offset].rstrip(" \t\r\n")
            trailing = description[offset + len(line) :].strip()
            return body, trailing
        offset += len(line)
    return description, ""


def append_clarification_description(lang: str, description: str, summary: str) -> str:
    summary_text = (summary or "").strip()
    if summary_text == "":
        return description
    heading = ENGLISH_CLARIFICATION_HEADING if (lang or "") == "en" else CLARIFICATION_HEADING
    block = heading + "\n\n" + summary_text
    desc, _ = split_clarification_description(description or "")
    desc = desc.rstrip(" \t\r\n")
    if desc == "":
        return block
    return desc + "\n\n" + block


def clarification_comment(issue: Any, summary: str) -> str:
    lang = str(getattr(getattr(issue, "clarification", None), "language", "") or "")
    english = lang == "en"
    source = getattr(issue, "source", "")
    if source == "gongfeng":
        source_label = "Gongfeng issue" if english else "工蜂 Issue"
    elif source == "tapd":
        source_label = "TAPD requirement" if english else "TAPD 需求"
    else:
        source_label = "work item" if english else "工作项"
    heading = ENGLISH_CLARIFICATION_HEADING if english else CLARIFICATION_HEADING
    summary_text = (summary or "").strip()
    if english:
        return (
            f"{heading}\n\n{summary_text}\n\n---\n"
            f"HHCortex generated this conclusion for {source_label} `{issue.id}` "
            "from the current description and answers."
        )
    return (
        f"{heading}\n\n{summary_text}\n\n---\n"
        f"来源：{source_label} `{issue.id}`，由慧核基于当前描述和用户回答生成。"
    )


async def bind_issue_repositories(handler: Any, issue: Any) -> None:
    from hhcortex.domain.issue import issue_effective_repository_ids

    ids = issue_effective_repository_ids(issue)
    if len(ids) == 0:
        project = await repo_call(
            handler, "projects", ("project", "Project"), issue.project_id, default=None
        )
        if project is not None:
            default_repo = str(getattr(project, "default_repository_id", "") or "").strip()
            if default_repo != "":
                ids = [default_repo]
    repositories: list[Any] = []
    for repo_id in ids:
        repository = await repo_call(
            handler, "catalog", ("repository", "Repository"), repo_id, default=None
        )
        if repository is None or getattr(repository, "project_id", "") != issue.project_id:
            raise ValueError("repository must belong to issue project")
        repositories.append(repository)
    normalize_issue_repository_branches(issue, repositories)
    if len(ids) > 0:
        issue.repository_ids = list(ids)
        issue.repository_id = ids[0]


def issue_matches_assignee(item: Any, assignee: str) -> bool:
    if assignee.casefold() == "unassigned":
        return int(getattr(item, "assignee_user_id", 0) or 0) == 0 and (
            str(getattr(item, "assignee_id", "") or "").strip() == ""
        )
    user_id = int(getattr(item, "assignee_user_id", 0) or 0)
    if user_id > 0 and str(user_id) == assignee:
        return True
    return str(getattr(item, "assignee_id", "") or "").casefold() == assignee.casefold()


def normalize_issue_title_search(value: str) -> str:
    out: list[str] = []
    for ch in (value or "").strip().lower():
        if ch.isalpha() or ch.isnumeric():
            out.append(ch)
    return "".join(out)


def fuzzy_issue_title_match(title: str, query: str) -> bool:
    normalized_title = normalize_issue_title_search(title)
    normalized_query = normalize_issue_title_search(query)
    if normalized_query != "" and normalized_query in normalized_title:
        return True
    tokens: list[str] = []
    current: list[str] = []
    for ch in query or "":
        if ch.isalpha() or ch.isnumeric():
            current.append(ch)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    if len(tokens) == 0:
        return False
    for token in tokens:
        normalized = normalize_issue_title_search(token)
        if normalized == "" or normalized not in normalized_title:
            return False
    return True


def issue_matches_query(item: Any, needle: str) -> bool:
    from hhcortex.domain.issue import issue_requirement_tapd_id

    hay = (
        f"{item.title} {item.id} {int(item.number or 0)} {issue_requirement_tapd_id(item)}"
    ).lower()
    ref = getattr(item, "external_ref", None)
    if ref is not None:
        hay += " " + str(getattr(ref, "external_id", "") or "").lower()
    return needle in hay or fuzzy_issue_title_match(item.title, needle)


def csv_contains_fold(csv_value: str, value: str) -> bool:
    csv_value = (csv_value or "").strip()
    if csv_value == "":
        return True
    needle = (value or "").strip().lower()
    for part in csv_value.split(","):
        if part.strip().lower() == needle:
            return True
    return False


def _query_field(q: Any, *names: str) -> str:
    if q is None:
        return ""
    for name in names:
        if isinstance(q, dict):
            if name in q:
                return str(q.get(name) or "")
        elif hasattr(q, name):
            return str(getattr(q, name) or "")
    return ""


def filter_issues(items: list[Any], q: Any) -> list[Any]:
    project_id = _query_field(q, "ProjectID", "project_id", "projectId")
    status = _query_field(q, "Status", "status")
    source = _query_field(q, "Source", "source")
    q_text = _query_field(q, "Q", "q")
    assignee = _query_field(q, "Assignee", "assignee")
    needle = q_text.strip().lower()
    out: list[Any] = []
    for item in items or []:
        if project_id != "" and getattr(item, "project_id", "") != project_id:
            continue
        if not csv_contains_fold(status, str(getattr(item, "status", "") or "")):
            continue
        if not csv_contains_fold(source, str(getattr(item, "source", "") or "")):
            continue
        if assignee != "" and not issue_matches_assignee(item, assignee):
            continue
        if q_text != "" and not issue_matches_query(item, needle):
            continue
        out.append(item)

    def sort_key(item: Any) -> tuple[Any, Any, int, str]:
        updated = getattr(item, "updated_at", None)
        return (
            updated is not None,
            updated or dt.datetime.min,
            int(getattr(item, "number", 0) or 0),
            str(getattr(item, "id", "") or ""),
        )

    return sorted(out, key=sort_key, reverse=True)


def parse_issue_list_int(raw: str, default_val: int) -> int:
    text = (raw or "").strip()
    if text == "":
        return default_val
    if re.fullmatch(r"[+-]?[0-9]+", text) is None:
        raise ValueError("invalid integer")
    value = int(text)
    if value < -(1 << 63) or value > (1 << 63) - 1:
        raise ValueError("value out of range")
    return value


def keep_existing_tracker_binding(v: Any, existing: Any) -> None:
    from hhcortex.repo.helpers import restore_tracker_binding

    restore_tracker_binding(v, existing)


async def normalize_sop_bindings(store: Any, project_id: str, items: Any) -> list[Any]:
    from .projects import normalize_project_sop_bindings

    real_store = store
    if real_store is not None and not hasattr(real_store, "users") and hasattr(real_store, "store"):
        real_store = real_store.store
    return await normalize_project_sop_bindings(real_store, project_id, list(items or []))


async def known_workflow(store: Any, workflow_id: str) -> bool:
    from .projects import _known_workflow

    real_store = store
    if real_store is not None and not hasattr(real_store, "catalog") and hasattr(real_store, "store"):
        real_store = real_store.store
    return await _known_workflow(real_store, workflow_id)


async def bind_requirement_playbook(handler: Any, issue: Any) -> None:
    from hhcortex.domain.issue import issue_without_sop
    from hhcortex.domain.workflow import (
        is_requirement_work_item,
        project_default_playbook,
        project_playbook,
    )

    if issue is None or not is_requirement_work_item(issue) or issue_without_sop(issue):
        return
    project = await repo_call(
        handler, "projects", ("project", "Project"), issue.project_id, default=None
    )
    if project is None:
        return
    if (issue.playbook_id or "").strip() != "":
        _, found = project_playbook(project, issue.playbook_id.strip())
        if not found:
            issue.playbook_id = ""
    if (issue.playbook_id or "").strip() == "":
        book, found = project_default_playbook(project)
        if found:
            issue.playbook_id = book.id
    book, found = project_playbook(project, issue.playbook_id)
    if not found:
        book, found = project_default_playbook(project)
    if not found or len(list(getattr(book, "bindings", None) or [])) == 0:
        return
    if (issue.workflow_id or "").strip() == "":
        issue.workflow_id = book.bindings[0].workflow_id


async def assign_issue_workflow(handler: Any, issue: Any, workflow_id: str) -> None:
    if issue is None:
        return
    unique_id = (workflow_id or "").strip()
    if unique_id == "":
        return
    if not await known_workflow(handler, unique_id):
        raise ValueError("workflow not found")
    issue.workflow_id = unique_id


async def create_issue_on_tracker(handler: Any, v: Any, target: str) -> Any:
    if not v.id:
        v.id = f"issue-{time.time_ns()}"
    await mcp_configure_sync(handler)
    sync = getattr(getattr(handler, "server", None), "sync", None)
    store = store_of(handler)
    if target == "gongfeng":
        if not v.repository_id:
            raise ValueError("同步到工蜂 Issue 需要先绑定代码仓库")
        method = getattr(sync, "create_gongfeng_issue", None) or getattr(
            sync, "CreateGongfengIssue", None
        )
        if not callable(method):
            raise RuntimeError("TAPD 同步未配置")
        return await gh.await_maybe(method(store, v))
    if target == "tapd":
        method = getattr(sync, "create_tapd_story", None) or getattr(
            sync, "CreateTAPDStory", None
        )
        if not callable(method):
            raise RuntimeError("TAPD 同步未配置")
        return await gh.await_maybe(method(store, v))
    raise ValueError("syncTarget must be gongfeng or tapd")


async def mcp_configure_sync(handler: Any) -> None:
    from . import mcp

    server = getattr(handler, "server", None)
    if server is None:
        return
    await mcp.configure_sync(server, store_of(handler))


async def write_issue_view(handler: Any, issue: Any, status: int) -> Response:
    views = await issue_deletion_views(handler, [issue])
    if views:
        return gh.json_response(views[0], status)
    payload = issue.to_wire() if callable(getattr(issue, "to_wire", None)) else issue
    return gh.json_response(payload, status)


async def issue(handler: Any, request: Request) -> Response:
    return await handler.issue(request)


class IssuesHandlers(IssueRoutesMixin, HandlerBase, IssueAttachmentsMixin):
    """Issue handler group."""

    async def importTAPD(self, request: Request) -> Response:
        try:
            req = await gh.decode(request, ImportTAPDRequest)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(req, ImportTAPDRequest):
            req = ImportTAPDRequest()
        project_id = req.project_id.strip()
        if project_id == "" or req.url.strip() == "":
            return gh.json_response({"error": "projectId and url are required"}, 400)
        from hhcortex.tracker import parse_tapd_story_url

        try:
            parse_tapd_story_url(req.url)
        except ValueError as exc:
            return gh.json_response({"error": str(exc)}, 400)
        project = await repo_call(
            self, "projects", ("project", "Project"), project_id, default=None
        )
        if project is None:
            return gh.json_response({"error": "project not found"}, 400)
        denied = await pa.require_project_writer(request, self.server, project_id)
        if denied is not None:
            return denied
        ids = tapd_import_repository_ids(req.repository_id, req.repository_ids)
        if len(ids) == 0:
            return gh.json_response({"error": "请至少选择一个代码仓库"}, 400)
        from hhcortex.domain.models import Issue

        probe = Issue(
            project_id=project_id,
            repository_ids=list(ids),
            repository_id=ids[0],
            repository_branches=(
                copy.deepcopy(req.repository_branches)
                if req.repository_branches is not None
                else None
            ),
        )
        if req.base_branch is not None:
            probe.base_branch = req.base_branch
        try:
            await bind_issue_repositories(self, probe)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        sync = getattr(self.server, "sync", None)
        if sync is None:
            return gh.json_response({"error": "TAPD 同步未配置"}, 400)
        await mcp_configure_sync(self)
        fallback_user_id = 0
        try:
            current = await ac.request_user(request, True, self.server)
        except Exception:
            current = None
        if current is not None:
            fallback_user_id = int(getattr(current, "id", 0) or 0)
        method = getattr(sync, "import_tapd_story", None) or getattr(
            sync, "ImportTAPDStory", None
        )
        try:
            if not callable(method):
                raise RuntimeError("TAPD 同步未配置")
            imported = await gh.await_maybe(method(store_of(self), project_id, req.url, fallback_user_id))
        except Exception as exc:
            return gh.respond(exc)
        issue_value = imported
        previous = copy.deepcopy(issue_value)
        try:
            await assign_issue_workflow(self, issue_value, req.workflow_id)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        await bind_requirement_playbook(self, issue_value)
        await apply_tapd_import_repositories(
            self,
            issue_value,
            previous,
            probe,
            req.base_branch is not None or req.repository_branches is not None,
        )
        try:
            await bind_issue_repositories(self, issue_value)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        await invalidate_issue_clarify_session_on_repository_change(self, issue_value, previous)
        try:
            await repo_call(self, "issues", ("put_issue", "PutIssue"), issue_value, default=None)
        except Exception as exc:
            return gh.respond(exc)
        stored = await repo_call(self, "issues", ("issue", "Issue"), issue_value.id, default=None)
        return gh.json_response(stored if stored is not None else issue_value, 200)

    async def issues(self, request: Request) -> Response:
        method = request.method.upper()
        if method == "GET":
            tasks = tasks_handlers(self.server)
            try:
                await tasks.sync_tasks()
            except Exception:
                pass
            raw_items = await repo_call(self, "issues", ("issues", "Issues"), default=[])
            query_dict = {
                "ProjectID": gh.query(request, "projectId", "").strip(),
                "Status": gh.query(request, "status", "").strip(),
                "Source": gh.query(request, "source", "").strip(),
                "Q": gh.query(request, "q", "").strip(),
                "Assignee": gh.query(request, "assignee", "").strip(),
            }
            items = filter_issues(list(raw_items or []), query_dict)
            try:
                allowed, restricted = await pa.visible_project_id_set(request, self.server)
            except Exception:
                allowed, restricted = None, False
            if restricted:
                items = [
                    item
                    for item in items
                    if getattr(item, "project_id", "") == ""
                    or (allowed is not None and getattr(item, "project_id", "") in allowed)
                ]
            for item in items:
                operations = [copy.copy(op) for op in list(getattr(item, "operations", None) or [])]
                for op in operations:
                    op.changes = None
                item.operations = operations
            query_params = request.query_params
            if "limit" not in query_params:
                try:
                    views = await issue_deletion_views(self, items)
                except Exception as exc:
                    return gh.respond(exc)
                return gh.json_response(views if views is not None else [], 200)
            try:
                limit = parse_issue_list_int(gh.query(request, "limit", ""), ISSUE_LIST_DEFAULT_LIMIT)
            except ValueError:
                return gh.json_response({"error": "limit 必须是整数"}, 400)
            if limit < 1:
                limit = ISSUE_LIST_DEFAULT_LIMIT
            limit = min(limit, ISSUE_LIST_MAX_LIMIT)
            offset = 0
            raw_offset = gh.query(request, "offset", "")
            if "offset" in query_params and raw_offset.strip() != "":
                try:
                    offset = parse_issue_list_int(raw_offset, 0)
                except ValueError:
                    return gh.json_response({"error": "offset 必须是非负整数"}, 400)
                if offset < 0:
                    return gh.json_response({"error": "offset 必须是非负整数"}, 400)
            total = len(items)
            offset = min(offset, total)
            end = min(offset + limit, total)
            page = items[offset:end]
            try:
                views = await issue_deletion_views(self, page)
            except Exception as exc:
                return gh.respond(exc)
            return gh.json_response(
                {
                    "items": views if views is not None else [],
                    "total": total,
                    "offset": offset,
                    "limit": limit,
                    "hasMore": end < total,
                },
                200,
            )
        if method in ("PUT", "POST"):
            try:
                req, image_files, attachment_files = await decode_issue_write(request)
            except gh.HTTPError as exc:
                return gh.respond(exc)
            return await self._save_issue_write(request, req, image_files, attachment_files)
        return gh.not_found_text()

    async def _save_issue_write(
        self,
        request: Request,
        req: IssueWriteRequest,
        image_files: list[Any],
        attachment_files: list[Any],
    ) -> Response:
        from hhcortex.domain.models import Issue
        from hhcortex.domain.user import DomainError

        v = req.issue
        if not isinstance(v, Issue):
            v = Issue.from_wire(v)
        v.operations = []
        branches_provided = v.repository_branches is not None
        existing = None
        if v.id != "":
            existing = await repo_call(self, "issues", ("issue", "Issue"), v.id, default=None)
        found = existing is not None
        if not found:
            existing = Issue()
        v.conversation_session_id = ""
        if found:
            v.conversation_session_id = existing.conversation_session_id
        started = v.clarification.started_at
        if started is not None and started > now_utc_plus_minute():
            return gh.json_response({"error": "澄清开始时间不能晚于当前时间"}, 400)
        if req.tapd_id is not None:
            v.tapd_id = req.tapd_id.strip()
        elif found:
            v.tapd_id = existing.tapd_id
        if found:
            denied = await pa.require_project_writer(
                request, self.server, v.project_id, existing.project_id
            )
            if denied is not None:
                return denied
            v = merge_issue_edit(v, existing)
        else:
            denied = await pa.require_project_writer(request, self.server, v.project_id)
            if denied is not None:
                return denied
        if (len(image_files) > 0 or len(attachment_files) > 0) and (
            found or (req.sync_target != "" and req.sync_target.casefold() != "local")
        ):
            return gh.json_response({"error": "附件只能随新需求一起保存到平台"}, 400)
        if (
            found
            and req.base_branch is not None
            and req.base_branch.strip() != ""
            and req.base_branch.strip() == existing.base_branch.strip()
        ):
            req.base_branch = None
        if req.base_branch is not None:
            v.base_branch = req.base_branch
            if not branches_provided:
                v.repository_branches = None
        if found and req.base_branch is None and not branches_provided:
            await inherit_issue_repository_branches(self, v, existing)
        if found and req.base_branch is None:
            await normalize_legacy_issue_base_branch(self, v)
        if not found and v.assignee_user_id == 0:
            try:
                current = await ac.request_user(request, True, self.server)
            except Exception:
                current = None
            if current is not None and int(getattr(current, "id", 0) or 0) > 0:
                v.assignee_user_id = int(getattr(current, "id", 0) or 0)
        if v.project_id == "" or v.title == "":
            return gh.json_response({"error": "projectId and title are required"}, 400)
        if v.status == "":
            v.status = "backlog"
        if v.priority == "":
            v.priority = "medium"
        project = await repo_call(
            self, "projects", ("project", "Project"), v.project_id, default=None
        )
        if project is None:
            return gh.json_response({"error": "project not found"}, 400)
        apply_issue_relation_edit(v, req, existing, found)
        from hhcortex.domain.issue import validate_issue_relations

        lang = request_language(request)
        project_issues = await repo_call(
            self, "issues", ("project_issues", "ProjectIssues"), v.project_id, default=[]
        )
        try:
            validate_issue_relations(v, list(project_issues or []), lang)
        except DomainError as exc:
            return gh.json_response({"error": str(exc)}, 400)
        await bind_requirement_playbook(self, v)
        if v.assignee_user_id > 0:
            assignee = await repo_call(
                self, "users", ("user", "User"), v.assignee_user_id, default=None
            )
            if assignee is None:
                return gh.json_response({"error": "assignee must reference an existing user"}, 400)
        try:
            await bind_issue_repositories(self, v)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        try:
            await bind_issue_runner(
                self, request, v, req.execution_runner_id, existing, found
            )
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if found:
            await invalidate_issue_clarify_session_on_repository_change(self, v, existing)
        if req.sync_target.casefold() == "tapd" and v.kind == "":
            v.kind = "requirement"
        try:
            validate_manual_tapd_id(v, req.sync_target)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if found:
            keep_existing_tracker_binding(v, existing)
        else:
            v.operations = []
            keep_existing_tracker_binding(v, Issue())
        from hhcortex.repo.helpers import issue_bound_to_tracker

        if not found and not issue_bound_to_tracker(v):
            target = req.sync_target.strip().lower()
            if target in ("gongfeng", "tapd"):
                try:
                    created = await create_issue_on_tracker(self, v, target)
                except Exception as exc:
                    return gh.respond(exc)
                stored = await repo_call(
                    self, "issues", ("issue", "Issue"), created.id, default=None
                )
                if stored is not None and stored.id != "":
                    await record_issue_operation(self, request, stored, "create", "创建需求")
                    try:
                        await repo_call(
                            self, "issues", ("put_issue", "PutIssue"), stored, default=None
                        )
                    except Exception as exc:
                        return gh.respond(exc)
                    stored = await repo_call(
                        self, "issues", ("issue", "Issue"), stored.id, default=None
                    )
                return await write_issue_view(self, stored if stored is not None else created, 200)
            if target in ("", "local"):
                if v.kind == "":
                    v.kind = "requirement"
                v.source = "local"
                v.external_ref = None
            else:
                return gh.json_response(
                    {"error": "syncTarget 只能是 local、gongfeng 或 tapd"}, 400
                )
        if v.id == "":
            v.id = f"issue-{time.time_ns()}"
        if not found:
            await record_issue_operation(self, request, v, "create", "创建需求")
        else:
            detail, changes = issue_change_detail(existing, v)
            if changes:
                await record_issue_operation(self, request, v, "update", detail, changes)
        images: list[Any] = []
        if len(image_files) > 0:
            try:
                images = await read_issue_images(image_files)
            except gh.HTTPError as exc:
                return gh.respond(exc)
        attachments: list[Any] = []
        if len(attachment_files) > 0:
            try:
                attachments = await read_issue_attachments(attachment_files)
            except gh.HTTPError as exc:
                return gh.respond(exc)
        issues_repo = getattr(store_of(self), "issues", None)

        def relate(prepared: Any, current_issues: list[Any]) -> None:
            stored_issue = None
            local_found = False
            for other in current_issues:
                if getattr(other, "id", "") == prepared.id:
                    stored_issue = other
                    local_found = True
                    break
            if stored_issue is None:
                stored_issue = Issue()
            apply_issue_relation_edit(prepared, req, stored_issue, local_found)
            validate_issue_relations(prepared, current_issues, lang)

        invalid: Exception | None = None
        put_err: Exception | None = None
        try:
            if issues_repo is None or not callable(
                getattr(issues_repo, "put_issue_with_relations", None)
            ):
                put_err = RuntimeError("issue repository is not configured")
            else:
                await issues_repo.put_issue_with_relations(v, images, attachments, relate)
        except DomainError as exc:
            invalid = exc
        except Exception as exc:
            put_err = exc
        if invalid is not None:
            return gh.json_response({"error": str(invalid)}, 400)
        if put_err is not None:
            return gh.respond(put_err)
        stored = await repo_call(self, "issues", ("issue", "Issue"), v.id, default=None)
        return await write_issue_view(self, stored if stored is not None else v, 200)

    async def clarifyModels(self, request: Request, issue: Any) -> Response:
        denied = await pa.require_project_writer(request, self.server, issue.project_id)
        if denied is not None:
            return denied
        try:
            user = await repo_call(
                self, "issues", ("responsible_user", "ResponsibleUser"), issue, default=None
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        if user is None:
            return gh.json_response({"error": "需求责任人或项目 Owner 未关联有效用户"}, 400)
        catalog = personal_code_buddy_catalog(request, user)
        catalog.engines = assistant_engine_options(user, False)
        try:
            from hhcortex.domain.models import AssistantDefaults

            defaults = getattr(user, "assistant_defaults", None)
            if defaults is not None and defaults != AssistantDefaults():
                catalog.preferences = defaults
        except Exception:
            pass
        models, _pending = assistant_engine_models(request, user, None)
        catalog.models = selectable_code_buddy_models(list(catalog.models or [])) + list(
            models or []
        )
        return gh.json_response(
            catalog, 200, {"cache-control": "private, no-store"}
        )

    async def issueImage(self, request: Request, issue: Any) -> Response:
        image_id = str(request.path_params.get("imageId", "") or "")
        return await issue_image_response(self, issue, image_id)

    async def applyTAPDImportRepositories(
        self, issue: Any, previous: Any, probe: Any, explicit_branches: bool
    ) -> None:
        await apply_tapd_import_repositories(
            self, issue, previous, probe, explicit_branches
        )

    async def bindIssueRepositories(self, issue: Any) -> None:
        await bind_issue_repositories(self, issue)

    async def normalizeIssueSOPBindings(self, project_id: str, bindings: Any) -> list[Any]:
        return await normalize_sop_bindings(self, project_id, bindings)

    async def knownWorkflow(self, workflow_id: str) -> bool:
        return await known_workflow(self, workflow_id)

    async def bindRequirementPlaybook(self, issue: Any) -> None:
        await bind_requirement_playbook(self, issue)

    async def assignIssueWorkflow(self, issue: Any, workflow_id: str) -> None:
        await assign_issue_workflow(self, issue, workflow_id)

    async def createIssueOnTracker(self, v: Any, target: str) -> Any:
        return await create_issue_on_tracker(self, v, target)

    async def recordIssueOperation(
        self, request: Request, issue: Any, action: str, detail: str, changes: Any = None
    ) -> None:
        await record_issue_operation(self, request, issue, action, detail, changes)

    async def appendStoredOperation(
        self, request: Request, issue_id: str, action: str, detail: str
    ) -> Any:
        return await append_stored_operation(self, request, issue_id, action, detail)

    async def writeIssueView(self, request: Request, status: int, issue: Any) -> Response:
        return await write_issue_view(self, issue, status)

    async def issueDeletionViews(self, issues: list[Any] | None) -> list[dict[str, Any]] | None:
        return await issue_deletion_views(self, issues)


def now_utc_plus_minute() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=1)


def issues_handlers(server: Any) -> IssuesHandlers:
    handlers = getattr(server, "handlers", None)
    if not isinstance(handlers, dict):
        handlers = {}
        try:
            server.handlers = handlers
        except Exception:
            pass
    existing = handlers.get("issues")
    if existing is None:
        existing = getattr(server, "issues", None)
    if not isinstance(existing, IssuesHandlers):
        existing = IssuesHandlers(server)
    handlers["issues"] = existing
    try:
        server.issues = existing
    except Exception:
        pass
    return existing


def register_routes(server: Any) -> None:
    handler = issues_handlers(server)
    if not getattr(server, "_issues_collection_routes_registered", False):
        server.post("/api/issues/import-tapd", handler.importTAPD)
        server.get("/api/issues", handler.issues)
        server.put("/api/issues", handler.issues)
        server.post("/api/issues", handler.issues)
        try:
            server._issues_collection_routes_registered = True
        except Exception:
            pass
    from . import issue_routes

    issue_routes.register_routes(server)


__all__ = [
    "CLARIFICATION_HEADING",
    "ENGLISH_CLARIFICATION_HEADING",
    "ISSUE_LIST_DEFAULT_LIMIT",
    "ISSUE_LIST_MAX_LIMIT",
    "LEGACY_CLARIFICATION_HEADING",
    "ImportTAPDRequest",
    "IssueRoute",
    "IssueRoutesMixin",
    "IssuesHandlers",
    "actor_label",
    "append_clarification_description",
    "append_stored_operation",
    "apply_tapd_import_repositories",
    "assign_issue_workflow",
    "bind_issue_repositories",
    "bind_requirement_playbook",
    "clarification_comment",
    "csv_contains_fold",
    "filter_issues",
    "fuzzy_issue_title_match",
    "issue",
    "issueRoutes",
    "issue_change_detail",
    "issue_change_prefix",
    "issue_description_changes",
    "issue_field_change",
    "issue_matches_assignee",
    "issue_matches_query",
    "issue_status_name",
    "issues_handlers",
    "keep_existing_tracker_binding",
    "known_workflow",
    "merge_issue_edit",
    "normalize_issue_title_search",
    "normalize_sop_bindings",
    "parse_issue_list_int",
    "promote_clarified_issue_todo",
    "register_routes",
    "split_clarification_description",
    "tapd_import_repository_ids",
    "validate_manual_tapd_id",
    "write_issue_view",
]

tapdImportRepositoryIDs = tapd_import_repository_ids
applyTAPDImportRepositories = apply_tapd_import_repositories
mergeIssueEdit = merge_issue_edit
validateManualTapdID = validate_manual_tapd_id
actorLabel = actor_label
recordIssueOperation = record_issue_operation
appendStoredOperation = append_stored_operation
issueStatusName = issue_status_name
issueChangeDetail = issue_change_detail
issueFieldChange = issue_field_change
issueChangePrefix = issue_change_prefix
issueAuditRepositoryIDs = issue_audit_repository_ids
issueDescriptionChanges = issue_description_changes
promoteClarifiedIssueTodo = promote_clarified_issue_todo
appendClarificationDescription = append_clarification_description
splitClarificationDescription = split_clarification_description
clarificationComment = clarification_comment
bindIssueRepositories = bind_issue_repositories
filterIssues = filter_issues
issueMatchesAssignee = issue_matches_assignee
issueMatchesQuery = issue_matches_query
fuzzyIssueTitleMatch = fuzzy_issue_title_match
normalizeIssueTitleSearch = normalize_issue_title_search
csvContainsFold = csv_contains_fold
parseIssueListInt = parse_issue_list_int
keepExistingTrackerBinding = keep_existing_tracker_binding
normalizeSOPBindings = normalize_sop_bindings
bindRequirementPlaybook = bind_requirement_playbook
assignIssueWorkflow = assign_issue_workflow
knownWorkflow = known_workflow
createIssueOnTracker = create_issue_on_tracker
writeIssueView = write_issue_view
issuesHandlers = issues_handlers