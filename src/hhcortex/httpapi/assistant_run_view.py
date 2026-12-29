"""Compact assistant run views and credential hints."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from . import gin_helpers as gh
from .assistant_preferences import handler_repo

ASSISTANT_RUN_LIST_LIMIT = 30
ASSISTANT_RUN_ERROR_LIMIT = 1500
ASSISTANT_RUN_OUTPUT_TAIL = 1200
ASSISTANT_RUN_BRIEF_TAIL = 240

_RUN_LIST_NOTE = (
    "按更新时间倒序的摘要；problems 是失败或等待确认的节点及原因。"
    "要看某条运行的完整诊断（节点错误、门禁原因、凭证修复步骤）请调用 runs_get。"
)
_RUN_DETAIL_NOTE = (
    "已省略 workflowSnapshot 等大字段。problems 列出失败 / 等待人工确认的节点与原因；"
    "credential 表示需要运行责任人本人配置的个人凭证及步骤。"
    "节点执行日志用 runs_logs_list，遥测用 runs_telemetry_list。"
)


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _trim(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _wire_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _wire_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_value(item) for item in value]
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return _wire_value(to_wire())
    return gh._wire_value(value)


def _wire_time(value: Any) -> str:
    if value is None:
        return "0001-01-01T00:00:00Z"
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        if value.year <= 1:
            return "0001-01-01T00:00:00Z"
        from hhcortex.domain.models import _wire_time as domain_wire_time

        return domain_wire_time(value)
    return "0001-01-01T00:00:00Z"


def _is_zero_time(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, datetime):
        return value.year <= 1
    return str(value).startswith("0001-01-01")


def _parse_time(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    from hhcortex.domain.models import _parse_time as domain_parse_time

    return domain_parse_time(value)


def _agent_cli_rules() -> list[tuple[str, str, re.Pattern[str], str, list[str]]]:
    try:
        from hhcortex.domain.user import AgentCLIExecutorKinds
    except Exception:
        AgentCLIExecutorKinds = []  # type: ignore[assignment]
    try:
        from .feature_model import assistant_engine_credential_field, assistant_engine_label
    except Exception:
        return []
    rules: list[tuple[str, str, re.Pattern[str], str, list[str]]] = []
    for kind in AgentCLIExecutorKinds or []:
        name = assistant_engine_label(kind)
        label = name + " API Key"
        rules.append(
            (
                assistant_engine_credential_field(kind),
                label,
                re.compile(r"\b" + re.escape(name) + r"[^。\n]{0,20}API Key", re.IGNORECASE),
                "",
                [f"到「个人配置 → {label}」检查凭据，保存后重试"],
            )
        )
    return rules


def _credential_rules() -> list[tuple[str, str, re.Pattern[str], str, list[str]]]:
    rules: list[tuple[str, str, re.Pattern[str], str, list[str]]] = [
        (
            "executors",
            "执行器",
            re.compile(r"配置至少一个 CLI 的凭据|选择已配置个人凭据的执行器"),
            "",
            ["在个人配置中添加要使用的执行器，再重试"],
        ),
        (
            "codexApiKey",
            "Codex API Key",
            re.compile(r"Codex[^。\n]{0,16}API Key", re.IGNORECASE),
            "",
            [
                "到慧核「个人配置 → Codex API Key」填写 Key（及 Base URL）并保存，或把执行机器的认证方式切回本机登录",
                "回到运行重试失败节点",
            ],
        ),
        (
            "claudeCodeApiKey",
            "Claude Code API Key",
            re.compile(r"Claude Code[^。\n]{0,16}API Key", re.IGNORECASE),
            "",
            [
                "到慧核「个人配置 → Claude Code API Key」填写 Key（及 Base URL）并保存，或把执行机器的认证方式切回本机登录",
                "回到运行重试失败节点",
            ],
        ),
        (
            "codeBuddyApiKey",
            "CodeBuddy API Key",
            re.compile(r"CodeBuddy[^。\n]{0,20}(API Key|Key|凭据)", re.IGNORECASE),
            "https://www.codebuddy.ai/profile/keys",
            [
                "确认 CodeBuddy 账号所在站点并在该站点创建 API Key：国际站 https://www.codebuddy.ai/profile/keys ，"
                "国内站 https://copilot.tencent.com/profile/ ，iOA https://tencent.sso.copilot.tencent.com/profile/keys",
                "到慧核「个人配置 → CodeBuddy API Key」选择同一网络环境，粘贴 Key 并保存；"
                "DeepSeek、OpenAI 等第三方模型的 Key 不能用作 CodeBuddy Key",
                "回到运行重试失败节点",
            ],
        ),
        (
            "gitSshKey",
            "Git SSH 密钥",
            re.compile(r"Git SSH (密钥|私钥)"),
            "",
            [
                "把公钥添加到代码托管账号，并按需授予仓库写权限",
                "到慧核「个人配置 → Git SSH 密钥」为该主机添加无口令私钥，同一主机的仓库自动共用",
                "请管理员信任仓库的 SSH 主机，然后重试",
            ],
        ),
        (
            "gitToken",
            "GitHub Git Token",
            re.compile(
                r"Git Token|工蜂[^。\n]{0,12}令牌|could not read Username|Authentication failed|"
                r"HTTP Basic: Access denied|terminal prompts disabled|requested URL returned error: 40[13]",
                re.IGNORECASE,
            ),
            "https://github.com/settings/tokens",
            [
                "打开 GitHub「Settings → Developer settings → Personal access tokens」新建令牌",
                "为目标仓库授予 Contents 和 Pull requests 的读写权限，创建后立即复制 token",
                "到慧核「个人配置 → GitHub Git Token」粘贴，点「校验」，通过后自动保存",
                "回到运行重试失败节点",
            ],
        ),
    ]
    rules.extend(_agent_cli_rules())
    return rules


CREDENTIAL_RULES = _credential_rules()


def assistant_credential_problem(text: str, owner: str) -> dict[str, Any] | None:
    if _trim(text) == "":
        return None
    for field, label, rule, help_url, steps in CREDENTIAL_RULES:
        if rule.search(text):
            out: dict[str, Any] = {"field": field, "label": label}
            if owner:
                out["owner"] = owner
            out["settings"] = "个人配置 → " + label
            if help_url:
                out["helpUrl"] = help_url
            out["steps"] = list(steps)
            return out
    return None


def tail_runes(text: str, maximum: int) -> str:
    value = str(text or "").strip()
    if len(value) <= maximum:
        return value
    return "…" + value[len(value) - maximum :]


def _non_empty(*values: str) -> list[str]:
    out: list[str] = []
    for value in values:
        trimmed = _trim(value)
        if trimmed:
            out.append(trimmed)
    return out


def _run_repository_contexts(run: Any) -> list[Any]:
    try:
        from hhcortex.domain.run import run_repository_contexts

        return list(run_repository_contexts(run))
    except Exception:
        repositories = _get(run, "repositories", default=None) or []
        if repositories:
            return list(repositories)
        repository = _get(run, "repository", default=None)
        if repository is not None:
            return [repository]
        return []


def _run_is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace

        return bool(run_is_workspace(run))
    except Exception:
        return str(_get(run, "kind", default="") or "") == "workspace"


def _node_recovery_summary(node: Any) -> tuple[str, str]:
    try:
        from hhcortex.domain.run_eval import node_run_recovery_summary

        return node_run_recovery_summary(node)
    except Exception:
        return "", ""


def _approval_wait_reason(run: Any, node_id: str) -> str:
    try:
        from hhcortex.domain.workflow import approval_wait_reason

        return approval_wait_reason(run, node_id)
    except Exception:
        return ""


def _repository_base_branch(rc: Any) -> str:
    branch = _trim(_get(rc, "base_branch", "baseBranch", ""))
    if branch:
        return branch
    return _trim(_get(rc, "default_branch", "defaultBranch", ""))


def assistant_run_node_order(run: Any) -> list[str]:
    seen: set[str] = set()
    order: list[str] = []
    snapshot = _get(run, "workflow_snapshot", "workflowSnapshot", None)
    for node in (_get(snapshot, "nodes", default=None) or []) if snapshot is not None else []:
        node_id = str(_get(node, "id", default="") or "")
        if node_id and node_id not in seen:
            seen.add(node_id)
            order.append(node_id)
    extra = sorted(str(node_id) for node_id in (_get(run, "nodes", default=None) or {}) if node_id not in seen)
    order.extend(extra)
    return order


def assistant_run_node_definition(run: Any, node_id: str) -> Any:
    snapshot = _get(run, "workflow_snapshot", "workflowSnapshot", None)
    for node in (_get(snapshot, "nodes", default=None) or []) if snapshot is not None else []:
        if str(_get(node, "id", default="") or "") == node_id:
            return node
    return {"id": node_id, "name": "", "type": ""}


def assistant_gate_view(gate: Any) -> dict[str, Any] | None:
    if gate is None:
        return None
    reason = _truncate_runes(_get(gate, "reason", default=""), 800)
    action = _truncate_runes(_get(gate, "action_required", "actionRequired", ""), 600)
    summary = _truncate_runes(_get(gate, "summary", default=""), 600)
    findings_raw = list(_get(gate, "findings", default=None) or [])
    findings: list[dict[str, Any]] = []
    for finding in findings_raw[:6]:
        findings.append(
            {
                "severity": _wire_value(_get(finding, "severity", default="")),
                "title": _wire_value(_get(finding, "title", default="")),
                "evidence": _truncate_runes(_get(finding, "evidence", default=""), 200),
            }
        )
    out: dict[str, Any] = {
        "decision": _wire_value(_get(gate, "decision", default="")),
        "reason": reason,
    }
    if action:
        out["actionRequired"] = action
    if summary:
        out["summary"] = summary
    if findings:
        out["findings"] = findings
    route = _wire_value(_get(gate, "route", default=None) or [])
    if route:
        out["route"] = route
    return out


def _truncate_runes(value: Any, maximum: int) -> str:
    text = str(value or "")
    if len(text) <= maximum:
        return text
    return text[:maximum] + "…"


WORKSPACE_PREPARATION_STAGES = (
    ("clone", "克隆仓库"),
    ("image", "构建沙箱镜像"),
    ("preparation", "工作区准备脚本"),
)


def workspace_preparation_problems(run: Any, owner: str, limit: int) -> list[dict[str, Any]]:
    failed: dict[str, str] = {}
    for event in _get(run, "events", default=None) or []:
        event_type = str(_get(event, "type", default="") or "")
        if not event_type.startswith("workspace."):
            continue
        rest = event_type[len("workspace.") :]
        if "." not in rest:
            continue
        stage, kind = rest.split(".", 1)
        if kind == "failed":
            failed[stage] = _trim(_get(event, "message", default=""))
        elif kind in ("started", "completed"):
            failed.pop(stage, None)
    out: list[dict[str, Any]] = []
    for key, name in WORKSPACE_PREPARATION_STAGES:
        if key not in failed:
            continue
        reason = failed[key] or (name + "失败")
        item: dict[str, Any] = {
            "nodeName": name,
            "kind": "failed",
            "reason": _truncate_runes(reason, limit),
        }
        credential = assistant_credential_problem(reason, owner)
        if credential is not None:
            item["credential"] = credential
        out.append(item)
    return out


def assistant_run_problems(run: Any, owner: str, limit: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    nodes = _get(run, "nodes", default=None) or {}
    pause_requested = bool(_get(run, "pause_requested", "pauseRequested", False))
    for node_id in assistant_run_node_order(run):
        node = nodes.get(node_id)
        if node is None:
            continue
        definition = assistant_run_node_definition(run, node_id)
        name = str(_get(definition, "name", default="") or "")
        if not name:
            name = node_id
        reason_suffix, next_step = _node_recovery_summary(node)
        if reason_suffix and not pause_requested:
            out.append(
                {
                    "nodeId": node_id,
                    "nodeName": name,
                    "kind": "failed",
                    "reason": _truncate_runes(reason_suffix + next_step, limit),
                }
            )
            continue
        status = str(_get(node, "status", default="") or "")
        if status == "failed":
            reason = _trim(_get(node, "error", default=""))
            gate = _get(node, "gate_result", "gateResult", None)
            if not reason and gate is not None:
                reason = _trim(_get(gate, "reason", default=""))
            if not reason:
                reason = "节点失败但没有记录错误，请用 runs_logs_list 查看执行日志"
            item: dict[str, Any] = {
                "nodeId": node_id,
                "nodeName": name,
                "kind": "failed",
                "reason": _truncate_runes(reason, limit),
            }
            credential = assistant_credential_problem(reason, owner)
            if credential is not None:
                item["credential"] = credential
            out.append(item)
        elif status == "waiting_approval":
            reason = ""
            if gate is not None:
                reason = _trim(
                    "；需要处理：".join(
                        _non_empty(
                            str(_get(gate, "reason", default="") or ""),
                            str(_get(gate, "action_required", "actionRequired", "") or ""),
                        )
                    )
                )
            if not reason:
                error = _trim(_get(node, "error", default=""))
                prefix = "agent requested human confirmation:"
                error = error.removeprefix(prefix)
                reason = _trim(error)
            if not reason and str(_get(definition, "type", default="") or "") == "approval":
                reason = _approval_wait_reason(run, node_id)
            if not reason:
                reason = "等待人工确认"
            item = {
                "nodeId": node_id,
                "nodeName": name,
                "kind": "waiting_approval",
                "reason": _truncate_runes(reason, limit),
            }
            credential = assistant_credential_problem(reason, owner)
            if credential is not None:
                item["credential"] = credential
            out.append(item)
    if _run_is_workspace(run):
        out.extend(workspace_preparation_problems(run, owner, limit))
    if not out and str(_get(run, "status", default="") or "") == "failed":
        reason = "运行失败，但没有节点记录错误"
        events = list(_get(run, "events", default=None) or [])
        for event in reversed(events):
            message = _trim(_get(event, "message", default=""))
            if message:
                reason = message
                break
        item = {"kind": "failed", "reason": _truncate_runes(reason, limit)}
        credential = assistant_credential_problem(reason, owner)
        if credential is not None:
            item["credential"] = credential
        out.append(item)
    return out


def assistant_run_detail(run: Any, owner: str = "") -> dict[str, Any]:
    snapshot = _get(run, "workflow_snapshot", "workflowSnapshot", None)
    workflow_name = str(_get(snapshot, "name", default="") or "") if snapshot is not None else ""
    out: dict[str, Any] = {
        "id": str(_get(run, "id", default="") or ""),
    }
    workflow_id = str(_get(run, "workflow_id", "workflowId", "") or "")
    if workflow_id:
        out["workflowId"] = workflow_id
    if workflow_name:
        out["workflowName"] = workflow_name
    out["status"] = str(_get(run, "status", default="") or "")
    admission = str(_get(run, "admission_state", "admissionState", "") or "")
    if admission:
        out["admissionState"] = admission
    if bool(_get(run, "cancel_requested", "cancelRequested", False)):
        out["cancelRequested"] = True
    if bool(_get(run, "pause_requested", "pauseRequested", False)):
        out["pauseRequested"] = True
    if owner:
        out["responsibleUser"] = owner
    execution = _get(run, "execution_context", "executionContext", None)
    out["executionContext"] = _wire_value(execution) if execution is not None else {}
    input_text = _truncate_runes(_get(run, "input", default=""), 800)
    if input_text:
        out["input"] = input_text
    repositories: list[dict[str, Any]] = []
    for rc in _run_repository_contexts(run):
        repo_item: dict[str, Any] = {}
        name = str(_get(rc, "name", default="") or "")
        if name:
            repo_item["name"] = name
        clone_url = str(_get(rc, "clone_url", "cloneUrl", "") or "")
        if clone_url:
            repo_item["cloneUrl"] = clone_url
        base_branch = _repository_base_branch(rc)
        if base_branch:
            repo_item["baseBranch"] = base_branch
        work_branch = str(_get(rc, "work_branch", "workBranch", "") or "")
        if work_branch:
            repo_item["workBranch"] = work_branch
        repositories.append(repo_item)
    if repositories:
        out["repositories"] = repositories
    problems = assistant_run_problems(run, owner, ASSISTANT_RUN_ERROR_LIMIT)
    problem_ids = {str(item.get("nodeId", "")) for item in problems}
    out["problems"] = problems
    nodes: list[dict[str, Any]] = []
    run_nodes = _get(run, "nodes", default=None) or {}
    for node_id in assistant_run_node_order(run):
        node = run_nodes.get(node_id)
        definition = assistant_run_node_definition(run, node_id)
        item: dict[str, Any] = {"id": node_id}
        name = str(_get(definition, "name", default="") or "")
        if name:
            item["name"] = name
        node_type = str(_get(definition, "type", default="") or "")
        if node_type:
            item["type"] = node_type
        item["status"] = "pending"
        if node is not None:
            item["status"] = str(_get(node, "status", default="") or "")
            attempt = int(_get(node, "attempt", default=0) or 0)
            if attempt:
                item["attempt"] = attempt
            rework = int(_get(node, "rework_count", "reworkCount", 0) or 0)
            if rework:
                item["reworkCount"] = rework
            model = str(_get(node, "model", default="") or "")
            if model:
                item["model"] = model
            error = _truncate_runes(_get(node, "error", default=""), ASSISTANT_RUN_ERROR_LIMIT)
            if error:
                item["error"] = error
            feedback = _truncate_runes(_get(node, "feedback", default=""), 600)
            if feedback:
                item["feedback"] = feedback
            gate = assistant_gate_view(_get(node, "gate_result", "gateResult", None))
            if gate is not None:
                item["gateResult"] = gate
            tail = ASSISTANT_RUN_OUTPUT_TAIL if node_id in problem_ids else ASSISTANT_RUN_BRIEF_TAIL
            output_tail = tail_runes(str(_get(node, "output", default="") or ""), tail)
            if output_tail:
                item["outputTail"] = output_tail
            started = _get(node, "started_at", "startedAt", None)
            if not _is_zero_time(started):
                item["startedAt"] = _wire_time(started)
            finished = _get(node, "finished_at", "finishedAt", None)
            if not _is_zero_time(finished):
                item["finishedAt"] = _wire_time(finished)
        nodes.append(item)
    out["nodes"] = nodes
    events = list(_get(run, "events", default=None) or [])
    if events:
        out["recentEvents"] = [_wire_value(event) for event in events[max(0, len(events) - 8) :]]
    usage = _get(run, "usage", default=None)
    out["usage"] = _wire_value(usage) if usage is not None else {}
    artifact_count = int(_get(run, "artifact_count", "artifactCount", 0) or 0)
    if artifact_count:
        out["artifactCount"] = artifact_count
    out["createdAt"] = _wire_time(_get(run, "created_at", "createdAt", None))
    out["updatedAt"] = _wire_time(_get(run, "updated_at", "updatedAt", None))
    out["note"] = _RUN_DETAIL_NOTE
    return out


def assistant_run_brief(run: Any, owner: str = "") -> dict[str, Any]:
    snapshot = _get(run, "workflow_snapshot", "workflowSnapshot", None)
    workflow_name = str(_get(snapshot, "name", default="") or "") if snapshot is not None else ""
    execution = _get(run, "execution_context", "executionContext", None)
    out: dict[str, Any] = {"id": str(_get(run, "id", default="") or "")}
    if workflow_name:
        out["workflowName"] = workflow_name
    status = str(_get(run, "status", default="") or "")
    out["status"] = status
    issue_id = str(_get(execution, "issue_id", "issueId", "") or "") if execution is not None else ""
    if issue_id:
        out["issueId"] = issue_id
    issue_number = int(_get(execution, "issue_number", "issueNumber", 0) or 0) if execution is not None else 0
    if issue_number:
        out["issueNumber"] = issue_number
    order = assistant_run_node_order(run)
    run_nodes = _get(run, "nodes", default=None) or {}
    done = 0
    active: list[str] = []
    for node_id in order:
        node = run_nodes.get(node_id)
        if node is None:
            continue
        node_status = str(_get(node, "status", default="") or "")
        if node_status in ("succeeded", "skipped"):
            done += 1
        elif node_status in ("running", "waiting_approval"):
            definition = assistant_run_node_definition(run, node_id)
            name = str(_get(definition, "name", default="") or "") or node_id
            active.append(f"{name}（{node_status}）")
    out["progress"] = f"{done}/{len(order)}"
    if active:
        out["activeNodes"] = active
    if status not in ("succeeded", "canceled", "cancelled"):
        problems = assistant_run_problems(run, owner, 300)
        if problems:
            out["problems"] = problems
    out["createdAt"] = _wire_time(_get(run, "created_at", "createdAt", None))
    out["updatedAt"] = _wire_time(_get(run, "updated_at", "updatedAt", None))
    return out


async def _user_login(handler: Any, user_id: int) -> str:
    if user_id <= 0:
        return ""
    repo = handler_repo(handler)
    if repo is None:
        return ""
    targets = [getattr(repo, "users", None), getattr(repo, "assistant", None), repo]
    for target in targets:
        if target is None:
            continue
        for name in ("user", "User"):
            fn = getattr(target, name, None)
            if callable(fn):
                user = await gh.await_maybe(fn(user_id))
                if user is not None:
                    return _trim(_get(user, "login_name", "loginName", "") or _get(user, "name", default=""))
    return ""


class AssistantRunViewMixin:
    async def assistant_run_owner(self, run: Any) -> str:
        execution = _get(run, "execution_context", "executionContext", None)
        uid = int(_get(execution, "responsible_user_id", "responsibleUserID", 0) or 0) if execution is not None else 0
        return await _user_login(self, uid)

    async def assistant_run_result(self, op: str, body: Any) -> Any:
        if isinstance(body, (bytes, bytearray, str)):
            raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                return body
        else:
            data = body
            raw = gh.go_json_marshal(body).encode("utf-8") if not isinstance(body, str) else body.encode("utf-8")
        if op == "runs_get":
            try:
                from hhcortex.domain.models import Run

                run = Run.from_wire(data) if isinstance(data, dict) else data
            except Exception:
                return body
            if _get(run, "id", default="") == "":
                return body
            owner = await self.assistant_run_owner(run)
            try:
                out = gh.go_json_marshal(assistant_run_detail(run, owner)).encode("utf-8")
                return out
            except Exception:
                return body
        if op in ("runs_list", "issues_runs_list"):
            if not isinstance(data, list):
                return body
            try:
                from hhcortex.domain.models import Run

                runs = [Run.from_wire(item) if isinstance(item, dict) else item for item in data]
            except Exception:
                return body
            if not runs:
                return body
            runs.sort(key=lambda run: _sort_time(_get(run, "updated_at", "updatedAt", None)), reverse=True)
            shown = runs[:ASSISTANT_RUN_LIST_LIMIT]
            items: list[dict[str, Any]] = []
            for run in shown:
                owner = await self.assistant_run_owner(run)
                items.append(assistant_run_brief(run, owner))
            payload = {
                "total": len(runs),
                "shown": len(items),
                "runs": items,
                "note": _RUN_LIST_NOTE,
            }
            return gh.go_json_marshal(payload).encode("utf-8")
        return body


def _sort_time(value: Any) -> float:
    if isinstance(value, datetime):
        return value.timestamp() if value.tzinfo is not None else value.replace(tzinfo=None).timestamp()
    parsed = _parse_time(value)
    if isinstance(parsed, datetime):
        return parsed.timestamp() if parsed.tzinfo is not None else parsed.timestamp()
    return 0.0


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
    """No standalone HTTP routes are owned by this helper module."""


__all__ = [
    "ASSISTANT_RUN_BRIEF_TAIL",
    "ASSISTANT_RUN_ERROR_LIMIT",
    "ASSISTANT_RUN_LIST_LIMIT",
    "ASSISTANT_RUN_OUTPUT_TAIL",
    "WORKSPACE_PREPARATION_STAGES",
    "AssistantRunViewMixin",
    "assistant_credential_problem",
    "assistant_gate_view",
    "assistant_run_brief",
    "assistant_run_detail",
    "assistant_run_node_definition",
    "assistant_run_node_order",
    "assistant_run_problems",
    "tail_runes",
    "workspace_preparation_problems",
]