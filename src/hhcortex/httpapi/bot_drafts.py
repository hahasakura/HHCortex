"""Pending platform-write drafts of IM Bots in confirm mode.

The assistant runs with platform writes
blocked and submits drafts; the drafts are frozen in bot_pending_drafts and the
chat reply carries a summary and a link to /bot-approve.html#draft=<id>. Only
the bound platform user can open and confirm the draft, after the server
re-checks the binding, the Bot configuration, project permission, expiry and
the frozen parameters.
"""



from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh

logger = logging.getLogger(__name__)

BOT_DRAFT_RESOURCES = {
    "issues": "需求",
    "workflows": "LOOP",
    "agents": "角色",
    "projects": "项目",
    "rules": "规则",
    "skills": "技能",
    "schedule_jobs": "定时任务",
    "runs": "运行",
    "assistant_tasks": "AI 助手任务",
    "sandboxes": "沙箱",
    "dockerfiles": "Dockerfile",
    "environments": "环境安装脚本",
    "business_domains": "业务领域",
    "repositories": "仓库",
}

BOT_DRAFT_VERBS = {
    "save": "保存",
    "delete": "删除",
    "dispatch": "派发",
    "start": "启动",
    "cancel": "取消",
    "reject": "退回",
    "run": "运行",
    "restore": "恢复",
    "pass": "通过",
    "retry": "重试",
    "pause": "暂停",
    "resume": "继续",
    "reopen": "重新打开",
    "publish": "发布",
    "clone": "复制",
}

BOT_DRAFT_CARD_SOP_LIMIT = 60

BOT_DRAFT_PENDING = "pending"
BOT_DRAFT_EXECUTED = "executed"
BOT_DRAFT_EXECUTING = "executing"
BOT_DRAFT_FAILED = "failed"
BOT_DRAFT_NEEDS_REVIEW = "needs_review"
BOT_DRAFT_EXPIRED = "expired"
BOT_DRAFT_CANCELLED = "cancelled"

BOT_DRAFT_DEFAULT_SOP = "__default__"


def _trim(value: Any) -> str:
    return str(value or "").strip()


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def _limit_runes(text: str, maximum: int) -> str:
    runes = list(text or "")
    if maximum <= 0:
        return ""
    if len(runes) <= maximum:
        return "".join(runes)
    return "".join(runes[:maximum]) + "…"


def _truncate_runes(text: str, maximum: int) -> str:
    return _limit_runes(_trim(text), maximum)


def _camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(part[:1].upper() + part[1:] for part in parts[1:])


def _draft_get(draft: Any, name: str, default: Any = None) -> Any:
    if isinstance(draft, dict):
        if name in draft:
            return draft[name]
        camel = _camel(name)
        if camel in draft:
            return draft[camel]
        return default
    if hasattr(draft, name):
        return getattr(draft, name)
    camel = _camel(name)
    if hasattr(draft, camel):
        return getattr(draft, camel)
    return default


def _draft_set(draft: Any, name: str, value: Any) -> None:
    if isinstance(draft, dict):
        draft[name] = value
        return
    try:
        setattr(draft, name, value)
    except Exception:
        pass


def _normalize_draft(raw: Any) -> dict[str, Any]:
    tool = _draft_get(raw, "tool", "")
    body = _draft_get(raw, "body", "")
    if body is None:
        body = ""
    warnings = _draft_get(raw, "warnings", []) or []
    if not isinstance(warnings, list):
        warnings = []
    review = _draft_get(raw, "review", None)
    proposal = _draft_get(raw, "proposal", None)
    out: dict[str, Any] = {
        "tool": "" if tool is None else str(tool),
        "body": body,
        "saved": bool(_draft_get(raw, "saved", False)),
        "auto": bool(_draft_get(raw, "auto", False)),
        "warnings": [str(item) for item in warnings],
        "save_error": str(_draft_get(raw, "save_error", "") or ""),
        "result": str(_draft_get(raw, "result", "") or ""),
        "review": review,
        "proposal": proposal,
        "decision": str(_draft_get(raw, "decision", "") or ""),
    }
    path = _draft_get(raw, "path", None)
    if path is not None:
        out["path"] = path
    query = _draft_get(raw, "query", None)
    if query is not None:
        out["query"] = query
    return out


def _parse_drafts(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, list):
        if any(not isinstance(item, dict) for item in raw):
            raise ValueError("invalid draft list")
        return [_normalize_draft(item) for item in raw]
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8")
    elif isinstance(raw, str):
        text = raw
    else:
        raise TypeError("invalid draft JSON")
    if text.strip() == "":
        raise ValueError("unexpected end of JSON input")
    data = json.loads(text)
    if data is None:
        return []
    if not isinstance(data, list):
        raise TypeError("invalid draft list")
    if any(not isinstance(item, dict) for item in data):
        raise TypeError("invalid draft item")
    return [_normalize_draft(item) for item in data]


def _body_wire_value(body: Any) -> tuple[Any, bool]:
    if body is None:
        return None, False
    if isinstance(body, (bytes, bytearray)):
        raw = bytes(body)
        if len(raw) == 0:
            return None, False
        return json.loads(raw.decode("utf-8")), True
    if isinstance(body, str):
        if body == "":
            return None, False
        return json.loads(body), True
    return body, True


def _go_draft(draft: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"tool": str(_draft_get(draft, "tool", "") or "")}
    path = _draft_get(draft, "path", None)
    if path:
        out["path"] = path
    query = _draft_get(draft, "query", None)
    if query:
        out["query"] = query
    body, present = _body_wire_value(_draft_get(draft, "body", ""))
    if present:
        out["body"] = body
    if bool(_draft_get(draft, "saved", False)):
        out["saved"] = True
    if bool(_draft_get(draft, "auto", False)):
        out["auto"] = True
    warnings = _draft_get(draft, "warnings", []) or []
    if warnings:
        out["warnings"] = [str(item) for item in warnings]
    save_error = str(_draft_get(draft, "save_error", "") or "")
    if save_error != "":
        out["saveError"] = save_error
    review = _draft_get(draft, "review", None)
    if review is not None:
        to_wire = getattr(review, "to_wire", None)
        out["review"] = to_wire() if callable(to_wire) else review
    proposal = _draft_get(draft, "proposal", None)
    if proposal is not None:
        to_wire = getattr(proposal, "to_wire", None)
        out["proposal"] = to_wire() if callable(to_wire) else proposal
    decision = str(_draft_get(draft, "decision", "") or "")
    if decision != "":
        out["decision"] = decision
    return out


def _serialize_drafts(drafts: list[Any]) -> str:
    return gh.go_json_marshal([_go_draft(draft) for draft in drafts])


def _body_parsed(body: Any) -> dict[str, Any] | None:
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray, str)):
        if isinstance(body, (bytes, bytearray)):
            text = bytes(body).decode("utf-8", errors="replace")
        else:
            text = body
        if text.strip() == "":
            return {}
        try:
            value = json.loads(text)
        except Exception:
            return None
        if value is None:
            return {}
        return value if isinstance(value, dict) else None
    if body is None:
        return {}
    return None


def bot_draft_label(tool: Any) -> str:
    value = _trim(tool)
    index = value.rfind("_")
    if index > 0:
        verb = BOT_DRAFT_VERBS.get(value[index + 1 :])
        if verb is not None:
            resource = BOT_DRAFT_RESOURCES.get(value[:index])
            if resource is not None:
                return verb + resource
    try:
        from .agent_tool_catalog import assistant_public_operations

        op = assistant_public_operations().get(value)
    except Exception:
        op = None
    if op is not None:
        description = _trim(_get(op, "description", "Description", default=""))
        if description != "":
            return _truncate_runes(description.split(".", 1)[0], 40)
    return value


def set_draft_body_field(body: Any, key: str, value: Any) -> Any:
    was_dict = isinstance(body, dict)
    was_bytes = isinstance(body, (bytes, bytearray))
    obj: dict[str, Any] = {}
    parsed = _body_parsed(body)
    if parsed is not None:
        obj = dict(parsed)
    if value is None:
        obj.pop(key, None)
    else:
        obj[key] = value
    try:
        encoded = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except Exception:
        return body
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        encoded = encoded.replace(char, escape)
    if was_dict:
        return obj
    if was_bytes:
        return encoded.encode("utf-8")
    return encoded


def bot_draft_created_issue(d: Any) -> str:
    tool = _trim(_draft_get(d, "tool", ""))
    if tool != "issues_save":
        return ""
    result = _draft_get(d, "result", "")
    if not isinstance(result, (str, bytes, bytearray)) or result == "":
        return ""
    try:
        created = json.loads(result if isinstance(result, str) else bytes(result).decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(created, dict):
        return ""
    ident = created.get("id")
    if not isinstance(ident, str):
        return ""
    return ident.strip()


def bot_result_run_id(result: Any) -> str:
    if not isinstance(result, (str, bytes, bytearray)) or result == "":
        return ""
    try:
        task = json.loads(result if isinstance(result, str) else bytes(result).decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(task, dict):
        return ""
    run_id = task.get("runId")
    if not isinstance(run_id, str):
        return ""
    return run_id.strip()


def bot_run_label(run_id: Any) -> str:
    value = str(run_id or "")
    if value == "":
        return ""
    return "（运行 " + value + "）"


def bot_draft_summary_text(d: Any) -> str:
    label = bot_draft_label(_draft_get(d, "tool", ""))
    target = ""
    body = _body_parsed(_draft_get(d, "body", ""))
    if isinstance(body, dict):
        for key in ("title", "name", "id"):
            value = body.get(key)
            if isinstance(value, str) and value.strip() != "":
                target = _truncate_runes(value, 60)
                break
    if target == "":
        try:
            from .assistant_approval import assistant_draft_ref_id

            target = assistant_draft_ref_id(d)
        except Exception:
            target = ""
    if target != "":
        return label + "：" + target
    return label


def bot_draft_summary_line_for(d: Any, repository: str, sop: str) -> str:
    line = bot_draft_summary_text(d)
    if repository != "":
        line += "（仓库：" + repository + "）"
    if sop != "":
        line += "（LOOP：" + sop + "）"
    return line


def bot_draft_summary_line_sop(d: Any, sop: str) -> str:
    return bot_draft_summary_line_for(d, "", sop)


def bot_draft_summary_line(d: Any) -> str:
    return bot_draft_summary_line_sop(d, "")


def bot_draft_without_sop(d: Any) -> bool:
    if _trim(_draft_get(d, "tool", "")) != "issues_save":
        return False
    body = _body_parsed(_draft_get(d, "body", ""))
    if body is None:
        return False
    raw = body.get("sopMode")
    if raw is None:
        sop_mode = ""
    elif isinstance(raw, str):
        sop_mode = raw
    else:
        return False
    return sop_mode.strip().lower() == "none"


def bot_draft_issue_repository(d: Any) -> str:
    body = _body_parsed(_draft_get(d, "body", ""))
    if body is None:
        return ""
    ids = body.get("repositoryIds")
    if isinstance(ids, list):
        for item in ids:
            if isinstance(item, str) and item.strip() != "":
                return item.strip()
    value = body.get("repositoryId")
    if isinstance(value, str):
        return value.strip()
    return ""


def _store_of(handler: Any) -> Any:
    if handler is None:
        return None
    return getattr(handler, "store", None) or getattr(handler, "repo", None)


def _sub(store: Any, name: str) -> Any:
    if store is None:
        return None
    return getattr(store, name, None)


async def _call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    return default


def _target(handler: Any, suberepo: str, names: tuple[str, ...]) -> Any:
    store = _store_of(handler)
    if store is None:
        return None
    for name in names:
        if callable(getattr(store, name, None)):
            return store
    return _sub(store, suberepo)


async def _lookup(handler: Any, suberepo: str, names: tuple[str, ...], ident: Any, *extra: Any) -> Any:
    try:
        return await _call(_target(handler, suberepo, names), names, ident, *extra, default=None)
    except Exception:
        return None


async def _list_all(handler: Any, suberepo: str, names: tuple[str, ...]) -> list[Any]:
    try:
        value = await _call(_target(handler, suberepo, names), names, default=[])
    except Exception:
        return []
    return list(value or [])


async def _value_with_args(
    handler: Any, suberepo: str, names: tuple[str, ...], *args: Any, default: Any = ""
) -> Any:
    try:
        return await _call(_target(handler, suberepo, names), names, *args, default=default)
    except Exception:
        return default


async def _notification_bot(handler: Any, bot_id: str) -> Any:
    value = await _lookup(handler, "notifications", ("notification_bot", "NotificationBot"), bot_id)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0] if value[1] else None
    return value


async def _project(handler: Any, project_id: str) -> Any:
    value = await _lookup(handler, "projects", ("project", "Project"), project_id)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0] if value[1] else None
    return value


async def _user(handler: Any, user_id: int) -> Any:
    value = await _lookup(handler, "users", ("user", "User"), user_id)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0] if value[1] else None
    return value


async def _workflow(handler: Any, workflow_id: str) -> Any:
    value = await _lookup(handler, "catalog", ("workflow", "Workflow"), workflow_id)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0] if value[1] else None
    return value


async def _workflows(handler: Any) -> list[Any]:
    return await _list_all(handler, "catalog", ("workflows", "Workflows"))


async def _repository(handler: Any, repository_id: str) -> Any:
    value = await _lookup(handler, "catalog", ("repository", "Repository"), repository_id)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0] if value[1] else None
    return value


async def _repositories(handler: Any) -> list[Any]:
    return await _list_all(handler, "catalog", ("repositories", "Repositories"))


async def _issue_exists(handler: Any, issue_id: str) -> bool:
    value = await _lookup(handler, "issues", ("issue", "Issue"), issue_id)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return bool(value[1]) and value[0] is not None
    return value is not None


async def _bot_user_binding(handler: Any, scope: str, sender_id: str) -> Any:
    value = await _lookup(handler, "users", ("bot_user_binding", "BotUserBinding"), scope, sender_id)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0] if value[1] else None
    return value


def _assistant_repo(handler: Any, names: tuple[str, ...]) -> Any:
    store = _store_of(handler)
    if store is None:
        return None
    for name in names:
        if callable(getattr(store, name, None)):
            return store
    assistant = getattr(store, "assistant", None)
    if assistant is not None:
        return assistant
    return store


async def _assistant_call(handler: Any, names: tuple[str, ...], *args: Any) -> Any:
    repo = _assistant_repo(handler, names)
    method = None
    for name in names:
        candidate = getattr(repo, name, None) if repo is not None else None
        if callable(candidate):
            method = candidate
            break
    if method is None:
        raise RuntimeError("assistant repo unavailable")
    return await gh.await_maybe(method(*args))


async def _bot_pending_draft(handler: Any, draft_id: str, now: datetime) -> Any:
    return await _assistant_call(handler, ("bot_pending_draft", "BotPendingDraft"), draft_id, now)


async def _create_bot_pending_draft(handler: Any, draft: Any, now: datetime) -> Any:
    return await _assistant_call(
        handler, ("create_bot_pending_draft", "CreateBotPendingDraft"), draft, now
    )


async def _begin_bot_pending_draft(handler: Any, draft_id: str, user_id: int, now: datetime) -> Any:
    return await _assistant_call(
        handler, ("begin_bot_pending_draft", "BeginBotPendingDraft"), draft_id, user_id, now
    )


async def _finish_bot_pending_draft(
    handler: Any, draft_id: str, status: str, result: str, now: datetime
) -> None:
    await _assistant_call(
        handler,
        ("finish_bot_pending_draft", "FinishBotPendingDraft"),
        draft_id,
        status,
        result,
        now,
    )


async def _cancel_bot_pending_draft(
    handler: Any, draft_id: str, user_id: int, reason: str, now: datetime
) -> None:
    await _assistant_call(
        handler,
        ("cancel_bot_pending_draft", "CancelBotPendingDraft"),
        draft_id,
        user_id,
        reason,
        now,
    )


def _empty_pending_draft() -> Any:
    try:
        from hhcortex.domain.models import BotPendingDraft

        return BotPendingDraft()
    except Exception:
        return {}


def _identity_scope(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import identity_scope

        return identity_scope(bot)
    except Exception:
        channel = str(getattr(bot, "channel", "") or "").strip()
        bot_id = str(getattr(bot, "bot_id", "") or "")
        if channel in ("", "wecom"):
            return bot_id
        return str(getattr(bot, "id", "") or "")


def _channel_kind(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import channel_kind

        return channel_kind(bot)
    except Exception:
        value = str(getattr(bot, "channel", "") or "").strip().lower()
        return value or "wecom"


def _effective_write_approval(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import effective_write_approval

        return effective_write_approval(bot)
    except Exception:
        value = str(getattr(bot, "write_approval", "") or "")
        if value in ("readonly", "auto", "confirm"):
            return value
        if _channel_kind(bot) == "wecom":
            return "auto"
        return "readonly"


def _usable_public_url(base: str) -> bool:
    try:
        from hhcortex.domain.platform_settings import usable_public_url

        return usable_public_url(base)
    except Exception:
        value = (base or "").strip()
        return value.startswith(("http://", "https://"))


def _public_base(handler: Any) -> str:
    try:
        from .bot_identities import _resolve_public_url

        return str(_resolve_public_url(handler) or "").strip().rstrip("/")
    except Exception:
        return ""


async def bot_workflow_name(handler: Any, workflow_id: str) -> str:
    wf = await _workflow(handler, workflow_id)
    if wf is not None:
        name = str(getattr(wf, "name", "") or "")
        if name.strip() != "":
            return name
    if workflow_id == "":
        return "未绑定"
    return workflow_id


async def bot_repository_name(handler: Any, repository_id: str) -> str:
    repo = await _repository(handler, repository_id)
    if repo is not None:
        name = str(getattr(repo, "name", "") or "")
        if name.strip() != "":
            return name
    return repository_id


async def bot_default_repository(handler: Any, project_id: str) -> tuple[str, str]:
    project = await _project(handler, project_id)
    if project is None:
        return "", ""
    default_id = _trim(getattr(project, "default_repository_id", "") or "")
    if default_id == "":
        return "", ""
    return default_id, await bot_repository_name(handler, default_id)


async def bot_draft_repositories(handler: Any, project_id: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for repo in await _repositories(handler):
        if str(getattr(repo, "project_id", "") or "") != project_id:
            continue
        name = _trim(getattr(repo, "name", "") or "")
        if name == "":
            name = str(getattr(repo, "id", "") or "")
        out.append({"id": str(getattr(repo, "id", "") or ""), "name": name})
    out.sort(key=lambda item: item["name"])
    return out


async def bot_draft_repository_label(handler: Any, project_id: str, explicit: str) -> str:
    if explicit != "":
        return await bot_repository_name(handler, explicit)
    _, name = await bot_default_repository(handler, project_id)
    if name != "":
        return "项目默认 · " + name
    if len(await bot_draft_repositories(handler, project_id)) == 0:
        return ""
    return "不绑定"


async def bot_draft_workflows(handler: Any, project_id: str, *include: str) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []

    def add(ident: str, name: str) -> None:
        if ident == "" or ident in seen:
            return
        seen.add(ident)
        out.append({"id": ident, "name": name})

    generic: list[Any] = []
    for wf in await _workflows(handler):
        if str(getattr(wf, "status", "") or "") == "archived":
            continue
        wf_id = str(getattr(wf, "id", "") or "")
        wf_project = str(getattr(wf, "project_id", "") or "")
        if bool(getattr(wf, "generic", False)):
            generic.append(wf)
        elif wf_project == project_id or wf_project == "" or bool(getattr(wf, "shared", False)):
            add(wf_id, str(getattr(wf, "name", "") or ""))
    for ident in include:
        name = await bot_workflow_name(handler, ident)
        add(ident, name)
    out.sort(key=lambda item: item["name"])
    for wf in generic:
        add(str(getattr(wf, "id", "") or ""), "通用 · " + str(getattr(wf, "name", "") or ""))
    return out


async def bot_draft_new_issue(handler: Any, d: Any) -> bool:
    if _trim(_draft_get(d, "tool", "")) != "issues_save":
        return False
    body = _body_parsed(_draft_get(d, "body", ""))
    if body is None:
        return False
    ident = body.get("id")
    return not (
        isinstance(ident, str)
        and ident.strip() != ""
        and await _issue_exists(handler, ident.strip())
    )


async def bot_draft_issue_sop(handler: Any, project_id: str, d: Any) -> tuple[str, str, bool]:
    if not await bot_draft_new_issue(handler, d) or bot_draft_without_sop(d):
        return "", "", False
    body = _body_parsed(_draft_get(d, "body", ""))
    if not isinstance(body, dict):
        body = {}
    source = body.get("source") if isinstance(body.get("source"), str) else ""
    kind = body.get("kind") if isinstance(body.get("kind"), str) else ""
    explicit = body.get("workflowId") if isinstance(body.get("workflowId"), str) else ""
    default = await _value_with_args(
        handler,
        "issues",
        ("default_issue_workflow", "DefaultIssueWorkflow"),
        project_id,
        source,
        kind,
        default="",
    )
    return explicit.strip(), str(default or ""), True


async def bot_draft_issue_workflow(handler: Any, project_id: str, d: Any) -> tuple[str, bool]:
    explicit, default, ok = await bot_draft_issue_sop(handler, project_id, d)
    if explicit != "":
        return explicit, ok
    return default, ok


async def bot_draft_new_issues(
    handler: Any, project_id: str, drafts: list[Any]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    def_repo, def_repo_name = await bot_default_repository(handler, project_id)
    for index, draft in enumerate(drafts or []):
        explicit, default, ok = await bot_draft_issue_sop(handler, project_id, draft)
        if not ok:
            continue
        issue: dict[str, Any] = {
            "index": index,
            "title": bot_draft_summary_text(draft),
            "workflowId": explicit,
            "defaultWorkflowId": default,
            "defaultWorkflowName": await bot_workflow_name(handler, default),
            "repositoryId": bot_draft_issue_repository(draft),
        }
        if def_repo != "":
            issue["defaultRepositoryId"] = def_repo
        if def_repo_name != "":
            issue["defaultRepositoryName"] = def_repo_name
        out.append(issue)
    return out


def bot_draft_card_choices(d: Any, start: bool = False) -> list[dict[str, Any]] | None:
    sop = _get(d, "sop", default=None)
    if isinstance(d, dict):
        sop = d.get("sop")
    if sop is None:
        return None
    choice = str(_get(d, "choice", default="") or "")
    repo_choice = str(_get(d, "repo_choice", "repoChoice", default="") or "")
    if choice == "" and repo_choice == "":
        return None
    if choice != "":
        selected = choice
    else:
        selected = str(_get(sop, "workflow_id", "workflowId", default="") or "")
        if selected == "":
            selected = BOT_DRAFT_DEFAULT_SOP
    if repo_choice != "":
        selected_repo = repo_choice
    else:
        selected_repo = str(_get(sop, "repository_id", "repositoryId", default="") or "")
        if selected_repo == "":
            selected_repo = BOT_DRAFT_DEFAULT_SOP

    def pick(value: str) -> str:
        return "" if value == BOT_DRAFT_DEFAULT_SOP else value

    return [
        {
            "index": int(_get(sop, "index", default=0) or 0),
            "workflowId": pick(selected),
            "repositoryId": pick(selected_repo),
            "start": bool(start),
        }
    ]


async def bot_draft_view(handler: Any, draft: Any) -> dict[str, Any]:
    to_wire = getattr(draft, "to_wire", None)
    if callable(to_wire):
        view = dict(to_wire())
    elif isinstance(draft, dict):
        view = dict(draft)
    else:
        view = {
            "id": str(_get(draft, "id", default="") or ""),
            "configId": str(_get(draft, "config_id", "configId", default="") or ""),
            "projectId": str(_get(draft, "project_id", "projectId", default="") or ""),
            "summary": str(_get(draft, "summary", default="") or ""),
            "status": str(_get(draft, "status", default="") or ""),
        }
    summary = str(_get(draft, "summary", default="") or "")
    view["operations"] = summary.split("\n")
    config_id = str(_get(draft, "config_id", "configId", default="") or "")
    if config_id == "":
        config_id = str(view.get("configId", "") or "")
    project_id = str(_get(draft, "project_id", "projectId", default="") or "")
    if project_id == "":
        project_id = str(view.get("projectId", "") or "")
    bot = await _notification_bot(handler, config_id)
    if bot is not None:
        bot_name = str(getattr(bot, "name", "") or "")
        if bot_name != "":
            view["botName"] = bot_name
    project = await _project(handler, project_id)
    if project is not None:
        project_name = str(getattr(project, "name", "") or "")
        if project_name != "":
            view["projectName"] = project_name
    result = str(_get(draft, "result", default="") or "")
    if result == "":
        result = str(view.get("result", "") or "")
    if result != "":
        view["results"] = result.split("\n")
    status = str(_get(draft, "status", default="") or "")
    if status == "":
        status = str(view.get("status", "") or "")
    if status == BOT_DRAFT_PENDING:
        raw_drafts = _get(draft, "drafts", default="")
        if raw_drafts == "" and isinstance(draft, dict):
            raw_drafts = draft.get("drafts", "")
        try:
            parsed = _parse_drafts(raw_drafts)
        except Exception:
            parsed = None
        if parsed is not None:
            new_issues = await bot_draft_new_issues(handler, project_id, parsed)
            for choice in bot_draft_card_choices(draft, False) or []:
                for issue in new_issues:
                    if issue["index"] != choice["index"]:
                        continue
                    issue["workflowId"] = choice["workflowId"]
                    if "repositoryId" in choice:
                        issue["repositoryId"] = choice["repositoryId"]
            if new_issues:
                view["newIssues"] = new_issues
                repositories = await bot_draft_repositories(handler, project_id)
                if repositories:
                    view["repositories"] = repositories
                ids = [str(issue["workflowId"]) for issue in new_issues]
                workflows = await bot_draft_workflows(handler, project_id, *ids)
                if workflows:
                    view["workflows"] = workflows
    return view


async def bot_draft_origin(handler: Any, draft: Any) -> tuple[Any, bool]:
    try:
        from hhcortex.domain.models import BotChatOrigin
    except Exception:
        return {}, False
    interaction_id = str(_get(draft, "interaction_id", "interactionId", default="") or "")
    item = await _lookup(
        handler, "bot_interactions", ("bot_interaction", "BotInteraction"), interaction_id
    )
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bool):
        item = item[0] if item[1] else None
    if item is None:
        return BotChatOrigin(), False
    conversation_id = str(_get(item, "conversation_id", "conversationId", default="") or "")
    conv = await _lookup(
        handler, "bot_interactions", ("bot_conversation", "BotConversation"), conversation_id
    )
    if isinstance(conv, tuple) and len(conv) == 2 and isinstance(conv[1], bool):
        conv = conv[0] if conv[1] else None
    config_id = str(_get(draft, "config_id", "configId", default="") or "")
    if conv is None or str(_get(conv, "bot_id", "botId", default="") or "") != config_id:
        return BotChatOrigin(), False
    origin = BotChatOrigin(
        config_id=config_id,
        project_id=str(_get(draft, "project_id", "projectId", default="") or ""),
        conversation_id=str(_get(conv, "id", default="") or ""),
        chat_type=str(_get(conv, "chat_type", "chatType", default="") or ""),
        chat_id=str(_get(conv, "chat_id", "chatId", default="") or ""),
        sender_id=str(_get(draft, "sender_id", "senderId", default="") or ""),
        user_id=int(_get(draft, "user_id", "userId", default=0) or 0),
    )
    return origin, True


async def record_bot_origin(handler: Any, origin: Any, ok: bool, issue_id: str) -> None:
    if not ok or issue_id == "":
        return
    if isinstance(origin, dict):
        origin["issue_id"] = issue_id
        origin["run_id"] = ""
    else:
        origin.issue_id = issue_id
        origin.run_id = ""
    try:
        await _assistant_call(handler, ("record_bot_chat_origin", "RecordBotChatOrigin"), origin)
    except Exception as exc:
        logger.warning("bot chat origin of issue not recorded: %s", exc)


async def resolve_assistant_drafts(
    handler: Any,
    ctx: Any,
    user: Any,
    project_id: str,
    drafts: list[Any],
    mode: str,
) -> list[Any]:
    from . import assistant_approval

    result = await gh.await_maybe(
        assistant_approval.resolve_assistant_drafts(handler, ctx, user, project_id, drafts, mode)
    )
    return list(result or [])


async def _bot_execution_user(handler: Any, bot: Any, sender_id: str) -> Any:
    method = getattr(handler, "bot_execution_user", None)
    if callable(method):
        return await gh.await_maybe(method(bot, sender_id))
    method = getattr(handler, "botExecutionUser", None)
    if callable(method):
        return await gh.await_maybe(method(bot, sender_id))
    from .bot_interactions import bot_execution_user

    return await gh.await_maybe(bot_execution_user(handler, bot, sender_id))


async def _bot_sender_name(handler: Any, bot: Any, sender_id: str, reported: str) -> str:
    method = getattr(handler, "bot_sender_name", None)
    if callable(method):
        return str(await gh.await_maybe(method(bot, sender_id, reported)) or "")
    try:
        from .bot_chat_actor import bot_sender_name

        name = str(await gh.await_maybe(bot_sender_name(handler, bot, sender_id, reported)) or "")
        if name != "":
            return name
    except Exception:
        pass
    if _trim(reported) != "":
        return _trim(reported)
    if _trim(sender_id) == "":
        return ""
    binding = await _bot_user_binding(handler, _identity_scope(bot), sender_id)
    if binding is None:
        return ""
    return _trim(getattr(binding, "sender_name", "") or "")


def _not_pending_error() -> type[Exception]:
    try:
        from hhcortex.repo.bot_pending_drafts import BotDraftNotPendingError

        return BotDraftNotPendingError
    except Exception:
        return LookupError


def _is_not_pending(exc: BaseException) -> bool:
    cls = _not_pending_error()
    if cls is LookupError:
        return False
    return isinstance(exc, cls)


async def _dispatch_assistant_mcp_call(
    handler: Any, ctx: Any, user: Any, project_id: str, call: Any
) -> Any:
    method = getattr(handler, "dispatch_assistant_mcp_call", None)
    if not callable(method):
        method = getattr(handler, "dispatchAssistantMCPCall", None)
    if callable(method):
        try:
            return await gh.await_maybe(method(ctx, user, project_id, call))
        except TypeError:
            wire = call.to_wire() if callable(getattr(call, "to_wire", None)) else call
            return await gh.await_maybe(method(ctx, user, project_id, wire))
    from .assistant_mcp import AssistantMCPMixin

    return await gh.await_maybe(
        AssistantMCPMixin.dispatch_assistant_mcp_call(handler, ctx, user, project_id, call)
    )


async def dispatch_bot_issue(
    handler: Any, ctx: Any, user: Any, project_id: str, issue_id: str
) -> str:
    from .assistant_write import AssistantExecMode, AssistantMCPCall, with_assistant_exec_mode

    base_ctx = ctx if ctx is not None else {}
    ctx2 = with_assistant_exec_mode(base_ctx, AssistantExecMode(auto_write=True))
    call = AssistantMCPCall(
        server="agentflow",
        tool="issues_dispatch",
        arguments={"path": {"id": issue_id}, "body": {}},
    )
    result = await _dispatch_assistant_mcp_call(handler, ctx2, user, project_id, call)
    text = "" if result is None else str(result)
    return bot_result_run_id(text)


async def start_bot_draft_issue(
    handler: Any, ctx: Any, user: Any, project_id: str, d: Any
) -> str:
    ident = bot_draft_created_issue(d)
    if ident == "":
        raise RuntimeError("没有拿到新需求的编号，请在平台手动启动")
    return await dispatch_bot_issue(handler, ctx, user, project_id, ident)


def bot_draft_state_reply(d: Any) -> str:
    status = str(_get(d, "status", default="") or "")
    result = str(_get(d, "result", default="") or "")
    reason = str(_get(d, "reason", default="") or "")
    heads = {
        BOT_DRAFT_EXECUTED: "操作已执行：",
        BOT_DRAFT_FAILED: "操作部分或全部未完成：",
        BOT_DRAFT_EXECUTING: "这份操作正在执行，请稍后在平台查看结果。",
        BOT_DRAFT_NEEDS_REVIEW: "这份操作执行中断，结果待核对，平台不会自动重新执行。",
        BOT_DRAFT_EXPIRED: "这份操作已过期，没有执行。请重新发起。",
        BOT_DRAFT_CANCELLED: "这份操作已取消，没有执行。",
    }
    head = heads.get(status, "")
    if head == "":
        head = "这份操作的状态：" + status
    if result != "" and status in (BOT_DRAFT_EXECUTED, BOT_DRAFT_FAILED):
        return head + "\n" + result
    if reason != "" and status == BOT_DRAFT_CANCELLED:
        return head + "（" + reason + "）"
    return head


async def confirm_bot_drafts(
    handler: Any, ctx: Any, bot: Any, user: Any, item: Any, drafts: list[Any]
) -> str:
    base = _public_base(handler)
    if not _usable_public_url(base):
        return (
            "\n\n这次需要修改平台数据，但平台还没有配置对外访问地址，生成不了确认链接，操作没有执行。"
            "请平台管理员在「平台管理 → 外部访问地址」里填写，或到平台页面完成这次操作。"
        )
    normalized = [_normalize_draft(draft) for draft in (drafts or [])]
    resolved = await resolve_assistant_drafts(
        handler, ctx, user, bot.project_id, normalized, "confirm"
    )
    drafts = resolved
    try:
        raw = _serialize_drafts(drafts)
    except Exception:
        return "\n\n操作草稿无法保存，没有执行。请到平台页面完成。"
    lines: list[str] = []
    new_issues = 0
    for index, draft in enumerate(drafts):
        sop = ""
        repository = ""
        explicit, default, ok = await bot_draft_issue_sop(handler, bot.project_id, draft)
        if ok:
            sop = await bot_workflow_name(handler, explicit)
            if explicit == "":
                sop = "项目默认 · " + await bot_workflow_name(handler, default)
            repository = await bot_draft_repository_label(
                handler, bot.project_id, bot_draft_issue_repository(draft)
            )
            new_issues += 1
        elif await bot_draft_new_issue(handler, draft) and bot_draft_without_sop(draft):
            sop = "不使用 LOOP"
            repository = await bot_draft_repository_label(
                handler, bot.project_id, bot_draft_issue_repository(draft)
            )
        line = f"{index + 1}. {bot_draft_summary_line_for(draft, repository, sop)}"
        warnings = _draft_get(draft, "warnings", []) or []
        if warnings:
            line += "（注意：" + _truncate_runes("；".join(str(w) for w in warnings), 120) + "）"
        lines.append(line)
    summary = "\n".join(lines)
    try:
        from hhcortex.domain.models import (
            BotDraftSOP,
            BotDraftSOPOption,
            BotPendingDraft,
        )
    except Exception:
        return "\n\n操作草稿无法保存，没有执行。请到平台页面完成。"
    pending = BotPendingDraft(
        config_id=str(getattr(bot, "id", "") or ""),
        identity_scope=_identity_scope(bot),
        sender_id=str(_get(item, "sender_id", "senderId", default="") or ""),
        project_id=str(getattr(bot, "project_id", "") or ""),
        user_id=int(getattr(user, "id", 0) or 0),
        interaction_id=str(_get(item, "id", default="") or ""),
        summary=summary,
        drafts=raw,
    )
    issues = await bot_draft_new_issues(handler, bot.project_id, drafts)
    if len(issues) == 1:
        issue = issues[0]
        sop_obj = BotDraftSOP(
            index=int(issue["index"]),
            workflow_id=str(issue["workflowId"]),
            default_name=str(issue["defaultWorkflowName"]),
            repository_id=str(issue["repositoryId"]),
            default_repository_name=str(issue.get("defaultRepositoryName", "")),
        )
        for repository in await bot_draft_repositories(handler, bot.project_id):
            if len(sop_obj.repositories) == BOT_DRAFT_CARD_SOP_LIMIT:
                break
            sop_obj.repositories.append(
                BotDraftSOPOption(id=str(repository["id"]), name=str(repository["name"]))
            )
        for workflow in await bot_draft_workflows(
            handler, bot.project_id, str(issue["workflowId"])
        ):
            if len(sop_obj.workflows) == BOT_DRAFT_CARD_SOP_LIMIT:
                break
            sop_obj.workflows.append(
                BotDraftSOPOption(id=str(workflow["id"]), name=str(workflow["name"]))
            )
        pending.sop = sop_obj
    try:
        saved = await _create_bot_pending_draft(handler, pending, datetime.now(UTC))
    except Exception:
        return "\n\n操作草稿无法保存，没有执行。请稍后重试或到平台页面完成。"
    link = base + "/bot-approve.html#draft=" + str(getattr(saved, "id", "") or "")
    try:
        from hhcortex.repo.bot_pending_drafts import BOT_DRAFT_TTL

        ttl_minutes = int(BOT_DRAFT_TTL.total_seconds() // 60)
    except Exception:
        ttl_minutes = 30
    head = (
        "\n\n以下操作需要你在平台确认后才会执行（"
        + str(ttl_minutes)
        + " 分钟内有效）：\n"
        + summary
    )
    if new_issues > 0:
        head += "\n确认页可以更换仓库和 LOOP，并选择创建后立即启动。"
    if _channel_kind(bot) != "wecom":
        return head + "\n在平台确认这些操作：\n" + link
    return head + "\n[在平台确认这些操作](" + link + ")"


async def execute_bot_draft(
    handler: Any,
    ctx: Any,
    user: Any,
    draft: Any,
    choices: list[Any] | None,
    start_all: bool | None = None,
) -> tuple[Any, str, BaseException | None]:
    draft_id = str(_get(draft, "id", default="") or "")
    user_id = int(getattr(user, "id", 0) or 0)
    now = datetime.now(UTC)

    async def invalidate(reason: str) -> tuple[Any, str, BaseException | None]:
        try:
            await _cancel_bot_pending_draft(handler, draft_id, user_id, reason, now)
        except Exception as exc:
            if not _is_not_pending(exc) and not isinstance(exc, LookupError):
                return draft, "", exc
        try:
            current = await _bot_pending_draft(handler, draft_id, now)
        except Exception:
            current = _empty_pending_draft()
        return current, reason, None

    bot = await _notification_bot(handler, str(_get(draft, "config_id", "configId", default="") or ""))
    if (
        bot is None
        or not bool(getattr(bot, "enabled", False))
        or not bool(getattr(bot, "interaction_enabled", False))
        or _effective_write_approval(bot) != "confirm"
    ):
        return await invalidate("机器人已停用、删除或不再使用网页确认")
    sender_id = str(_get(draft, "sender_id", "senderId", default="") or "")
    binding = await _bot_user_binding(handler, _identity_scope(bot), sender_id)
    if binding is None or int(getattr(binding, "user_id", 0) or 0) != user_id:
        return await invalidate("聊天账号的绑定已解除或已变化")
    try:
        await _bot_execution_user(handler, bot, sender_id)
    except Exception as exc:
        return await invalidate(str(exc))
    begin_not_pending = _not_pending_error()
    try:
        begun = await _begin_bot_pending_draft(handler, draft_id, user_id, now)
    except Exception as exc:
        if begin_not_pending is not LookupError and isinstance(exc, begin_not_pending):
            current = getattr(exc, "draft", None)
            return (current if current is not None else draft), "", None
        return draft, "", exc
    project_id = str(_get(draft, "project_id", "projectId", default="") or "")

    async def finish(status: str, result: str) -> tuple[Any, str, BaseException | None]:
        try:
            await _finish_bot_pending_draft(handler, draft_id, status, result, datetime.now(UTC))
        except Exception as exc:
            return begun, "", exc
        try:
            current = await _bot_pending_draft(handler, draft_id, datetime.now(UTC))
        except Exception:
            current = _empty_pending_draft()
        return current, "", None

    try:
        drafts = _parse_drafts(getattr(begun, "drafts", "") or "")
    except Exception:
        return await finish(BOT_DRAFT_FAILED, "草稿内容无法读取，没有执行")
    for item in drafts:
        _draft_set(item, "saved", False)
        _draft_set(item, "auto", False)
        _draft_set(item, "save_error", "")
    start: dict[int, bool] = {}
    sops: dict[int, str] = {}
    repos: dict[int, str] = {}
    new_issues = await bot_draft_new_issues(handler, project_id, drafts)
    defaults: dict[int, str] = {}
    for issue in new_issues:
        idx = int(issue["index"])
        sops[idx] = str(issue["workflowId"] or issue["defaultWorkflowId"])
        repos[idx] = str(issue["repositoryId"])
        defaults[idx] = str(issue["defaultWorkflowId"])
        if start_all is not None:
            start[idx] = bool(start_all)
    if choices:
        ids = [str(issue["workflowId"]) for issue in new_issues]
        allowed = {
            str(item["id"])
            for item in await bot_draft_workflows(handler, project_id, *ids)
        }
        for choice in choices:
            idx = int(_get(choice, "index", default=0) or 0)
            if idx not in sops:
                continue
            wf = _trim(_get(choice, "workflow_id", "workflowId", default=""))
            if wf == "":
                wf = defaults[idx]
                if wf != sops[idx]:
                    body = set_draft_body_field(_draft_get(drafts[idx], "body", ""), "workflowId", None)
                    _draft_set(drafts[idx], "body", body)
            elif wf not in allowed:
                return await finish(BOT_DRAFT_FAILED, "所选 LOOP 不可用于当前项目，没有执行")
            elif wf != sops[idx]:
                body = set_draft_body_field(_draft_get(drafts[idx], "body", ""), "workflowId", wf)
                _draft_set(drafts[idx], "body", body)
            sops[idx] = wf
            start[idx] = bool(_get(choice, "start", default=False))
            has_repo = False
            repo_value: Any = None
            if isinstance(choice, dict):
                if "repositoryId" in choice:
                    has_repo = choice.get("repositoryId") is not None
                    repo_value = choice.get("repositoryId")
                elif "repository_id" in choice:
                    has_repo = choice.get("repository_id") is not None
                    repo_value = choice.get("repository_id")
            else:
                if hasattr(choice, "repository_id"):
                    repo_value = choice.repository_id
                    has_repo = repo_value is not None
                elif hasattr(choice, "repositoryId"):
                    repo_value = choice.repositoryId
                    has_repo = repo_value is not None
            if not has_repo:
                continue
            repository = _trim(repo_value)
            if repository != "":
                repo = await _repository(handler, repository)
                if repo is None or str(getattr(repo, "project_id", "") or "") != project_id:
                    return await finish(
                        BOT_DRAFT_FAILED, "所选仓库不属于当前项目，没有执行"
                    )
            if repository != repos[idx]:
                body = set_draft_body_field(_draft_get(drafts[idx], "body", ""), "repositoryIds", None)
                body = set_draft_body_field(body, "repositoryId", None)
                body = set_draft_body_field(body, "repositoryBranches", None)
                if repository != "":
                    body = set_draft_body_field(body, "repositoryIds", [repository])
                    body = set_draft_body_field(body, "repositoryId", repository)
                _draft_set(drafts[idx], "body", body)
            repos[idx] = repository
    from .assistant_write import AssistantExecMode, with_assistant_exec_mode
    from .bot_chat_actor import with_bot_chat_actor
    from .dispatch import with_bot_start_origin

    exec_ctx: Any = dict(ctx) if isinstance(ctx, dict) else {}
    exec_ctx = with_assistant_exec_mode(exec_ctx, AssistantExecMode(auto_write=True))
    sender_name = await _bot_sender_name(handler, bot, sender_id, "")
    exec_ctx = with_bot_chat_actor(exec_ctx, _channel_kind(bot), sender_id, sender_name)
    origin, has_origin = await bot_draft_origin(handler, draft)
    if has_origin:
        exec_ctx = with_bot_start_origin(exec_ctx, origin)
    applied = await resolve_assistant_drafts(
        handler, exec_ctx, user, project_id, drafts, "auto"
    )
    results: list[str] = []
    status = BOT_DRAFT_EXECUTED
    for idx, item in enumerate(applied):
        sop = ""
        repository = ""
        if idx in sops:
            sop = await bot_workflow_name(handler, sops[idx])
            repository = await bot_draft_repository_label(handler, project_id, repos.get(idx, ""))
        line = bot_draft_summary_line_for(item, repository, sop)
        saved = bool(_draft_get(item, "saved", False))
        save_error = str(_draft_get(item, "save_error", "") or "")
        warnings = _draft_get(item, "warnings", []) or []
        if saved:
            results.append("已完成：" + line)
            created = bot_draft_created_issue(item)
            if created != "" and _trim(_draft_get(item, "tool", "")) != "issues_dispatch":
                await record_bot_origin(handler, origin, has_origin, created)
            if start.get(idx, False):
                try:
                    run_id = await start_bot_draft_issue(handler, exec_ctx, user, project_id, item)
                except Exception as exc:
                    status = BOT_DRAFT_FAILED
                    results.append("未启动：" + sop + "（" + _truncate_runes(str(exc), 200) + "）")
                else:
                    results.append("已启动：" + sop + bot_run_label(run_id))
        elif save_error != "":
            status = BOT_DRAFT_FAILED
            results.append("未完成：" + line + "（" + save_error + "）")
        else:
            status = BOT_DRAFT_FAILED
            results.append(
                "未执行：" + line + "（" + "；".join(str(w) for w in warnings) + "）"
            )
    return await finish(status, "\n".join(results))


async def bot_draft_card_action(handler: Any, ctx: Any, bot: Any, item: Any) -> str:
    sender_id = str(_get(item, "sender_id", "senderId", default="") or "")
    try:
        user = await _bot_execution_user(handler, bot, sender_id)
    except Exception as exc:
        try:
            from .bot_interactions import _card_action_deferred

            deferred = _card_action_deferred(str(exc))
        except Exception:
            deferred = RuntimeError(str(exc))
        raise deferred from exc
    now = datetime.now(UTC)
    delivery_id = _trim(_get(item, "delivery_id", "deliveryId", default=""))
    try:
        draft = await _bot_pending_draft(handler, delivery_id, now)
    except Exception:
        draft = None
    user_id = int(getattr(user, "id", 0) or 0)
    if (
        draft is None
        or int(_get(draft, "user_id", "userId", default=0) or 0) != user_id
        or str(_get(draft, "config_id", "configId", default="") or "")
        != str(getattr(bot, "id", "") or "")
        or str(_get(draft, "sender_id", "senderId", default="") or "") != sender_id
    ):
        return "这份操作不存在、已过期，或不是你发起的，没有执行。"
    if str(_get(draft, "status", default="") or "") != BOT_DRAFT_PENDING:
        return bot_draft_state_reply(draft)
    try:
        from hhcortex.botinteraction.push_card import (
            DraftActionCancel,
            DraftActionConfirmStart,
        )

        cancel_action = DraftActionCancel
        confirm_start_action = DraftActionConfirmStart
    except Exception:
        cancel_action = "draft_cancel"
        confirm_start_action = "draft_confirm_start"
    action = str(_get(item, "action", default="") or "")
    if action == cancel_action:
        try:
            await _cancel_bot_pending_draft(
                handler,
                str(_get(draft, "id", default="") or ""),
                user_id,
                "用户在聊天卡片中取消",
                now,
            )
        except Exception as exc:
            if not _is_not_pending(exc):
                raise
        return "已取消，这些操作不会执行。"
    start_all = action == confirm_start_action
    current, invalid, err = await execute_bot_draft(
        handler, ctx, user, draft, bot_draft_card_choices(draft, start_all), start_all
    )
    if err is not None:
        raise err
    if invalid != "":
        return "操作已失效：" + invalid + "。没有执行。"
    return bot_draft_state_reply(current)


async def bot_draft_user(handler: Any, request: Request) -> tuple[Any, Response | None]:
    _raw, is_bearer = ac.bearer_token(request)
    if is_bearer:
        return None, gh.json_response({"error": "请使用平台网页登录确认"}, 401)
    server = getattr(handler, "server", None)
    current = await ac.request_user(request, False, server)
    if (
        current is None
        or bool(getattr(current, "is_guest", False))
        or int(getattr(current, "id", 0) or 0) <= 0
    ):
        return None, gh.json_response({"error": "请先登录平台"}, 401)
    user = await _user(handler, int(getattr(current, "id", 0) or 0))
    if user is None:
        return None, gh.json_response({"error": "请先登录平台"}, 401)
    return user, None


def _path_param(request: Any, name: str) -> str:
    value: Any = None
    path_params = getattr(request, "path_params", None)
    if isinstance(path_params, dict) and name in path_params:
        value = path_params[name]
    if value is None:
        scope = getattr(request, "scope", None)
        if isinstance(scope, dict):
            params = scope.get("path_params")
            if isinstance(params, dict) and name in params:
                value = params[name]
    if value is None:
        state = getattr(request, "state", None)
        params = getattr(state, "path_params", None) if state is not None else None
        if isinstance(params, dict) and name in params:
            value = params[name]
    return _trim(value)


async def bot_draft(handler: Any, request: Request) -> Response:
    user, failed = await bot_draft_user(handler, request)
    if failed is not None:
        return failed
    draft_id = _path_param(request, "id")
    now = datetime.now(UTC)
    try:
        draft = await _bot_pending_draft(handler, draft_id, now)
    except Exception:
        draft = None
    if draft is None or int(_get(draft, "user_id", "userId", default=0) or 0) != int(
        getattr(user, "id", 0) or 0
    ):
        return gh.json_response({"error": "确认链接无效或不属于当前账号"}, 404)
    if str(getattr(request, "method", "") or "").upper() == "GET":
        return gh.json_response(await bot_draft_view(handler, draft), 200)
    from .bot_identities import bot_binding_same_origin

    if not bot_binding_same_origin(request):
        return gh.json_response({"error": "请从平台页面操作"}, 403)
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    if path.endswith("/cancel"):
        try:
            await _cancel_bot_pending_draft(
                handler,
                draft_id,
                int(getattr(user, "id", 0) or 0),
                "用户在平台页面取消",
                now,
            )
        except Exception as exc:
            if not _is_not_pending(exc) and not isinstance(exc, LookupError):
                return gh.respond(exc)
        try:
            draft = await _bot_pending_draft(handler, draft_id, now)
        except Exception:
            draft = _empty_pending_draft()
        return gh.json_response(await bot_draft_view(handler, draft), 200)
    if str(_get(draft, "status", default="") or "") != BOT_DRAFT_PENDING:
        return gh.json_response(await bot_draft_view(handler, draft), 200)
    choices: list[Any] = []
    content_length = -1
    raw_length = request.headers.get("content-length") if hasattr(request, "headers") else None
    if raw_length is not None:
        try:
            content_length = int(str(raw_length).strip())
        except ValueError:
            content_length = -1
    if content_length != 0:
        try:
            data = await gh.decode_limit(request, None, 64 << 10)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if data is not None and not isinstance(data, dict):
            return gh.json_response({"error": "json: cannot unmarshal into request"}, 400)
        if isinstance(data, dict):
            raw_choices = data.get("choices")
            if raw_choices is None:
                raw_choices = []
            if not isinstance(raw_choices, list):
                return gh.json_response({"error": "json: cannot unmarshal choices"}, 400)
            choices = raw_choices
    current, invalid, err = await execute_bot_draft(handler, {}, user, draft, choices, None)
    if err is not None:
        return gh.respond(err)
    if invalid != "":
        view = await bot_draft_view(handler, current)
        return gh.json_response(
            {"error": "操作已失效：" + invalid, "code": "draft_invalidated", "draft": view},
            409,
        )
    return gh.json_response(await bot_draft_view(handler, current), 200)


class BotDraftsMixin:
    """Assistant handler methods for pending platform drafts."""

    def bot_draft_label(self, tool: Any) -> str:
        return bot_draft_label(tool)

    def set_draft_body_field(self, body: Any, key: str, value: Any) -> Any:
        return set_draft_body_field(body, key, value)

    def bot_draft_created_issue(self, d: Any) -> str:
        return bot_draft_created_issue(d)

    async def start_bot_draft_issue(
        self, ctx: Any, user: Any, project_id: str, d: Any
    ) -> str:
        return await start_bot_draft_issue(self, ctx, user, project_id, d)

    async def dispatch_bot_issue(
        self, ctx: Any, user: Any, project_id: str, issue_id: str
    ) -> str:
        return await dispatch_bot_issue(self, ctx, user, project_id, issue_id)

    def bot_result_run_id(self, result: Any) -> str:
        return bot_result_run_id(result)

    def bot_run_label(self, run_id: Any) -> str:
        return bot_run_label(run_id)

    async def bot_draft_origin(self, draft: Any) -> tuple[Any, bool]:
        return await bot_draft_origin(self, draft)

    async def record_bot_origin(self, origin: Any, ok: bool, issue_id: str) -> None:
        await record_bot_origin(self, origin, ok, issue_id)

    def bot_draft_summary_line(self, d: Any) -> str:
        return bot_draft_summary_line(d)

    def bot_draft_summary_line_sop(self, d: Any, sop: str) -> str:
        return bot_draft_summary_line_sop(d, sop)

    def bot_draft_summary_line_for(self, d: Any, repository: str, sop: str) -> str:
        return bot_draft_summary_line_for(d, repository, sop)

    def bot_draft_summary_text(self, d: Any) -> str:
        return bot_draft_summary_text(d)

    async def resolve_assistant_drafts(
        self, ctx: Any, user: Any, project_id: str, drafts: list[Any], mode: str
    ) -> list[Any]:
        return await resolve_assistant_drafts(self, ctx, user, project_id, drafts, mode)

    def bot_draft_card_choices(self, d: Any, start: bool = False) -> list[dict[str, Any]] | None:
        return bot_draft_card_choices(d, start)

    async def bot_draft_view(self, draft: Any) -> dict[str, Any]:
        return await bot_draft_view(self, draft)

    async def execute_bot_draft(
        self,
        ctx: Any,
        user: Any,
        draft: Any,
        choices: list[Any] | None,
        start_all: bool | None = None,
    ) -> tuple[Any, str, BaseException | None]:
        return await execute_bot_draft(self, ctx, user, draft, choices, start_all)

    async def bot_draft_card_action(self, ctx: Any, bot: Any, item: Any) -> str:
        return await bot_draft_card_action(self, ctx, bot, item)

    def bot_draft_state_reply(self, d: Any) -> str:
        return bot_draft_state_reply(d)

    async def bot_draft_user(self, request: Request) -> tuple[Any, Response | None]:
        return await bot_draft_user(self, request)

    async def bot_draft(self, request: Request) -> Response:
        return await _bot_draft_route(self, request)

    async def bot_draft_workflows(self, project_id: str, *include: str) -> list[dict[str, str]]:
        return await bot_draft_workflows(self, project_id, *include)

    async def bot_draft_issue_sop(self, project_id: str, d: Any) -> tuple[str, str, bool]:
        return await bot_draft_issue_sop(self, project_id, d)

    async def bot_draft_new_issue(self, d: Any) -> bool:
        return await bot_draft_new_issue(self, d)

    async def bot_draft_new_issues(
        self, project_id: str, drafts: list[Any]
    ) -> list[dict[str, Any]]:
        return await bot_draft_new_issues(self, project_id, drafts)

    async def bot_draft_issue_workflow(self, project_id: str, d: Any) -> tuple[str, bool]:
        return await bot_draft_issue_workflow(self, project_id, d)

    async def bot_draft_repository_label(self, project_id: str, explicit: str) -> str:
        return await bot_draft_repository_label(self, project_id, explicit)

    async def bot_default_repository(self, project_id: str) -> tuple[str, str]:
        return await bot_default_repository(self, project_id)

    async def bot_repository_name(self, repository_id: str) -> str:
        return await bot_repository_name(self, repository_id)

    async def bot_draft_repositories(self, project_id: str) -> list[dict[str, str]]:
        return await bot_draft_repositories(self, project_id)

    async def bot_workflow_name(self, workflow_id: str) -> str:
        return await bot_workflow_name(self, workflow_id)

    def bot_draft_without_sop(self, d: Any) -> bool:
        return bot_draft_without_sop(d)

    def bot_draft_issue_repository(self, d: Any) -> str:
        return bot_draft_issue_repository(d)

    botDraftLabel = bot_draft_label
    setDraftBodyField = set_draft_body_field
    botDraftCreatedIssue = bot_draft_created_issue
    startBotDraftIssue = start_bot_draft_issue
    dispatchBotIssue = dispatch_bot_issue
    botResultRunID = bot_result_run_id
    botRunLabel = bot_run_label
    botDraftOrigin = bot_draft_origin
    recordBotOrigin = record_bot_origin
    botDraftSummaryLine = bot_draft_summary_line
    botDraftSummaryLineSOP = bot_draft_summary_line_sop
    botDraftSummaryLineFor = bot_draft_summary_line_for
    botDraftSummaryText = bot_draft_summary_text
    confirmBotDrafts = confirm_bot_drafts
    resolveAssistantDrafts = resolve_assistant_drafts
    botDraftCardChoices = bot_draft_card_choices
    botDraftView = bot_draft_view
    executeBotDraft = execute_bot_draft
    botDraftCardAction = bot_draft_card_action
    botDraftStateReply = bot_draft_state_reply
    botDraftUser = bot_draft_user
    botDraft = bot_draft
    botDraftWorkflows = bot_draft_workflows
    botDraftIssueSOP = bot_draft_issue_sop
    botDraftNewIssue = bot_draft_new_issue
    botDraftNewIssues = bot_draft_new_issues
    botDraftIssueWorkflow = bot_draft_issue_workflow
    botDraftRepositoryLabel = bot_draft_repository_label
    botDefaultRepository = bot_default_repository
    botRepositoryName = bot_repository_name
    botDraftRepositories = bot_draft_repositories
    botWorkflowName = bot_workflow_name
    botDraftWithoutSOP = bot_draft_without_sop
    botDraftIssueRepository = bot_draft_issue_repository


class _StandaloneAssistantHandlers(BotDraftsMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)

    async def dispatch_assistant_mcp_call(
        self, ctx: Any, user: Any, project_id: str, call: Any
    ) -> Any:
        from .assistant_mcp import AssistantMCPMixin

        return await gh.await_maybe(
            AssistantMCPMixin.dispatch_assistant_mcp_call(self, ctx, user, project_id, call)
        )


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method
        self._fallback: Any = None

    def _handler(self) -> Any:
        handler = get_assistant_handlers(self.server)
        if callable(getattr(handler, self.method, None)):
            return handler
        if self._fallback is None:
            self._fallback = _StandaloneAssistantHandlers(self.server)
        return self._fallback

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


def get_assistant_handlers(server: Any) -> Any:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = getattr(server, "assistant", None)
    if existing is None:
        existing = handlers.get("assistant")
    if existing is not None:
        handlers["assistant"] = existing
        server.assistant = existing
        return existing
    handler: Any = None
    try:
        from .assistant import AssistantHandlers

        handler = AssistantHandlers(server)
    except Exception:
        handler = _StandaloneAssistantHandlers(server)
    handlers["assistant"] = handler
    server.assistant = handler
    return handler


def register_routes(server: Any) -> None:
    get_assistant_handlers(server)
    server.add_route("GET", "/api/bot-drafts/:id", _RouteProxy(server, "bot_draft"))
    server.add_route("POST", "/api/bot-drafts/:id/confirm", _RouteProxy(server, "bot_draft"))
    server.add_route("POST", "/api/bot-drafts/:id/cancel", _RouteProxy(server, "bot_draft"))


async def _bot_draft_route(handler: Any, request: Request) -> Response:
    return await bot_draft(handler, request)


confirmBotDrafts = confirm_bot_drafts
resolveAssistantDrafts = resolve_assistant_drafts
botDraftLabel = bot_draft_label
setDraftBodyField = set_draft_body_field
botDraftCreatedIssue = bot_draft_created_issue
startBotDraftIssue = start_bot_draft_issue
dispatchBotIssue = dispatch_bot_issue
botResultRunID = bot_result_run_id
botResultRunId = bot_result_run_id
botRunLabel = bot_run_label
botDraftOrigin = bot_draft_origin
recordBotOrigin = record_bot_origin
botDraftSummaryLine = bot_draft_summary_line
botDraftSummaryLineSOP = bot_draft_summary_line_sop
botDraftSummaryLineFor = bot_draft_summary_line_for
botDraftSummaryText = bot_draft_summary_text
botDraftCardChoices = bot_draft_card_choices
botDraftView = bot_draft_view
executeBotDraft = execute_bot_draft
botDraftCardAction = bot_draft_card_action
botDraftStateReply = bot_draft_state_reply
botDraftUser = bot_draft_user
botDraft = bot_draft
botDraftWorkflows = bot_draft_workflows
botDraftIssueSOP = bot_draft_issue_sop
botDraftIssueSop = bot_draft_issue_sop
botDraftNewIssue = bot_draft_new_issue
botDraftNewIssues = bot_draft_new_issues
botDraftIssueWorkflow = bot_draft_issue_workflow
botDraftRepositoryLabel = bot_draft_repository_label
botDefaultRepository = bot_default_repository
botRepositoryName = bot_repository_name
botDraftRepositories = bot_draft_repositories
botWorkflowName = bot_workflow_name
botDraftWithoutSOP = bot_draft_without_sop
botDraftIssueRepository = bot_draft_issue_repository

__all__ = [
    "BOT_DRAFT_CANCELLED",
    "BOT_DRAFT_CARD_SOP_LIMIT",
    "BOT_DRAFT_DEFAULT_SOP",
    "BOT_DRAFT_EXECUTED",
    "BOT_DRAFT_EXECUTING",
    "BOT_DRAFT_EXPIRED",
    "BOT_DRAFT_FAILED",
    "BOT_DRAFT_NEEDS_REVIEW",
    "BOT_DRAFT_PENDING",
    "BOT_DRAFT_RESOURCES",
    "BOT_DRAFT_VERBS",
    "BotDraftsMixin",
    "_StandaloneAssistantHandlers",
    "botDefaultRepository",
    "botDraft",
    "botDraftCardAction",
    "botDraftCardChoices",
    "botDraftCreatedIssue",
    "botDraftIssueRepository",
    "botDraftIssueSOP",
    "botDraftIssueSop",
    "botDraftIssueWorkflow",
    "botDraftLabel",
    "botDraftNewIssue",
    "botDraftNewIssues",
    "botDraftOrigin",
    "botDraftRepositories",
    "botDraftRepositoryLabel",
    "botDraftStateReply",
    "botDraftSummaryLine",
    "botDraftSummaryLineFor",
    "botDraftSummaryLineSOP",
    "botDraftSummaryText",
    "botDraftUser",
    "botDraftView",
    "botDraftWithoutSOP",
    "botDraftWorkflows",
    "botRepositoryName",
    "botResultRunID",
    "botResultRunId",
    "botRunLabel",
    "botWorkflowName",
    "bot_default_repository",
    "bot_draft",
    "bot_draft_card_action",
    "bot_draft_card_choices",
    "bot_draft_created_issue",
    "bot_draft_issue_repository",
    "bot_draft_issue_sop",
    "bot_draft_issue_workflow",
    "bot_draft_label",
    "bot_draft_new_issue",
    "bot_draft_new_issues",
    "bot_draft_origin",
    "bot_draft_repositories",
    "bot_draft_repository_label",
    "bot_draft_state_reply",
    "bot_draft_summary_line",
    "bot_draft_summary_line_for",
    "bot_draft_summary_line_sop",
    "bot_draft_summary_text",
    "bot_draft_user",
    "bot_draft_view",
    "bot_draft_without_sop",
    "bot_draft_workflows",
    "bot_repository_name",
    "bot_result_run_id",
    "bot_run_label",
    "bot_workflow_name",
    "confirmBotDrafts",
    "confirm_bot_drafts",
    "dispatchBotIssue",
    "dispatch_bot_issue",
    "executeBotDraft",
    "execute_bot_draft",
    "get_assistant_handlers",
    "recordBotOrigin",
    "record_bot_origin",
    "register_routes",
    "resolveAssistantDrafts",
    "resolve_assistant_drafts",
    "setDraftBodyField",
    "set_draft_body_field",
    "startBotDraftIssue",
    "start_bot_draft_issue",
]
