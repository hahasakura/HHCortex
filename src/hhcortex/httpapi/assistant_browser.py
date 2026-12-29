"""Main Bot browser tools."""

from __future__ import annotations

import base64
import dataclasses
import json
from typing import Any
from urllib.parse import urlsplit

from . import gin_helpers as gh

MAIN_BOT_BROWSER_PREFIX = "workbench_browser_"
ERR_MAIN_BOT_BROWSER_NO_WORKSPACE = (
    "本对话还没有工作区，浏览器没有可运行的执行机：先调用 workbench_workspace_open 打开一个工作区，"
    "再用 workbench_browser_navigate 打开页面"
)
ERR_AGENT_TOOL_FORBIDDEN = "该工具不在当前场景的允许列表中"
ERR_AGENT_TOOL_UNKNOWN = "unknown tool"


class AgentToolError(RuntimeError):
    def __init__(self, message: str = ERR_AGENT_TOOL_FORBIDDEN) -> None:
        super().__init__(message)


errAgentToolForbidden = AgentToolError(ERR_AGENT_TOOL_FORBIDDEN)
errAgentToolUnknown = AgentToolError(ERR_AGENT_TOOL_UNKNOWN)


@dataclasses.dataclass
class _BrowserToolDescriptor:
    name: str
    description: str
    input_schema: bytes
    kind: str = "browser"


_BROWSER_DESCRIPTORS = [
    (
        "navigate",
        "在当前会话/任务的 Agent 浏览器里打开网址（不是网址时按关键词搜索），或执行 back/forward/reload。浏览器未启动时自动启动，和文件工作区跑在同一台执行机上；普通对话需先用 workbench_workspace_open 打开工作区。返回加载后的页面快照。",
        '{"type":"object","properties":{"url":{"type":"string"},"action":{"type":"string","enum":["back","forward","reload"]}},"additionalProperties":false}',
    ),
    (
        "snapshot",
        "读取当前页面：URL、标题、标签页、可见文本，以及带 ref（如 e12）的可交互元素。点击、输入前先获取快照。",
        '{"type":"object","properties":{},"additionalProperties":false}',
    ),
    (
        "click",
        "用真实鼠标点击快照中的元素。返回点击后的新快照（ref 会刷新）。",
        '{"type":"object","properties":{"ref":{"type":"string"}},"required":["ref"],"additionalProperties":false}',
    ),
    (
        "type",
        "清空并在快照中的输入元素里输入文本；submit=true 时随后按回车。返回新快照。",
        '{"type":"object","properties":{"ref":{"type":"string"},"text":{"type":"string"},"submit":{"type":"boolean"}},"required":["ref","text"],"additionalProperties":false}',
    ),
    (
        "press",
        "在当前焦点按键：Enter、Tab、Escape、Backspace、Delete、Space、ArrowUp/Down/Left/Right、PageUp、PageDown、Home、End。返回新快照。",
        '{"type":"object","properties":{"key":{"type":"string"}},"required":["key"],"additionalProperties":false}',
    ),
    (
        "screenshot",
        "截取当前标签页画面（图像），用于确认布局、样式或快照无法表达的内容。截图会自动附在本轮回复里给用户看（显示在正文下方，每轮保留最近 4 张）。用户还能在对话侧栏「浏览器」页签实时查看和操作这个浏览器：回复里写出页面地址（file:///workspace/… 或 http://localhost:端口/…），用户点击即在该页签打开；工作区文件和 http://localhost:端口 的开发服务器都由平台转发、在用户自己的浏览器里原生渲染（可在新窗口打开；开发服务器暂不支持热更新，改动后让用户刷新）。",
        '{"type":"object","properties":{},"additionalProperties":false}',
    ),
    (
        "tabs",
        "管理标签页：list 列出，switch 切换到 tabId，new 新建，close 关闭 tabId（缺省当前页）。",
        '{"type":"object","properties":{"action":{"type":"string","enum":["list","switch","new","close"]},"tabId":{"type":"string"}},"required":["action"],"additionalProperties":false}',
    ),
]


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


def _main_bot_workspace_tools(session: Any) -> list[Any]:
    try:
        from .assistant_workspace import main_bot_workspace_tools

        return list(main_bot_workspace_tools(session) or [])
    except Exception:
        return []


def main_bot_browser_run(session: Any) -> str:
    if len(main_bot_browser_tools(session)) == 0:
        raise AgentToolError(ERR_AGENT_TOOL_FORBIDDEN)
    getter = getattr(session, "workspace_run", None) or getattr(session, "workspaceRun", None)
    if callable(getter):
        run_id = getter()
    else:
        run_id = _get(session, "run_id", "RunID", default="") or _get(
            session, "workspace_run_id", "workspaceRunID", default=""
        )
    run_id = str(run_id or "").strip()
    if run_id == "":
        raise RuntimeError(ERR_MAIN_BOT_BROWSER_NO_WORKSPACE)
    return run_id


mainBotBrowserRun = main_bot_browser_run


def main_bot_browser_tools(session: Any) -> list[Any]:
    if len(_main_bot_workspace_tools(session)) == 0:
        return []
    descriptor_cls: Any = _BrowserToolDescriptor
    try:
        from .assistant_workspace_preview_service import AgentToolDescriptor

        descriptor_cls = AgentToolDescriptor
    except Exception:
        pass
    out: list[Any] = []
    for name, description, schema in _BROWSER_DESCRIPTORS:
        full_name = MAIN_BOT_BROWSER_PREFIX + name
        try:
            out.append(
                descriptor_cls(
                    name=full_name,
                    description=description,
                    input_schema=schema.encode("utf-8"),
                    kind="browser",
                ),
            )
        except TypeError:
            out.append({"name": full_name, "description": description, "inputSchema": schema, "kind": "browser"})
    return out


mainBotBrowserTools = main_bot_browser_tools


def reserved_example_address(raw: str) -> bool:
    address = (raw or "").strip()
    if address.startswith("//"):
        address = "https:" + address
    elif "://" not in address:
        first = address.split("/", 1)[0]
        if any(ch in first for ch in ("@", " ", "\t", "\r", "\n")):
            return False
        address = "https://" + address
    try:
        parsed = urlsplit(address)
    except Exception:
        return False
    if parsed.scheme not in ("https", "http"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    for suffix in ("example.com", "example.net", "example.org", "example", "invalid"):
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


reservedExampleAddress = reserved_example_address


def main_bot_browser_request(name: str, args: dict[str, Any]) -> Any:
    from hhcortex.domain.models import BrowserRequest

    def text(key: str) -> str:
        value = args.get(key)
        return value.strip() if isinstance(value, str) else ""

    req = BrowserRequest(ensure=True)
    action_name = name.removeprefix(MAIN_BOT_BROWSER_PREFIX)
    if action_name == "navigate":
        req.with_snapshot = True
        action = text("action")
        if action in ("back", "forward", "reload"):
            req.operation = action
        elif action == "":
            req.url = text("url")
            if req.url == "":
                raise ValueError("url 或 action 必须提供一个")
            if reserved_example_address(req.url):
                raise ValueError("这个链接使用保留的示例域名，请提供实际地址")
            req.operation = "navigate"
        else:
            raise ValueError(f"不支持的 action {gh.go_quote(action)}")
    elif action_name in ("snapshot", "screenshot"):
        req.operation = action_name
    elif action_name == "click":
        req.operation, req.ref = "click", text("ref")
    elif action_name == "type":
        value = args.get("text")
        if not isinstance(value, str):
            raise ValueError("text 必须是字符串")
        submit = args.get("submit")
        req.operation, req.ref, req.text, req.submit = "type", text("ref"), value, bool(submit)
    elif action_name == "press":
        req.operation, req.key = "press", text("key")
    elif action_name == "tabs":
        action = text("action")
        if action == "list":
            req.operation = "status"
        elif action == "switch":
            req.target_id = text("tabId")
            if req.target_id == "":
                raise ValueError("switch 需要 tabId")
            req.operation, req.with_snapshot = "activate", True
        elif action == "new":
            req.operation = "newTab"
        elif action == "close":
            req.operation, req.target_id = "closeTab", text("tabId")
        else:
            raise ValueError("action 必须是 list、switch、new 或 close")
    else:
        raise AgentToolError(ERR_AGENT_TOOL_UNKNOWN)
    return req


mainBotBrowserRequest = main_bot_browser_request


def format_browser_state(state: Any, action_err: str) -> str:
    out: list[str] = []
    if action_err:
        out.append("操作失败：" + action_err + "\n\n")
    out.append(
        "URL: "
        + str(_get(state, "url", "URL", default="") or "")
        + "\n标题: "
        + str(_get(state, "title", "Title", default="") or "")
        + "\n"
    )
    tabs = list(_get(state, "tabs", "Tabs", default=[]) or [])
    if len(tabs) > 1:
        out.append("\n标签页：\n")
        for tab in tabs:
            active = bool(_get(tab, "active", "Active", default=False))
            mark = "* " if active else "  "
            tab_id = str(_get(tab, "id", "ID", default="") or "")
            title = str(_get(tab, "title", "Title", default="") or "")
            url = str(_get(tab, "url", "URL", default="") or "")
            out.append(f"{mark}{tab_id} {gh.go_quote(title)} {url}\n")
    snap = _get(state, "snapshot", "Snapshot", default=None)
    if snap is None:
        return "".join(out)
    elements = list(_get(snap, "elements", "Elements", default=[]) or [])
    if elements:
        out.append("\n可交互元素：\n")
        for element in elements:
            ref = str(_get(element, "ref", "Ref", default="") or "")
            role = str(_get(element, "role", "Role", default="") or "")
            name = str(_get(element, "name", "Name", default="") or "")
            line = f"[{ref}] {role} {gh.go_quote(name)}"
            value = _get(element, "value", "Value", default="")
            if value:
                line += f" value={gh.go_quote(str(value))}"
            if bool(_get(element, "checked", "Checked", default=False)):
                line += " checked"
            if bool(_get(element, "disabled", "Disabled", default=False)):
                line += " disabled"
            out.append(line + "\n")
    out.append("\n页面文本：\n" + str(_get(snap, "text", "Text", default="") or "") + "\n")
    if bool(_get(snap, "truncated", "Truncated", default=False)):
        out.append("…（页面文本已截断，可滚动或点击后重新获取快照）\n")
    return "".join(out)


formatBrowserState = format_browser_state


def _mcp_text_result(text: str, is_error: bool) -> dict[str, Any]:
    try:
        from .knowledge_proxy import mcp_tool_text_result

        return mcp_tool_text_result(text, is_error)
    except Exception:
        if not text.endswith("\n"):
            text += "\n"
        return {"content": [{"text": text, "type": "text"}], "isError": bool(is_error)}


def _content_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    return "application/octet-stream"


async def _run_state(handler: Any, run_id: str) -> Any:
    store = _get(handler, "repo", default=None) or _get(handler, "store", default=None)
    if store is None:
        return None
    runs = getattr(store, "runs", None) or store
    for name in ("run_state", "run", "get_run"):
        fn = getattr(runs, name, None)
        if callable(fn):
            try:
                found = await gh.await_maybe(fn(run_id))
            except Exception:
                return None
            if isinstance(found, tuple):
                return found[1] if len(found) > 1 and found[0] else None
            return found
    return None


async def call_main_bot_browser(
    handler: Any,
    ctx: Any,
    session: Any,
    name: str,
    args: dict[str, Any],
) -> tuple[dict[str, Any] | None, BaseException | None]:
    from .assistant_workspace import (
        _gateway_invoke_local,
        _lock_operation,
        _with_main_bot_workspace,
        _with_request_user,
        main_bot_workspace_lease,
    )

    release_turn = _lock_operation(session)
    try:
        try:
            run_id = main_bot_browser_run(session)
        except AgentToolError as exc:
            return None, exc
        except RuntimeError as exc:
            if str(exc) == ERR_MAIN_BOT_BROWSER_NO_WORKSPACE:
                return _mcp_text_result(str(exc), True), None
            return None, exc
        run = await _run_state(handler, run_id)
        may_use = getattr(handler, "may_use_workspace", None) or getattr(
            handler, "mayUseWorkspace", None
        )
        allowed = await gh.await_maybe(may_use(session, run)) if callable(may_use) else True
        if run is None or not allowed:
            return None, AgentToolError(ERR_AGENT_TOOL_FORBIDDEN)
        try:
            req = main_bot_browser_request(name, args)
        except Exception as exc:
            return _mcp_text_result(str(exc), True), None
        lease = getattr(handler, "main_bot_workspace_lease", None) or getattr(
            handler, "mainBotWorkspaceLease", None
        ) or (lambda c, s, r: main_bot_workspace_lease(handler, c, s, r))
        try:
            leased = await gh.await_maybe(lease(ctx, session, run_id))
        except Exception as exc:
            return _mcp_text_result(str(exc), True), None
        if not isinstance(leased, tuple) or len(leased) < 4:
            ctx2, _, release_lease, lease_err = ctx, None, None, RuntimeError("工作区租约不可用")
        else:
            ctx2, _, release_lease, lease_err = leased[0], leased[1], leased[2], leased[3]
        if lease_err is not None:
            return _mcp_text_result(str(lease_err), True), None
        ctx = ctx2
        try:
            user = _get(session, "user", "User", default=None)
            if callable(release_lease):
                pass
            ctx = _with_request_user(ctx, user)
            ctx = _with_main_bot_workspace(ctx, run_id)
            try:
                from hhcortex.application import Operation
                from hhcortex.mcpserver.server import ToolInput

                op = Operation(method="POST", path="/api/runs/{id}/browser")
                tool_input = ToolInput(path={"id": run_id}, body=req)
                result = await _gateway_invoke_local(handler, ctx, session, op, tool_input, user)
            except Exception as exc:
                return _mcp_text_result(str(exc), True), None
            from hhcortex.domain.models import BrowserState

            from .agent_tool_catalog import redact_agent_tool_result

            status = int(_get(result, "status", default=0) or 0)
            raw_body = _get(result, "body", default=b"")
            if isinstance(raw_body, (bytes, bytearray)):
                body_text = bytes(raw_body).decode("utf-8", errors="replace")
            else:
                body_text = str(raw_body or "")
            action_err = ""
            state: Any = BrowserState()
            if status == 409:
                try:
                    conflict = json.loads(body_text) if body_text.strip() else {}
                except ValueError:
                    conflict = {}
                if isinstance(conflict, dict):
                    action_err = str(conflict.get("error") or "")
                    raw_state = conflict.get("state")
                    try:
                        state = BrowserState.from_wire(raw_state) if raw_state is not None else BrowserState()
                    except Exception:
                        state = BrowserState()
            elif status < 200 or status >= 300:
                return _mcp_text_result(body_text.strip(), True), None
            else:
                try:
                    state = BrowserState.from_wire(json.loads(body_text))
                except Exception as exc:
                    return None, RuntimeError(str(exc))
            if not bool(_get(state, "available", "Available", default=False)):
                reason = str(_get(state, "reason", "Reason", default="") or "")
                if reason == "":
                    reason = "Agent 浏览器不可用"
                return _mcp_text_result(reason, True), None
            summary = redact_agent_tool_result(format_browser_state(state, action_err), user)
            frame = str(_get(state, "frame", "Frame", default="") or "")
            operation = str(_get(req, "operation", "Operation", default="") or "")
            if operation == "screenshot" and frame != "" and action_err == "":
                try:
                    data = base64.b64decode(frame, validate=True)
                except Exception:
                    data = b""
                if data and len(data) <= 8 << 20:
                    mime_type = _content_type(data)
                    if mime_type.startswith("image/"):
                        adder = getattr(session, "add_reply_screenshot", None) or getattr(
                            session, "addReplyScreenshot", None
                        )
                        if callable(adder):
                            await gh.await_maybe(adder(mime_type, data))
                        summary += "\n\n这张截图会自动附在本轮回复里（正文下方），用户能直接看到。"
                return {
                    "content": [
                        {"type": "text", "text": summary},
                        {"type": "image", "mimeType": "image/jpeg", "data": frame},
                    ]
                }, None
            return _mcp_text_result(summary, action_err != ""), None
        finally:
            if callable(release_lease):
                try:
                    await gh.await_maybe(release_lease())
                except Exception:
                    pass
    finally:
        if callable(release_turn):
            release_turn()


callMainBotBrowser = call_main_bot_browser


class AssistantBrowserMixin:
    """Main Bot browser helpers attached to gateway/assistant handlers."""

    browser_tools = staticmethod(main_bot_browser_tools)
    browser_request = staticmethod(main_bot_browser_request)
    call_browser = call_main_bot_browser

    async def callMainBotBrowser(
        self, ctx: Any, session: Any, name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, BaseException | None]:
        return await call_main_bot_browser(self, ctx, session, name, args)

    async def call_main_bot_browser(
        self, ctx: Any, session: Any, name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, BaseException | None]:
        return await call_main_bot_browser(self, ctx, session, name, args)


def register_routes(server: Any) -> None:
    """Browser tool module owns no HTTP routes."""


__all__ = [
    "ERR_AGENT_TOOL_FORBIDDEN",
    "ERR_AGENT_TOOL_UNKNOWN",
    "ERR_MAIN_BOT_BROWSER_NO_WORKSPACE",
    "MAIN_BOT_BROWSER_PREFIX",
    "AgentToolError",
    "AssistantBrowserMixin",
    "call_main_bot_browser",
    "format_browser_state",
    "main_bot_browser_request",
    "main_bot_browser_run",
    "main_bot_browser_tools",
    "register_routes",
    "reserved_example_address",
]
