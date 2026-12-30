"""Native assistant approvals and input redaction."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from . import gin_helpers as gh

NATIVE_REVIEW_BUDGET_SECONDS = 315.0
NATIVE_REVIEW_POLL_SECONDS = 10.0
NATIVE_APPROVAL_WAIT_SECONDS = 540.0
NATIVE_APPROVAL_REDACTED = "[redacted]"

SECRET_FIELD_SUFFIXES = (
    "token",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "apikey",
    "accesskey",
    "secretkey",
    "privatekey",
    "credential",
    "credentials",
    "authorization",
    "cookie",
    "sessionid",
)
_SECRET_VALUE_PATTERNS = [
    re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)"),
]


@dataclass
class NativeToolApprovalResult:
    allow: bool = False
    pending: bool = False
    reason: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"allow": self.allow}
        if self.pending:
            out["pending"] = True
        if self.reason:
            out["reason"] = self.reason
        return out


def secret_field_name(key: str) -> bool:
    normalized = "".join(ch.lower() for ch in (key or "") if ch not in ("-", "_", ".", " "))
    if normalized == "":
        return False
    return any(normalized.endswith(suffix) for suffix in SECRET_FIELD_SUFFIXES)


def redact_secret_values(text: str) -> str:
    out = text
    for pattern in _SECRET_VALUE_PATTERNS:
        out = pattern.sub(NATIVE_APPROVAL_REDACTED, out)
    return out


def _mask_user_secrets(text: str, user: Any) -> str:
    if user is None:
        return text
    secrets: list[str] = []
    for field in (
        "code_buddy_api_key",
        "codex_api_key",
        "claude_code_api_key",
        "git_token",
        "gongfeng_refresh_token",
    ):
        value = getattr(user, field, "") or ""
        if value:
            secrets.append(str(value))
    credentials = getattr(user, "agent_cli_credentials", None) or {}
    if isinstance(credentials, dict):
        for credential in credentials.values():
            value = getattr(credential, "api_key", "") or ""
            if value:
                secrets.append(str(value))
    out = text
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            out = out.replace(secret, NATIVE_APPROVAL_REDACTED)
    return out


def redact_agent_tool_result(text: str, user: Any) -> str:
    out = _mask_user_secrets((text or "").strip(), user)
    try:
        from .agent_tool_catalog import redact_authorization_values

        return redact_authorization_values(out)
    except Exception:
        return out


def redact_json_strings(value: Any, user: Any, path: str = "", hidden: list[str] | None = None) -> Any:
    hidden = hidden if hidden is not None else []
    if isinstance(value, str):
        return redact_secret_values(redact_agent_tool_result(value, user))
    if isinstance(value, list):
        for index, item in enumerate(value):
            value[index] = redact_json_strings(item, user, f"{path}[{index}]", hidden)
        return value
    if isinstance(value, dict):
        for key in list(value.keys()):
            child = value[key]
            field = f"{path}.{key}" if path else str(key)
            if isinstance(child, (dict, list)):
                value[key] = redact_json_strings(child, user, field, hidden)
            elif secret_field_name(str(key)) and child is not None and child != "":
                value[key] = NATIVE_APPROVAL_REDACTED
                hidden.append(field)
            else:
                value[key] = redact_json_strings(child, user, field, hidden)
    return value


def _decode_input(raw: Any) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _encode_input(value: Any) -> Any:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def redact_native_approval_input_fields(raw: Any, user: Any) -> tuple[Any, list[str]]:
    try:
        value = _decode_input(raw)
    except Exception:
        return NATIVE_APPROVAL_REDACTED, []
    fields: list[str] = []
    try:
        out = redact_json_strings(value, user, "", fields)
        encoded = _encode_input(out)
    except Exception:
        return NATIVE_APPROVAL_REDACTED, []
    fields.sort()
    return encoded, fields


def redact_native_approval_input(raw: Any, user: Any) -> Any:
    out, _ = redact_native_approval_input_fields(raw, user)
    return out


def native_approval_phase(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def native_review_refusal(review: Any) -> str:
    outcome = getattr(review, "outcome", "") or (review.get("outcome", "") if isinstance(review, dict) else "")
    rationale = getattr(review, "rationale", "") if not isinstance(review, dict) else review.get("rationale", "")
    reason = str(rationale or "").strip()
    if outcome not in ("allow", "deny"):
        if reason and "手动确认" not in reason:
            return (
                "帮我批准：自动审查暂不可用（" + reason + "），已拒绝本次外部写入，操作未执行；"
                "告诉用户需要执行什么，不要换一种方式重试"
            )
        return (
            "帮我批准：自动审查暂不可用，已拒绝本次外部写入，操作未执行；"
            "告诉用户需要执行什么，不要换一种方式重试"
        )
    if reason == "":
        reason = "审查未通过"
    return (
        "帮我批准：审查拒绝了本次外部写入（" + reason + "），操作未执行；"
        "不要换一种方式重试，先告诉用户原因"
    )


def native_tool_phase_active(ctx: Any, session: Any) -> bool:
    if getattr(session, "native_phase_closed", False) or getattr(session, "closed", False):
        return False
    try:
        from .agent_tool_session import _ctx_err

        if _ctx_err(ctx):
            return False
    except Exception:
        pass
    requested = getattr(session, "requested_mode", None)
    if callable(requested):
        try:
            if requested():
                return False
        except Exception:
            pass
    return True


async def _repo_value(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    from .assistant_preferences import repo_call

    return await repo_call(handler, names, *args, default=default)


async def _user_from(handler: Any, request: Any) -> Any:
    from .assistant_preferences import current_user

    return await current_user(handler, request)


async def _project_allowed(handler: Any, request: Any, project_id: str, user_id: int) -> bool:
    if project_id == "":
        return True
    from .assistant_preferences import _project_allowed as allowed

    try:
        return bool(await allowed(handler, request, project_id, user_id))
    except Exception:
        return False


async def conversation_scope(
    handler: Any,
    request: Any,
    session_id: str,
    run_id: str = "",
    project_id: str = "",
    user_id: int = 0,
) -> tuple[int, bool]:
    shared = await _repo_value(handler, ("shared_assistant_session", "SharedAssistantSession"), session_id)
    if isinstance(shared, tuple):
        shared = shared[0] if len(shared) >= 2 and shared[0] is not None and shared[1] else None
    if shared is not None:
        run = await _repo_value(handler, ("run_state", "RunState"), getattr(shared, "run_id", ""))
        run_project = ""
        if run is not None:
            execution = getattr(run, "execution_context", None)
            run_project = getattr(execution, "project_id", "") if execution is not None else ""
        if (
            not getattr(shared, "project_id", "")
            or run is None
            or run_project != getattr(shared, "project_id", "")
            or not await _project_allowed(handler, request, getattr(shared, "project_id", ""), user_id)
        ):
            raise PermissionError("无权访问共享 LOOP 会话")
        if (run_id and run_id != getattr(shared, "run_id", "")) or (
            project_id and project_id != getattr(shared, "project_id", "")
        ):
            raise PermissionError("会话与 LOOP 运行不匹配")
        return int(getattr(shared, "user_id", 0) or 0), True
    if run_id:
        raise PermissionError("请从任务运行打开共享 LOOP 会话")
    project_session = await _repo_value(
        handler, ("project_assistant_session", "ProjectAssistantSession"), session_id
    )
    if project_session is not None:
        if not await _project_allowed(
            handler, request, getattr(project_session, "project_id", ""), user_id
        ):
            raise PermissionError("你不是该项目的成员，只能查看这个会话；加入项目后才能继续聊")
        return int(getattr(project_session, "user_id", 0) or 0), True
    return int(user_id), False


async def read_generation(handler: Any, owner: int, session_id: str) -> Any:
    value = await _repo_value(
        handler, ("peek_assistant_generation", "PeekAssistantGeneration"), owner, session_id
    )
    if isinstance(value, tuple):
        return value[0] if value else None
    return value


async def _native_gateway_tool(
    handler: Any, ctx: Any, session: Any, name: str, input_data: Any
) -> bool:
    prefixes = (
        "mcp__agentflow_session__",
        "agentflow_session_",
    )
    for prefix in prefixes:
        if name.startswith(prefix) and len(name) > len(prefix):
            return True
    if name.startswith("MCP:"):
        checker = getattr(handler, "lookup_agent_tool", None)
        if callable(checker):
            try:
                return bool(checker(session, name[len("MCP:") :]))
            except Exception:
                return False
        try:
            from .agent_tool_catalog import build_catalog, lookup_agent_tool

            tool_name = name[len("MCP:") :]
            catalog = await build_catalog(handler, ctx, session)
            _tool, found = lookup_agent_tool(catalog, tool_name)
            return bool(found)
        except Exception:
            return False
    try:
        args = _decode_input(input_data) if isinstance(input_data, (str, bytes, bytearray)) else input_data
    except Exception:
        return False
    if not isinstance(args, dict):
        return False

    def field(name: str) -> str:
        for key, value in args.items():
            if str(key).lower() == name.lower():
                return str(value or "")
        return ""

    server = field("namespace") or field("server") or ""
    if field("server") and field("server") != server:
        return False
    tool_name = field("ToolName")
    if name == "call_mcp_tool":
        return field("ServerName") == "agentflow_session" and bool(tool_name)
    if name in ("CallMcpTool", "CallDynamicTool"):
        return server == "agentflow_session" and bool(tool_name)
    if name in ("GetMcpTools", "GetDynamicTools"):
        return server == "agentflow_session"
    return False


async def approve_native_tool(handler: Any, ctx: Any, session: Any, raw: Any) -> NativeToolApprovalResult:
    def deny(reason: str) -> NativeToolApprovalResult:
        return NativeToolApprovalResult(allow=False, reason=reason)

    raw_text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    if len(raw_text.encode("utf-8")) > 256 * 1024:
        return deny("原生工具审批参数无效")
    try:
        action = _decode_input(raw_text)
    except Exception:
        return deny("原生工具审批参数无效")
    if not isinstance(action, dict) or not str(action.get("name", "")).strip() or len(str(action.get("id", ""))) > 128:
        return deny("原生工具审批参数无效")
    if not await native_tool_turn_active(handler, ctx, session):
        return deny("会话正在停止或交接，请结束本阶段")
    action_name = str(action.get("name", "")).strip()
    action_input = action.get("input")
    if action.get("subagent"):
        try:
            from .assistant_subagents import SUBAGENT_BLOCKED_TOOLS

            if action_name in SUBAGENT_BLOCKED_TOOLS:
                return deny("这个工具只能由 Main Bot 调用，请将所需操作汇报给 Main Bot")
        except Exception:
            pass
    if await _native_gateway_tool(handler, ctx, session, action_name, action_input):
        return NativeToolApprovalResult(allow=True)
    if action_name.lower() in {
        "skill",
        "read",
        "read_file",
        "readfile",
        "glob",
        "grep",
        "list",
        "ls",
        "list_directory",
        "list_resources",
        "view_image",
        "readmediafile",
        "todowrite",
        "todo_read",
        "todoread",
    }:
        return NativeToolApprovalResult(allow=True)
    try:
        from hhcortex.domain import models as domain_models

        workspace_mode = domain_models.AssistantModeWorkspace
    except Exception:
        workspace_mode = "workspace"
    if getattr(session, "runtime_mode", "") != workspace_mode:
        return deny("平台模式禁用原生命令和写入工具，请先打开工作区")
    from .assistant_native_external import native_external_write

    label, external = native_external_write(action_input)
    if not external:
        return NativeToolApprovalResult(allow=True)
    try:
        compact = json.dumps(
            _decode_input(action_input), ensure_ascii=False, separators=(",", ":")
        )
        action_input = compact
    except Exception:
        return deny("原生工具审批参数无效")
    generation = ""
    scope_fn = getattr(session, "control_scope_generation", None)
    if callable(scope_fn):
        try:
            generation = str(scope_fn() or "")
        except Exception:
            generation = ""
    token = str(getattr(session, "token", "") or "")
    phase = native_approval_phase(token)
    action_id = str(action.get("id", "") or "")
    approval_id = native_approval_phase(token + "/" + action_id)
    repo = getattr(handler, "repo", None) or getattr(handler, "store", None)
    owner = int(getattr(session, "chat_owner_id", 0) or 0)
    session_id = str(getattr(session, "chat_session_id", "") or "")
    user_id = int(getattr(session, "user_id", 0) or 0)
    if repo is not None and action_id:
        old = await _repo_value(handler, ("native_approval", "NativeApproval"), owner, session_id, approval_id)
        if old is not None:
            if (
                getattr(old, "generation_id", "") != generation
                or getattr(old, "actor_id", 0) != user_id
                or getattr(old, "tool", "") != action_name
                or getattr(old, "input_digest", "") != native_approval_phase(action_input)
            ):
                return deny("审批调用标识已被其他操作使用")
            decision = getattr(old, "decision", "")
            if decision == "allow":
                return NativeToolApprovalResult(allow=True)
            if decision == "deny":
                return deny("用户拒绝了本次外部写入，不要换一种方式重试；先问用户怎么处理")
            created = getattr(old, "created_at", None)
            if created is not None:
                import datetime as dt

                now = dt.datetime.now(dt.UTC)
                if created.tzinfo is None:
                    created = created.replace(tzinfo=dt.UTC)
                if (now - created).total_seconds() > NATIVE_APPROVAL_WAIT_SECONDS:
                    await _repo_value(
                        handler,
                        ("decide_native_approval", "DecideNativeApproval"),
                        owner,
                        getattr(old, "actor_id", 0),
                        session_id,
                        getattr(old, "id", ""),
                        "deny",
                    )
                    return deny("等待用户批准超时，操作未执行；告诉用户需要批准什么，等用户回复后再试")
            return NativeToolApprovalResult(pending=True)
    exec_mode = getattr(session, "exec_mode", None)
    if getattr(exec_mode, "auto_write", False) and not getattr(exec_mode, "review_writes", False):
        return NativeToolApprovalResult(allow=True)
    if getattr(exec_mode, "review_writes", False):
        if action_id == "":
            return deny("缺少审批调用标识")
        from .assistant_approval_review import (
            ASSISTANT_APPROVAL_SOURCE_NATIVE_COMMAND,
            review_assistant_action,
            with_approval_action_source,
            with_assistant_approval_reviewer,
        )

        reviewer = getattr(session, "approval_reviewer", None)
        run_id = session.workspace_run() if hasattr(session, "workspace_run") else ""

        def review_action(review_ctx: Any) -> Any:
            args = {"tool": action_name, "input": action_input, "runId": run_id}
            local_ctx = with_approval_action_source(
                with_assistant_approval_reviewer(review_ctx, reviewer),
                ASSISTANT_APPROVAL_SOURCE_NATIVE_COMMAND,
            )
            return review_assistant_action(
                local_ctx,
                "native_" + action_name,
                "工作区命令（" + label + "），会写入沙箱外的系统",
                args,
            )

        review, done, ok = await session.native_review(
            ctx,
            NATIVE_REVIEW_POLL_SECONDS,
            approval_id,
            native_approval_phase(action_input),
            review_action,
        )
        if not ok:
            return deny("审批调用标识已被其他操作使用")
        if not done:
            return NativeToolApprovalResult(pending=True)
        if review is not None and hasattr(review, "allows") and review.allows():
            if not await native_tool_turn_active(handler, ctx, session):
                return deny("本轮已结束，审批已失效")
            return NativeToolApprovalResult(
                allow=True, reason=str(getattr(review, "rationale", "") or "")
            )
        return deny(native_review_refusal(review))
    if repo is None or session_id == "" or owner == 0 or generation == "" or action_id == "":
        return deny("缺少审批上下文或调用标识")
    try:
        from hhcortex.domain.models import AssistantNativeApproval

        item = AssistantNativeApproval(
            id=approval_id,
            generation_id=generation,
            actor_id=user_id,
            tool=action_name,
            summary=label,
            input=action_input,
        )
        await _repo_value(
            handler, ("create_native_approval", "CreateNativeApproval"), owner, session_id, phase, item
        )
    except Exception:
        return deny("无法保存审批请求")
    if not await native_tool_turn_active(handler, ctx, session):
        await _repo_value(
            handler,
            ("release_native_approvals", "ReleaseNativeApprovals"),
            owner,
            session_id,
            generation,
            phase,
        )
        return deny("本阶段已结束，审批已失效")
    notify = getattr(session, "notify", None)
    if callable(notify):
        try:
            notify("native_approval", {"id": item.id})
        except Exception:
            pass
    return NativeToolApprovalResult(pending=True)


async def native_tool_turn_active(handler: Any, ctx: Any, session: Any) -> bool:
    if not native_tool_phase_active(ctx, session):
        return False
    generation = ""
    scope_fn = getattr(session, "control_scope_generation", None)
    if callable(scope_fn):
        try:
            generation = str(scope_fn() or "")
        except Exception:
            generation = ""
    if generation == "":
        return True
    repo = getattr(handler, "repo", None) or getattr(handler, "store", None)
    if repo is None:
        return False
    current = await read_generation(
        handler,
        int(getattr(session, "chat_owner_id", 0) or 0),
        str(getattr(session, "chat_session_id", "") or ""),
    )
    return (
        current is not None
        and getattr(current, "id", "") == generation
        and getattr(current, "status", "") == "running"
        and not getattr(current, "cancel_requested", False)
    )


async def approve_knowledge_write(
    handler: Any, ctx: Any, session: Any, tool_name: str, raw_args: Any
) -> tuple[str, bool]:
    if session is None:
        return "缺少会话上下文，已拒绝知识库写入操作", False
    exec_mode = getattr(session, "exec_mode", None)
    if getattr(exec_mode, "auto_write", False) and not getattr(exec_mode, "review_writes", False):
        return "", True
    raw_text = raw_args.decode("utf-8", "replace") if isinstance(raw_args, (bytes, bytearray)) else str(raw_args or "")
    try:
        parsed = _decode_input(raw_text) if raw_text.strip() and raw_text.strip() != "null" else {}
        input_text = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        input_text = "{}"
    if getattr(exec_mode, "review_writes", False):
        return (
            "帮我批准：自动审查暂不可用，已拒绝本次外部写入，操作未执行；告诉用户需要执行什么，不要换一种方式重试",
            False,
        )
    generation = ""
    scope_fn = getattr(session, "control_scope_generation", None)
    if callable(scope_fn):
        try:
            generation = str(scope_fn() or "")
        except Exception:
            generation = ""
    repo = getattr(handler, "repo", None) or getattr(handler, "store", None)
    owner = int(getattr(session, "chat_owner_id", 0) or 0)
    session_id = str(getattr(session, "chat_session_id", "") or "")
    if repo is None or session_id == "" or owner == 0 or generation == "":
        return "当前操作可能写入外部知识库，但缺少交互审批上下文，已拒绝执行；请先向用户确认后再试", False
    import time

    phase = native_approval_phase(str(getattr(session, "token", "") or ""))
    call_id = f"kbw-{time.time_ns()}"
    approval_id = native_approval_phase(str(getattr(session, "token", "") or "") + "/" + call_id)
    try:
        from hhcortex.domain.models import AssistantNativeApproval

        item = AssistantNativeApproval(
            id=approval_id,
            generation_id=generation,
            actor_id=int(getattr(session, "user_id", 0) or 0),
            tool=tool_name,
            summary="知识库写入操作：" + tool_name,
            input=input_text,
        )
        await _repo_value(handler, ("create_native_approval", "CreateNativeApproval"), owner, session_id, phase, item)
    except Exception:
        return "无法创建知识库写入审批请求，操作未执行", False
    if not await native_tool_turn_active(handler, ctx, session):
        await _repo_value(
            handler, ("release_native_approvals", "ReleaseNativeApprovals"), owner, session_id, generation, phase
        )
        return "本轮已结束，知识库写入审批已失效", False
    notify = getattr(session, "notify", None)
    if callable(notify):
        try:
            notify("native_approval", {"id": item.id})
        except Exception:
            pass
    import asyncio
    import time as time_module

    deadline = time_module.monotonic() + NATIVE_APPROVAL_WAIT_SECONDS
    while True:
        if ctx is not None and getattr(ctx, "cancelled", False):
            await _repo_value(
                handler,
                ("decide_native_approval", "DecideNativeApproval"),
                owner,
                int(getattr(session, "user_id", 0) or 0),
                session_id,
                item.id,
                "deny",
            )
            return "会话已取消，知识库写入操作未执行", False
        if time_module.monotonic() >= deadline:
            await _repo_value(
                handler,
                ("decide_native_approval", "DecideNativeApproval"),
                owner,
                int(getattr(session, "user_id", 0) or 0),
                session_id,
                item.id,
                "deny",
            )
            return "等待用户批准知识库写入超时，操作未执行；请告知用户需要确认的内容", False
        if not await native_tool_turn_active(handler, ctx, session):
            await _repo_value(
                handler,
                ("decide_native_approval", "DecideNativeApproval"),
                owner,
                int(getattr(session, "user_id", 0) or 0),
                session_id,
                item.id,
                "deny",
            )
            return "本轮已结束，知识库写入操作未执行", False
        cur = await _repo_value(handler, ("native_approval", "NativeApproval"), owner, session_id, item.id)
        if cur is None:
            return "审批记录已失效，知识库写入操作未执行", False
        decision = getattr(cur, "decision", "")
        if decision == "allow":
            return "", True
        if decision == "deny":
            return "用户拒绝了本次知识库写入操作，不要换一种方式重试；请先询问用户如何处理", False
        await asyncio.sleep(0.25)


class AssistantNativeApprovalMixin:
    """Native approval endpoints attached to AssistantHandlers."""

    async def native_approvals(self, request: Any) -> Any:
        user = await _user_from(self, request)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "请先登录"}, 401)
        user_id = int(getattr(user, "id", 0) or 0)
        session_id = str((request.path_params or {}).get("id") or "")
        try:
            owner, _shared = await conversation_scope(self, request, session_id, "", "", user_id)
        except PermissionError as exc:
            return gh.json_response({"error": str(exc)}, 403)
        method = (getattr(request, "method", "GET") or "GET").upper()
        if method == "GET":
            stored = await _repo_value(self, ("user", "User"), user_id)
            if isinstance(stored, tuple):
                stored = stored[0] if stored else None
            items = await _repo_value(
                self, ("pending_native_approvals", "PendingNativeApprovals"), owner, session_id, default=[]
            )
            items = [item for item in (items or []) if int(getattr(item, "actor_id", 0) or 0) == user_id]
            wires: list[dict[str, Any]] = []
            for item in items:
                item.input = redact_native_approval_input(getattr(item, "input", None), stored)
                wires.append(item.to_wire() if hasattr(item, "to_wire") else item)
            return gh.json_response(wires, 200)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        data = body if isinstance(body, dict) else {}
        decision = str(data.get("decision", "") or "")
        approval_id = str((request.path_params or {}).get("approvalId") or "")
        item = await _repo_value(self, ("native_approval", "NativeApproval"), owner, session_id, approval_id)
        if item is None:
            return gh.json_response({"error": "审批不存在"}, 404)
        generation_id = getattr(item, "generation_id", "") or ""
        if generation_id:
            generation = await read_generation(self, owner, session_id)
            if (
                generation is None
                or getattr(generation, "id", "") != generation_id
                or getattr(generation, "status", "") != "running"
                or getattr(generation, "cancel_requested", False)
            ):
                return gh.json_response({"error": "本轮已结束，审批已失效"}, 409)
        try:
            await _repo_value(
                self,
                ("decide_native_approval", "DecideNativeApproval"),
                owner,
                user_id,
                session_id,
                getattr(item, "id", approval_id),
                decision,
            )
        except ValueError as exc:
            return gh.json_response({"error": str(exc)}, 409)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        return gh.json_response({"decision": decision}, 200)

    nativeApprovals = native_approvals


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method

    def _handler(self) -> Any:
        handler = self.server.handlers.get("assistant")
        if handler is None:
            handler = _StandaloneAssistantHandlers(self.server)
            self.server.handlers["assistant"] = handler
            self.server.assistant = handler
        return handler

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class _StandaloneAssistantHandlers(AssistantNativeApprovalMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)


def register_routes(server: Any) -> None:
    server.add_route(
        "GET", "/api/assistant/sessions/:id/native-approvals", _RouteProxy(server, "native_approvals")
    )
    server.add_route(
        "POST",
        "/api/assistant/sessions/:id/native-approvals/:approvalId",
        _RouteProxy(server, "native_approvals"),
    )


__all__ = [
    "NATIVE_APPROVAL_WAIT_SECONDS",
    "NATIVE_REVIEW_BUDGET_SECONDS",
    "NATIVE_REVIEW_POLL_SECONDS",
    "AssistantNativeApprovalMixin",
    "NativeToolApprovalResult",
    "approve_knowledge_write",
    "approve_native_tool",
    "conversation_scope",
    "native_approval_phase",
    "native_review_refusal",
    "native_tool_phase_active",
    "native_tool_turn_active",
    "read_generation",
    "redact_json_strings",
    "redact_native_approval_input",
    "redact_native_approval_input_fields",
    "redact_secret_values",
    "register_routes",
    "secret_field_name",
]