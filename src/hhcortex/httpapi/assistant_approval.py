"""Assistant write approval helpers, draft preflight warnings and resolution."""

from __future__ import annotations

import json
from typing import Any

from . import auth_context as ac
from . import gin_helpers as gh

ASSISTANT_APPROVAL_CONFIRM = "confirm"
ASSISTANT_APPROVAL_ASSISTED = "assisted"
ASSISTANT_APPROVAL_AUTO = "auto"

AssistantApprovalConfirm = ASSISTANT_APPROVAL_CONFIRM
AssistantApprovalAssisted = ASSISTANT_APPROVAL_ASSISTED
AssistantApprovalAuto = ASSISTANT_APPROVAL_AUTO

APPROVAL_USER_CHANGED_ERROR = "登录账号已变更，请刷新页面后重试"

GENERIC_DOCKER_SANDBOX_ID = "generic-docker"


def normalize_assistant_approval_mode(mode: Any) -> str:
    value = str(mode or "").strip().lower()
    if value == ASSISTANT_APPROVAL_ASSISTED:
        return ASSISTANT_APPROVAL_ASSISTED
    if value == ASSISTANT_APPROVAL_AUTO:
        return ASSISTANT_APPROVAL_AUTO
    return ASSISTANT_APPROVAL_CONFIRM


normalizeAssistantApprovalMode = normalize_assistant_approval_mode
normalize_approval_mode = normalize_assistant_approval_mode


def assistant_approval_user_conflict(current_id: Any, approval_user_id: Any) -> bool:
    try:
        approval = int(approval_user_id or 0)
        current = int(current_id or 0)
    except (TypeError, ValueError):
        return False
    return approval != 0 and approval != current


def require_assistant_approval_user(*args: Any) -> bool:
    """Check the browser-attached account against the authenticated account.

    Two-argument form returns whether the check passed.  The three-argument
    form accepts ``(context, current_id, approval_user_id)``: on mismatch it
    emits the 409 payload through a duck-typed context writer when available
    and returns False.
    """
    if len(args) == 2:
        current_id, approval_user_id = args
        return not assistant_approval_user_conflict(current_id, approval_user_id)
    if len(args) == 3:
        target, current_id, approval_user_id = args
        if not assistant_approval_user_conflict(current_id, approval_user_id):
            return True
        payload = {"error": APPROVAL_USER_CHANGED_ERROR}
        for name in ("json", "JSON"):
            writer = getattr(target, name, None)
            if callable(writer):
                try:
                    writer(409, payload)
                except Exception:
                    pass
                return False
        return False
    raise TypeError("require_assistant_approval_user expects 2 or 3 arguments")


requireAssistantApprovalUser = require_assistant_approval_user


def approval_user_conflict_response() -> Any:
    return gh.json_response({"error": APPROVAL_USER_CHANGED_ERROR}, 409)


def _go_json(value: Any) -> str:
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def _trim(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        if camel:
            # Also accept camelCase keys on plain dicts.
            pascal = camel[:1].upper() + camel[1:]
            if pascal in obj:
                return obj[pascal]
        return default
    if hasattr(obj, name):
        return getattr(obj, name)
    if camel and hasattr(obj, camel):
        return getattr(obj, camel)
    return default


def _go_sprint(value: Any) -> str:
    if value is None:
        return "<nil>"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        try:
            return _go_json(value)
        except Exception:
            return str(value)
    return str(value)


def _path_value(values: Any, name: str) -> str:
    if not isinstance(values, dict):
        return ""
    if name not in values or values[name] is None:
        return ""
    return _go_sprint(values[name]).strip()


def _truncate_runes(value: str, limit: int) -> str:
    text = (value or "").strip()
    runes = list(text)
    if limit <= 0 or len(runes) <= limit:
        return text
    return "".join(runes[:limit]) + "…"


def assistant_risky_tool_name(tool: str) -> bool:
    try:
        from .agent_tool_catalog import assistant_risky_tool_name as risky

        return bool(risky(tool))
    except Exception:
        import re

        value = _trim(tool)
        if value == "sync_start":
            return True
        return bool(
            re.search(
                r"(_delete|_publish|_dispatch|_start|_cancel|_reject|_run|_restore|_pass|_retry|_pause|_resume|_reopen)$",
                value,
            )
        )


assistantRiskyToolName = assistant_risky_tool_name


def assistant_draft_risky(draft: Any) -> bool:
    return assistant_risky_tool_name(str(_draft_get(draft, "tool", "") or ""))


assistantDraftRisky = assistant_draft_risky


def _draft_get(draft: Any, name: str, default: Any = None) -> Any:
    if isinstance(draft, dict):
        if name in draft:
            return draft[name]
        camel = "".join(part if idx == 0 else part.capitalize() for idx, part in enumerate(name.split("_")))
        return draft.get(camel, default)
    return getattr(draft, name, default)


def _draft_set(draft: Any, name: str, value: Any) -> None:
    if isinstance(draft, dict):
        draft[name] = value
        return
    try:
        setattr(draft, name, value)
    except Exception:
        pass


def _copy_draft(draft: Any) -> Any:
    if isinstance(draft, dict):
        return dict(draft)
    try:
        import copy
        import dataclasses

        if dataclasses.is_dataclass(draft) and not isinstance(draft, type):
            return dataclasses.replace(draft)
        return copy.copy(draft)
    except Exception:
        return draft


def _draft_tool(draft: Any) -> str:
    return _trim(_draft_get(draft, "tool", ""))


def _draft_body_bytes(draft: Any) -> bytes:
    body = _draft_get(draft, "body")
    if body is None:
        return b""
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    try:
        return _go_json(body).encode("utf-8")
    except Exception:
        return b""


def _body_object(body: Any) -> dict[str, Any] | None:
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8", errors="replace")
    elif isinstance(body, str):
        text = body
    else:
        return None
    if not text.strip():
        return None
    try:
        parsed = json.loads(text)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def assistant_global_save_tool(tool: str) -> bool:
    return _trim(tool) in ("projects_save", "business_domains_save", "sync_config_save")


assistantGlobalSaveTool = assistant_global_save_tool


def assistant_project_scoped_save_tool(tool: str) -> bool:
    value = _trim(tool)
    return value != "assistant_tasks_save" and (value.endswith("_save") or value == "workflows_clone")


assistantProjectScopedSaveTool = assistant_project_scoped_save_tool


def scope_assistant_save_project_id(tool: str, obj: dict[str, Any], project_id: str) -> bool:
    project_id = _trim(project_id)
    if assistant_global_save_tool(tool):
        if "projectId" in obj:
            del obj["projectId"]
            return True
        return False
    if project_id == "":
        return False
    raw = obj.get("projectId")
    blank = isinstance(raw, str) and raw.strip() == ""
    if "projectId" not in obj or blank or not isinstance(raw, str):
        obj["projectId"] = project_id
        return True
    return False


scopeAssistantSaveProjectID = scope_assistant_save_project_id


def inject_assistant_draft_project_id(tool: str, body: Any, project_id: str) -> Any:
    """Inject missing projectId/name into a save draft body.

    Returns the input body unchanged when nothing was modified.  When the
    body changes, a compact sorted JSON encoding is returned in the same broad
    representation as the input (str, bytes or dict).
    """
    tool = _trim(tool)
    if not assistant_project_scoped_save_tool(tool) or body is None:
        return body
    if isinstance(body, (bytes, bytearray)) and len(body) == 0:
        return body
    if isinstance(body, str) and body == "":
        return body
    was_dict = isinstance(body, dict)
    obj = _body_object(body)
    if obj is None:
        return body
    if was_dict:
        obj = dict(obj)
    changed = scope_assistant_save_project_id(tool, obj, project_id)
    raw_name = obj.get("name")
    name_blank = "name" not in obj or not isinstance(raw_name, str) or raw_name.strip() == ""
    if name_blank:
        ident = obj.get("id")
        if isinstance(ident, str) and ident.strip() != "":
            obj["name"] = ident
            changed = True
    if not changed:
        return body
    encoded = _go_json(obj)
    if was_dict:
        return obj
    if isinstance(body, (bytes, bytearray)):
        return encoded.encode("utf-8")
    return encoded


injectAssistantDraftProjectID = inject_assistant_draft_project_id


def assistant_draft_ref_id(draft: Any) -> str:
    path = _draft_get(draft, "path")
    query = _draft_get(draft, "query")
    for value in (
        _path_value(path, "id"),
        _path_value(query, "id"),
        _path_value(path, "workflowId"),
        _path_value(query, "workflowId"),
    ):
        if value != "":
            return value
    obj = _body_object(_draft_get(draft, "body"))
    if obj is None:
        return ""
    for key in ("id", "workflowId"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip() != "":
            return value.strip()
    return ""


assistantDraftRefID = assistant_draft_ref_id


# ---------------------------------------------------------------------------
# Repository access helpers


def _handler_repo(handler: Any) -> Any:
    if handler is None:
        return None
    return getattr(handler, "repo", None) or getattr(handler, "store", None)


def _direct_or_suberepo(handler: Any, suberepo: str) -> Any:
    repo = _handler_repo(handler)
    if repo is None:
        return None
    if getattr(repo, suberepo, None) is not None:
        return getattr(repo, suberepo)
    return repo


async def _repo_call(
    handler: Any,
    suberepo: str,
    names: tuple[str, ...],
    *args: Any,
    default: Any = None,
) -> Any:
    repo = _handler_repo(handler)
    if repo is None:
        return default
    direct = None
    for name in names:
        if callable(getattr(repo, name, None)):
            direct = repo
            break
    target = direct if direct is not None else getattr(repo, suberepo, None)
    if target is None:
        return default
    return await ac._call(target, names, *args, default=default)


async def _lookup(
    handler: Any,
    suberepo: str,
    names: tuple[str, ...],
    ident: str,
) -> tuple[Any, bool]:
    try:
        value = await _repo_call(handler, suberepo, names, ident, default=None)
    except Exception:
        return None, False
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0], bool(value[1]) and value[0] is not None
    if value is None:
        return None, False
    return value, True


async def _project_delete_blockers(handler: Any, project_id: str) -> list[str]:
    from hhcortex.domain.models import AnalyticsFilter
    from hhcortex.domain.run_eval import terminal_run_status

    out: list[str] = []
    try:
        runs = await _repo_call(
            handler,
            "runs",
            ("run_summaries_for", "RunSummariesFor"),
            AnalyticsFilter(project_ids=[project_id]),
            "",
            default=None,
        )
    except Exception:
        return ["运行记录无法读取"]
    runs = list(runs or [])
    try:
        from . import project_access as pa
    except Exception:
        pa = None
    issue_project: dict[str, str] = {}
    for run in runs:
        ctx = _get(run, "execution_context", "ExecutionContext", None)
        issue_id = str(_get(ctx, "issue_id", "issueId", "") or "") if ctx is not None else ""
        if issue_id and not str(_get(ctx, "project_id", "projectId", "") or "").strip() and issue_id not in issue_project:
            issue, found = await _lookup(handler, "issues", ("issue", "Issue"), issue_id)
            issue_project[issue_id] = (
                str(_get(issue, "project_id", "projectId", "") or "") if found and issue else ""
            )
    active = 0
    for run in runs:
        ctx = _get(run, "execution_context", "ExecutionContext", None)
        issue_id = str(_get(ctx, "issue_id", "issueId", "") or "") if ctx is not None else ""
        if pa is not None and callable(getattr(pa, "run_project_id", None)):
            run_project = pa.run_project_id(run, issue_project.get(issue_id, ""))
        else:
            run_project = str(
                _get(ctx, "project_id", "projectId", "") if ctx is not None else ""
            ) or issue_project.get(issue_id, "")
        if str(run_project or "").strip() != project_id:
            continue
        status = str(_get(run, "status", "Status", "") or "")
        if not terminal_run_status(status):
            active += 1
    if active > 0:
        out.append(f"{active} 个未结束的运行")
    jobs: list[str] = []
    try:
        schedule_jobs = await _repo_call(
            handler, "catalog", ("schedule_jobs", "ScheduleJobs"), default=[]
        )
    except Exception:
        return out
    for job in list(schedule_jobs or []):
        if bool(_get(job, "enabled", "Enabled", False)) and str(
            _get(job, "project_id", "projectId", "") or ""
        ) == project_id:
            jobs.append("「" + str(_get(job, "name", "Name", "") or "") + "」")
    if jobs:
        out.append("启用中的定时任务" + "".join(jobs))
    return out


# ---------------------------------------------------------------------------
# Draft warnings


async def workflow_draft_node_warnings(handler: Any, draft: Any) -> list[str]:
    body = _draft_get(draft, "body")
    if body is None or (isinstance(body, (str, bytes, bytearray)) and len(body) == 0):
        return []
    obj = _body_object(body)
    if obj is None:
        return []
    try:
        from hhcortex.domain.preview import is_preview_build_agent, is_preview_build_node
    except Exception:

        def is_preview_build_node(value: Any) -> bool:
            return str(value or "").strip() == "af-preview-build"

        def is_preview_build_agent(value: Any) -> bool:
            return str(value or "").strip() in ("af-preview-builder", "af-preview-build")

    project_id = obj.get("projectId")
    project_id = project_id if isinstance(project_id, str) else ""
    nodes = obj.get("nodes")
    if not isinstance(nodes, list):
        return []
    warns: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_id = str(node.get("id") or node.get("ID") or "")
        name = node.get("name")
        name = str(name) if isinstance(name, str) else ""
        if name == "":
            name = node_id
        node_type = str(node.get("type") or node.get("Type") or "").strip().lower()
        if node_type in ("", "agent"):
            agent_id = node.get("agentId")
            if agent_id is None:
                agent_id = node.get("agent_id")
            agent_id = str(agent_id) if isinstance(agent_id, str) else ""
            if agent_id.strip() == "":
                warns.append(
                    f"节点 {name} 是 agent 节点但未绑定角色（缺少 agentId），保存后该节点无法执行"
                )
                continue
            if is_preview_build_node(node_id) and is_preview_build_agent(agent_id):
                continue
            role, ok = await _lookup(
                handler, "catalog", ("agent", "Agent"), agent_id.strip()
            )
            if not ok:
                warns.append(
                    f"节点 {name} 绑定的角色 {agent_id} 不存在，请先创建该角色或改用现有角色"
                )
            elif project_id.strip() != "":
                try:
                    from .assistant_sop_designer import workflow_can_use_role

                    can_use = workflow_can_use_role(role, project_id)
                except Exception:
                    owner = str(_get(role, "project_id", "ProjectID", "") or "").strip()
                    can_use = owner != "" and (
                        owner == project_id.strip() or bool(_get(role, "shared", "Shared", False))
                    )
                if not can_use:
                    role_name = _get(role, "name", "Name", "")
                    warns.append(
                        f"节点 {name} 绑定的角色「{role_name}」不属于当前项目也未共享，"
                        "保存会失败；请换成本项目的角色，或先把它复制到本项目"
                    )
        elif node_type == "script":
            script = node.get("script")
            if not isinstance(script, str) or script.strip() == "":
                warns.append(f"节点 {name} 是 script 节点但缺少脚本内容，保存后无法执行")
        elif node_type == "sop":
            sop_id = node.get("sopWorkflowId")
            if sop_id is None:
                sop_id = node.get("sop_workflow_id")
            if not isinstance(sop_id, str) or sop_id.strip() == "":
                warns.append(f"节点 {name} 是 sop 节点但未引用工作流（缺少 sopWorkflowId）")
    return warns


workflowDraftNodeWarnings = workflow_draft_node_warnings


async def workflow_delete_warnings(handler: Any, workflow_id: str) -> list[str]:
    workflow, ok = await _lookup(
        handler, "catalog", ("workflow", "Workflow"), workflow_id
    )
    if not ok:
        return [f"LOOP {workflow_id} 不存在，执行将失败"]
    out: list[str] = []
    if bool(_get(workflow, "generic", "Generic", False)):
        out.append("通用模板不可删除，如需修改请直接保存新版本")
    running = 0
    try:
        runs = list(
            await _repo_call(handler, "runs", ("runs", "Runs"), default=[]) or []
        )
    except Exception:
        runs = []
    for run in runs:
        if str(_get(run, "workflow_id", "WorkflowID", "") or "") == workflow_id and str(
            _get(run, "status", "Status", "") or ""
        ) in ("running", "waiting"):
            running += 1
    if running > 0:
        out.append(f"该 LOOP 还有 {running} 个进行中的运行，请先终止后再删除")
    bound: list[str] = []
    try:
        issues = list(
            await _repo_call(handler, "issues", ("issues", "Issues"), default=[]) or []
        )
    except Exception:
        issues = []
    for issue in issues:
        if (
            str(_get(issue, "workflow_id", "workflowId", "") or "") == workflow_id
            and str(_get(issue, "status", "") or "") != "closed"
        ):
            bound.append(str(_get(issue, "id", "ID", "") or ""))
    if bound:
        out.append(
            f"该 LOOP 仍被 {len(bound)} 个未关闭的 Issue 绑定（{'、'.join(bound)}），请先改绑"
        )
    return out


workflowDeleteWarnings = workflow_delete_warnings


def shared_asset_warnings(
    kind: str, shared: bool, ref_names: list[str], ref_kind: str
) -> list[str]:
    out: list[str] = []
    if shared:
        out.append(f"共享状态的{kind}不能删除，请先取消共享")
    if ref_names:
        out.append(
            f"{kind}仍被 {len(ref_names)} 个{ref_kind}引用（{'、'.join(ref_names)}），请先解除引用"
        )
    return out


sharedAssetWarnings = shared_asset_warnings


async def agent_names_referencing(handler: Any, kind: str, ident: str) -> list[str]:
    try:
        agents = list(
            await _repo_call(handler, "catalog", ("agents", "Agents"), default=[]) or []
        )
    except Exception:
        agents = []
    names: list[str] = []
    for agent in agents:
        if kind == "skill":
            refs = _get(agent, "skills", "Skills", []) or []
        else:
            refs = _get(agent, "rules", "Rules", []) or []
        for ref in refs:
            if ref == ident:
                names.append(str(_get(agent, "name", "Name", "") or ""))
                break
    return names


agentNamesReferencing = agent_names_referencing


async def workflow_names_referencing_sandbox(handler: Any, ident: str) -> list[str]:
    ident = _trim(ident)
    canonical_id = ident
    profile, ok = await _lookup(
        handler, "catalog", ("sandbox", "Sandbox"), ident
    )
    if ok and profile is not None:
        profile_id = _trim(str(_get(profile, "id", "ID", "") or ""))
        if profile_id != "":
            canonical_id = profile_id
    try:
        workflows = list(
            await _repo_call(handler, "catalog", ("workflows", "Workflows"), default=[])
            or []
        )
    except Exception:
        workflows = []
    names: list[str] = []
    for workflow in workflows:
        if bool(_get(workflow, "auto_select_sandbox", "AutoSelectSandbox", False)):
            continue
        ref = _trim(str(_get(workflow, "sandbox_profile_id", "SandboxProfileID", "") or ""))
        if ref.lower() == ident.lower() or ref.lower() == canonical_id.lower():
            names.append(str(_get(workflow, "name", "Name", "") or ""))
    return names


workflowNamesReferencingSandbox = workflow_names_referencing_sandbox


async def assistant_draft_warnings(handler: Any, draft: Any) -> list[str]:
    if handler is None or _handler_repo(handler) is None:
        return []
    tool = _draft_tool(draft)
    if tool == "workflows_save":
        warns = list(await workflow_draft_node_warnings(handler, draft))
        body = _draft_get(draft, "body")
        try:
            from .assistant_sop_designer import workflow_draft_graph_warnings

            warns.extend(workflow_draft_graph_warnings(body) or [])
        except Exception:
            pass
        if warns:
            return warns
    ident = assistant_draft_ref_id(draft)
    if ident == "":
        if tool.endswith("_delete"):
            return ["草稿缺少目标资源 id，执行将失败"]
        return []
    if tool == "projects_delete":
        project, ok = await _lookup(
            handler, "projects", ("project", "Project"), ident
        )
        archived = _get(project, "archived_at", "ArchivedAt", None) if ok else None
        if not ok or archived is not None:
            return [f"项目 {ident} 不存在或已删除，执行将失败"]
        blockers = await _project_delete_blockers(handler, ident)
        if blockers:
            return ["项目还有" + "、".join(blockers) + "，请先停止，否则执行将失败"]
        return ["删除后项目从列表中移除，需求、运行和设置保留，可以恢复"]
    if tool == "agents_delete":
        agent, ok = await _lookup(handler, "catalog", ("agent", "Agent"), ident)
        if not ok:
            return [f"角色 {ident} 不存在，执行将失败"]
        out: list[str] = []
        if bool(_get(agent, "shared", "Shared", False)):
            out.append("共享状态的角色不能删除，请先取消共享")
        try:
            names = list(
                await _repo_call(
                    handler,
                    "catalog",
                    ("workflow_names_using_agent", "WorkflowNamesUsingAgent"),
                    agent,
                    default=[],
                )
                or []
            )
        except Exception:
            names = []
        if names:
            out.append(
                f"角色仍被 {len(names)} 个流程引用（{'、'.join(names)}），请先解除引用"
            )
        return out
    if tool == "rules_delete":
        rule, ok = await _lookup(handler, "catalog", ("rule", "Rule"), ident)
        if not ok:
            return [f"规则 {ident} 不存在，执行将失败"]
        names = await agent_names_referencing(handler, "rule", ident)
        return shared_asset_warnings(
            "规则", bool(_get(rule, "shared", "Shared", False)), names, "角色"
        )
    if tool == "skills_delete":
        skill, ok = await _lookup(handler, "catalog", ("skill", "Skill"), ident)
        if not ok:
            return [f"技能 {ident} 不存在，执行将失败"]
        names = await agent_names_referencing(handler, "skill", ident)
        return shared_asset_warnings(
            "技能", bool(_get(skill, "shared", "Shared", False)), names, "角色"
        )
    if tool == "sandboxes_delete":
        if ident.lower() == "local" or ident.lower() == GENERIC_DOCKER_SANDBOX_ID:
            return [f"内置沙箱 {ident} 不能删除"]
        item, ok = await _lookup(handler, "catalog", ("sandbox", "Sandbox"), ident)
        if not ok:
            return [f"沙箱 {ident} 不存在，执行将失败"]
        names = await workflow_names_referencing_sandbox(handler, ident)
        return shared_asset_warnings(
            "沙箱", bool(_get(item, "shared", "Shared", False)), names, "流程"
        )
    if tool == "workflows_delete":
        return await workflow_delete_warnings(handler, ident)
    return []


assistantDraftWarnings = assistant_draft_warnings


# ---------------------------------------------------------------------------
# Draft resolution


async def resolve_assistant_drafts(
    handler: Any,
    ctx: Any,
    user: Any,
    project_id: str,
    drafts: list[Any],
    mode: str,
) -> list[Any]:
    from . import assistant_write as write
    from .agent_tool_catalog import assistant_public_operations
    from .assistant_approval_review import (
        AssistantApprovalReview,
        approvalSourceBuiltinPlatform,
        review_assistant_action,
        with_approval_action_source,
    )

    out: list[Any] = []
    auto: list[Any] = []
    operations = assistant_public_operations()
    for raw_draft in drafts:
        draft = _copy_draft(raw_draft)
        # Review receipts are host-generated, never accepted from model output.
        _draft_set(draft, "review", None)
        _draft_set(draft, "decision", "")
        tool = _draft_tool(draft)
        body = inject_assistant_draft_project_id(tool, _draft_get(draft, "body"), project_id)
        _draft_set(draft, "body", body)
        warnings = await assistant_draft_warnings(handler, draft)
        _draft_set(draft, "warnings", list(warnings))
        if mode == ASSISTANT_APPROVAL_ASSISTED:
            _draft_set(draft, "auto", True)
            if warnings:
                review = AssistantApprovalReview(
                    outcome="deny",
                    risk_level="medium",
                    user_authorization="unknown",
                    model="rule",
                    rationale=_truncate_runes("；".join(warnings), 120),
                )
                _draft_set(draft, "review", review)
                _draft_set(draft, "decision", "rejected")
                out.append(draft)
                continue
            args: dict[str, Any] = {
                "path": _draft_get(draft, "path"),
                "query": _draft_get(draft, "query"),
            }
            raw_body = _draft_body_bytes(draft)
            if len(raw_body) > 0:
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    parsed = None
                args["body"] = parsed
            op = operations.get(tool)
            description = ""
            if op is not None:
                description = str(_get(op, "description", "Description", "") or "")
            local_ctx = with_approval_action_source(ctx, approvalSourceBuiltinPlatform)
            review = await gh.await_maybe(
                review_assistant_action(local_ctx, tool, description, args)
            )
            if not isinstance(review, AssistantApprovalReview) and isinstance(review, dict):
                review = AssistantApprovalReview.from_wire(review)
            _draft_set(draft, "review", review)
            allows = getattr(review, "allows", None)
            if callable(allows) and allows():
                auto.append(draft)
                continue
            _draft_set(draft, "decision", "rejected")
            out.append(draft)
            continue
        # Drafts with warnings degrade to confirmation cards even in auto mode.
        if len(warnings) == 0 and mode == ASSISTANT_APPROVAL_AUTO:
            _draft_set(draft, "auto", True)
            auto.append(draft)
            continue
        out.append(draft)
    if auto:
        auto_ctx = write.with_assistant_exec_mode(
            ctx, write.AssistantExecMode(auto_write=True)
        )
        apply_fn = getattr(handler, "apply_assistant_drafts", None)
        if not callable(apply_fn):
            apply_fn = getattr(handler, "applyAssistantDrafts", None)
        if callable(apply_fn):
            applied = apply_fn(auto_ctx, user, project_id, auto)
        else:
            applied = write.apply_assistant_drafts(handler, auto_ctx, user, project_id, auto)
        applied_list = await gh.await_maybe(applied)
        out.extend(list(applied_list or []))
    return out


resolveAssistantDrafts = resolve_assistant_drafts


class AssistantApprovalMixin:
    """Approval, draft preflight and resolution helpers for AssistantHandlers."""

    async def resolve_assistant_drafts(
        self, ctx: Any, user: Any, project_id: str, drafts: list[Any], mode: str
    ) -> list[Any]:
        return await resolve_assistant_drafts(self, ctx, user, project_id, drafts, mode)

    async def workflow_draft_node_warnings(self, draft: Any) -> list[str]:
        return await workflow_draft_node_warnings(self, draft)

    async def assistant_draft_warnings(self, draft: Any) -> list[str]:
        return await assistant_draft_warnings(self, draft)

    async def workflow_delete_warnings(self, workflow_id: str) -> list[str]:
        return await workflow_delete_warnings(self, workflow_id)

    async def agent_names_referencing(self, kind: str, ident: str) -> list[str]:
        return await agent_names_referencing(self, kind, ident)

    async def workflow_names_referencing_sandbox(self, ident: str) -> list[str]:
        return await workflow_names_referencing_sandbox(self, ident)

    resolveAssistantDrafts = resolve_assistant_drafts
    workflowDraftNodeWarnings = workflow_draft_node_warnings
    assistantDraftWarnings = assistant_draft_warnings
    workflowDeleteWarnings = workflow_delete_warnings
    agentNamesReferencing = agent_names_referencing
    workflowNamesReferencingSandbox = workflow_names_referencing_sandbox


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    del server


__all__ = [
    "APPROVAL_USER_CHANGED_ERROR",
    "ASSISTANT_APPROVAL_ASSISTED",
    "ASSISTANT_APPROVAL_AUTO",
    "ASSISTANT_APPROVAL_CONFIRM",
    "GENERIC_DOCKER_SANDBOX_ID",
    "AssistantApprovalAssisted",
    "AssistantApprovalAuto",
    "AssistantApprovalConfirm",
    "AssistantApprovalMixin",
    "agent_names_referencing",
    "approval_user_conflict_response",
    "assistant_approval_user_conflict",
    "assistant_draft_ref_id",
    "assistant_draft_risky",
    "assistant_draft_warnings",
    "assistant_global_save_tool",
    "assistant_project_scoped_save_tool",
    "assistant_risky_tool_name",
    "inject_assistant_draft_project_id",
    "normalize_assistant_approval_mode",
    "register_routes",
    "require_assistant_approval_user",
    "resolve_assistant_drafts",
    "scope_assistant_save_project_id",
    "shared_asset_warnings",
    "workflow_delete_warnings",
    "workflow_draft_node_warnings",
    "workflow_names_referencing_sandbox",
]