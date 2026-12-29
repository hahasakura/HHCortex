"""Workspace preview service tool."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

WORKSPACE_PREVIEW_SERVICE_TOOL_NAME = "workbench_preview_service"
WORKSPACE_PREVIEW_SERVICE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

WORKSPACE_PREVIEW_SERVICE_INPUT_SCHEMA = (
    '{"type":"object","properties":{"operation":{"type":"string","enum":["start","status","stop"]},'
    '"name":{"type":"string","pattern":"^[a-z0-9][a-z0-9-]{0,63}$"},'
    '"command":{"type":"string","description":"仅 start 使用。相对于工作区根目录执行的前台启动命令，例如 cd frontend && npm run dev"}},'
    '"required":["operation","name"],"additionalProperties":false}'
)

WORKSPACE_PREVIEW_SERVICE_DESCRIPTION = (
    "管理 Docker 工作区内跨回合运行的开发服务。用 start 和前台命令分别启动前端和后端，同名服务运行中时复用。"
    "用 status 查询进程状态，用 stop 停止。重启或更换命令时先 stop 再 start。"
    "用浏览器工具验证端口可访问后把 localhost 地址发给用户。"
)


@dataclass
class AgentToolDescriptor:
    name: str = ""
    description: str = ""
    input_schema: Any = None
    kind: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "kind": self.kind,
        }


def workspace_preview_service_descriptor() -> AgentToolDescriptor:
    return AgentToolDescriptor(
        name=WORKSPACE_PREVIEW_SERVICE_TOOL_NAME,
        description=WORKSPACE_PREVIEW_SERVICE_DESCRIPTION,
        input_schema=WORKSPACE_PREVIEW_SERVICE_INPUT_SCHEMA,
        kind="workspace",
    )


def validate_workspace_preview_request(operation: str, name: str, command: str) -> None:
    if not WORKSPACE_PREVIEW_SERVICE_NAME.match(name or ""):
        raise ValueError("服务名必须为 1 到 64 个小写字母、数字或连字符，并以字母或数字开头")
    if operation == "start":
        if not (command or "").strip() or len((command or "").encode("utf-8")) > 16 << 10 or "\x00" in (command or ""):
            raise ValueError("启动预览需要有效的前台命令（最多 16 KiB）")
    elif operation in ("status", "stop"):
        if (command or "") != "":
            raise ValueError("只有 start 可以指定启动命令")
    else:
        raise ValueError("预览服务操作必须为 start、status 或 stop")


def _redact_agent_tool_result(text: str, user: Any) -> str:
    try:
        from . import assistant_secret_stream as secret_stream

        fn = getattr(secret_stream, "redact_agent_tool_result", None)
        if callable(fn):
            return str(fn(text, user))
    except Exception:
        pass
    return text


def _native_external_write(payload: bytes) -> tuple[str, bool]:
    try:
        from hhcortex import runtime

        fn = getattr(runtime, "native_external_write", None) or getattr(runtime, "NativeExternalWrite", None)
        if callable(fn):
            result = fn(payload)
            if isinstance(result, tuple) and len(result) == 2:
                return str(result[0]), bool(result[1])
            return "", bool(result)
    except Exception:
        pass
    return "", False


def _run_is_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_workspace

        return bool(run_is_workspace(run))
    except Exception:
        return bool(getattr(run, "kind", "") == "workspace" or getattr(run, "kind", "") == "conversation_workspace")


def _sop_stopped(run: Any) -> bool:
    from .assistant_workspace_sop_notice import sop_stopped

    return sop_stopped(run)


def _runtime_mode(session: Any) -> str:
    return str(getattr(session, "runtime_mode", None) or getattr(session, "RuntimeMode", "") or "")


async def call_workspace_preview_service(
    gateway: Any,
    ctx: Any,
    session: Any,
    run: Any,
    args: dict[str, Any],
) -> str:
    active_fn = getattr(gateway, "native_tool_turn_active", None)
    if active_fn is None:
        active_fn = getattr(gateway, "nativeToolTurnActive", None)
    active = bool(await _maybe(active_fn(ctx, session))) if callable(active_fn) else True
    if _runtime_mode(session) != "workspace" or not active:
        try:
            from .agent_tool_catalog import ERR_AGENT_TOOL_FORBIDDEN

            raise RuntimeError(ERR_AGENT_TOOL_FORBIDDEN)
        except ImportError:
            raise RuntimeError("该工具不在当前场景的允许列表中") from None
    if not _run_is_workspace(run) and not _sop_stopped(run):
        raise ValueError("LOOP 正在执行，请先暂停后接管工作区")
    for key, value in args.items():
        if key not in ("operation", "name", "command"):
            raise ValueError("预览服务只接受 operation、name 和 command")
        if not isinstance(value, str):
            raise ValueError(f"预览服务参数 {key} 必须是字符串")
    operation = args.get("operation", "")
    name = args.get("name", "")
    command = args.get("command", "")
    validate_workspace_preview_request(operation, name, command)
    if operation == "start":
        payload: dict[str, Any] = {"operation": operation, "name": name}
        if command:
            payload["command"] = command
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        label, external = _native_external_write(raw)
        if external:
            raise ValueError(f"预览工具仅用于启动开发服务，{label} 请使用支持审批的工作区原生命令")
    engine = getattr(gateway, "engine", None)
    req = _preview_request(operation, name, command)
    try:
        method = None
        if engine is not None:
            method = getattr(engine, "workspace_preview_service", None) or getattr(
                engine, "WorkspacePreviewService", None
            )
        if not callable(method):
            raise RuntimeError("runtime.WorkspacePreviewService is not available in this build")
        state = await _maybe(method(ctx, run, req))
    except Exception as err:
        raise ValueError(_redact_agent_tool_result(str(err), getattr(session, "user", None))) from err
    wire = state.to_wire() if hasattr(state, "to_wire") else state
    return json.dumps(wire, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


async def _maybe(value: Any) -> Any:
    try:
        from . import gin_helpers as gh

        return await gh.await_maybe(value)
    except Exception:
        import inspect

        if inspect.isawaitable(value):
            return await value
        return value


def _preview_request(operation: str, name: str, command: str) -> Any:
    try:
        from hhcortex.domain.models import WorkspacePreviewServiceRequest

        req = WorkspacePreviewServiceRequest(operation=operation, name=name, command=command)
        return req
    except Exception:
        from types import SimpleNamespace

        return SimpleNamespace(operation=operation, name=name, command=command)


class AssistantWorkspacePreviewServiceMixin:
    """Workspace preview service helpers attached to AssistantHandlers."""

    async def call_workspace_preview_service(self, ctx: Any, session: Any, run: Any, args: dict[str, Any]) -> str:
        return await call_workspace_preview_service(self, ctx, session, run, args)


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "WORKSPACE_PREVIEW_SERVICE_DESCRIPTION",
    "WORKSPACE_PREVIEW_SERVICE_INPUT_SCHEMA",
    "WORKSPACE_PREVIEW_SERVICE_NAME",
    "WORKSPACE_PREVIEW_SERVICE_TOOL_NAME",
    "AgentToolDescriptor",
    "AssistantWorkspacePreviewServiceMixin",
    "call_workspace_preview_service",
    "register_routes",
    "validate_workspace_preview_request",
    "workspace_preview_service_descriptor",
]