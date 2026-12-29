"""External MCP write approval wait."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from typing import Any

NATIVE_APPROVAL_WAIT_SECONDS = 540.0
MCP_APPROVAL_POLL_SECONDS = 0.5

ERR_MCP_APPROVAL_EXPIRED_MESSAGE = "本次外部 MCP 调用已结束，审批已失效，操作未执行"


class MCPApprovalExpiredError(RuntimeError):
    def __init__(self, message: str = ERR_MCP_APPROVAL_EXPIRED_MESSAGE) -> None:
        super().__init__(message)


errMCPApprovalExpired = MCPApprovalExpiredError()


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
            return getattr(obj, name)
    return default


def _native_tool_phase_active(session: Any, ctx: Any) -> bool:
    active = _get(session, "native_tool_phase_active", "nativeToolPhaseActive", default=None)
    if callable(active):
        try:
            return bool(active(ctx))
        except Exception:
            return False
    return bool(active)


def _phase(session: Any) -> str:
    try:
        from .assistant_native_approval import native_approval_phase

        return native_approval_phase(str(_get(session, "token", "Token", default="") or ""))
    except Exception:
        return ""


def _generation_id(session: Any) -> str:
    scope = _get(session, "control_scope", "controlScope", default=None)
    if scope is not None:
        value = str(_get(scope, "generation_id", "GenerationID", default="") or "")
        if value:
            return value
    ctx = _get(session, "ctx", "context", default=None)
    if ctx is not None:
        try:
            from .run_control import assistant_control_scope_from

            scope = assistant_control_scope_from(ctx)
            return str(_get(scope, "generation_id", "GenerationID", default="") or "")
        except Exception:
            pass
    return str(_get(session, "generation_id", "GenerationID", default="") or "")


def _repo_supports(handler: Any) -> Any:
    repo = _get(handler, "repo", "store", default=None)
    if repo is None:
        return None
    for name in ("create_native_approval", "CreateNativeApproval"):
        if callable(getattr(repo, name, None)):
            return repo
    return None


async def _maybe(value: Any) -> Any:
    try:
        from . import gin_helpers as gh

        return await gh.await_maybe(value)
    except Exception:
        return value


async def wait_for_mcp_write_approval(
    handler: Any,
    ctx: Any,
    session: Any,
    name: str,
    call: Any,
) -> None:
    """Block until the user approves or denies an external MCP write."""
    legacy = _get(ctx, "legacy_runner_tool_request", default=None)
    if legacy is not None:
        raise RuntimeError("请先升级执行机器的 Runner，再使用外部 MCP 人工审批")
    repo = _get(handler, "repo", "store", default=None)
    if _get(handler, "deps", default=None) is None and repo is None:
        raise RuntimeError("外部 MCP 写入需要有效的会话审批上下文")
    if session is None or _get(session, "ctx", "context", default=None) is None:
        raise RuntimeError("外部 MCP 写入需要有效的会话审批上下文")
    chat_session_id = str(_get(session, "chat_session_id", "ChatSessionID", default="") or "")
    chat_owner_id = int(_get(session, "chat_owner_id", "ChatOwnerID", default=0) or 0)
    if chat_session_id == "" or chat_owner_id == 0:
        raise RuntimeError("外部 MCP 写入需要有效的会话审批上下文")
    generation = _generation_id(session)
    if generation == "" or not _native_tool_phase_active(session, ctx):
        raise MCPApprovalExpiredError()
    server_name = str(_get(call, "server", "Server", default="") or "")
    lookup = getattr(handler, "lookup_server", "lookupServer", None)
    if callable(lookup):
        try:
            found = lookup(session, server_name)
            if isinstance(found, tuple):
                found = found[1] if len(found) > 1 and isinstance(found[0], bool) else found[0]
            if not found:
                raise RuntimeError("当前会话没有可调用的外部 MCP 服务")
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("当前会话没有可调用的外部 MCP 服务") from None
    try:
        from .agent_tool_session import new_agent_tool_session_token

        approval_id = new_agent_tool_session_token()
    except Exception as exc:
        raise RuntimeError(f"无法创建外部 MCP 审批标识: {exc}") from exc
    try:
        raw_input = json.dumps(call, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    except Exception as exc:
        raise RuntimeError(f"外部 MCP 审批参数无效: {exc}") from exc
    phase = _phase(session)
    from .assistant_native_approval import redact_agent_tool_result, redact_native_approval_input_fields

    shown, hidden_fields = redact_native_approval_input_fields(raw_input, _get(session, "user", "User", default=None))
    server_label = server_name
    try:
        from .assistant_mcp import mcp_server_name

        server_label = mcp_server_name(handler, session, server_name)
    except Exception:
        pass
    summary = server_label + " · " + name
    if hidden_fields:
        joined = "、".join(str(item) for item in hidden_fields)
        if len(joined) > 120:
            joined = joined[:120]
        summary += f"（{len(hidden_fields)} 个字段已隐藏：{joined}）"
    from hhcortex.domain.models import AssistantNativeApproval

    item = AssistantNativeApproval(
        id=approval_id,
        generation_id=generation,
        actor_id=int(_get(session, "user_id", "UserID", default=0) or 0),
        tool=name,
        summary=redact_agent_tool_result(summary, _get(session, "user", "User", default=None)),
        input=shown,
    )
    if repo is not None:
        create = getattr(repo, "create_native_approval", None) or getattr(repo, "CreateNativeApproval", None)
        if callable(create):
            try:
                await _maybe(create(chat_owner_id, chat_session_id, phase, item))
            except Exception as exc:
                raise RuntimeError(f"无法保存外部 MCP 审批请求: {exc}") from exc
    deadline = time.monotonic() + NATIVE_APPROVAL_WAIT_SECONDS
    try:
        while True:
            if time.monotonic() > deadline:
                raise RuntimeError("等待批准超时，外部 MCP 操作未执行")
            if not _native_tool_phase_active(session, ctx):
                raise MCPApprovalExpiredError()
            current = None
            if repo is not None:
                getter = getattr(repo, "native_approval", None) or getattr(repo, "NativeApproval", None)
                if callable(getter):
                    try:
                        found = await _maybe(getter(chat_owner_id, chat_session_id, approval_id))
                    except Exception:
                        found = None
                    if isinstance(found, tuple):
                        current = found[0] if found and found[0] else None
                    else:
                        current = found
            if current is None or str(_get(current, "generation_id", "GenerationID", default="") or "") != generation:
                raise MCPApprovalExpiredError()
            decision = str(_get(current, "decision", "Decision", default="") or "")
            if decision == "allow":
                if not _native_tool_phase_active(session, ctx):
                    raise MCPApprovalExpiredError()
                return
            if decision == "deny":
                raise RuntimeError(f"用户拒绝了本次外部 MCP 写入 {name}，操作未执行。不要换一种方式重试。")
            await asyncio.sleep(MCP_APPROVAL_POLL_SECONDS)
    finally:
        if repo is not None:
            release = getattr(repo, "release_native_approval", None) or getattr(repo, "ReleaseNativeApproval", None)
            if callable(release):
                try:
                    await _maybe(release(chat_owner_id, chat_session_id, generation, phase, approval_id))
                except Exception:
                    pass


waitForMCPWriteApproval = wait_for_mcp_write_approval


class AssistantMCPApprovalMixin:
    """MCP write approval helpers attached to gateway/assistant handlers."""

    wait_for_mcp_write_approval = wait_for_mcp_write_approval

    async def waitForMCPWriteApproval(self, ctx: Any, session: Any, name: str, call: Any) -> None:
        return await wait_for_mcp_write_approval(self, ctx, session, name, call)


def register_routes(server: Any) -> None:
    """MCP approval module owns no HTTP routes."""


_ASSISTANT_NATIVE_APPROVAL_FIELDS = dataclasses.asdict

__all__ = [
    "ERR_MCP_APPROVAL_EXPIRED_MESSAGE",
    "NATIVE_APPROVAL_WAIT_SECONDS",
    "AssistantMCPApprovalMixin",
    "MCPApprovalExpiredError",
    "errMCPApprovalExpired",
    "register_routes",
    "wait_for_mcp_write_approval",
]