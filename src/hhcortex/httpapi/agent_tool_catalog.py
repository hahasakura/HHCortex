"""Agent tool catalog, allowlists and result redaction."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from hhcortex.httpapi import gin_helpers as gh

logger = logging.getLogger("hhcortex.httpapi.agent_tool")

AGENT_TOOL_CATALOG_TTL = 60.0
AGENT_TOOL_SESSION_MCP_NAME = "agentflow_session"
agentToolCatalogTTL = AGENT_TOOL_CATALOG_TTL
agentToolSessionMCPName = AGENT_TOOL_SESSION_MCP_NAME

ERR_AGENT_TOOL_INVALID_SESSION = "invalid agent tool session"
ERR_AGENT_TOOL_TERMINAL_COMMITTED = "终态已提交，本轮不能再次调用"
ERR_AGENT_TOOL_UNKNOWN = "unknown tool"
ERR_AGENT_TOOL_FORBIDDEN = "该工具不在当前场景的允许列表中"
errAgentToolInvalidSession = ERR_AGENT_TOOL_INVALID_SESSION
errAgentToolTerminalCommitted = ERR_AGENT_TOOL_TERMINAL_COMMITTED
errAgentToolUnknown = ERR_AGENT_TOOL_UNKNOWN
errAgentToolForbidden = ERR_AGENT_TOOL_FORBIDDEN

_RISKY_TOOL_RE = re.compile(
    r"(_delete|_publish|_dispatch|_start|_cancel|_reject|_run|_restore|_pass|_retry|_pause|_resume|_reopen)$"
)

_AGENTFLOW_NOISY = frozenset(
    {
        "health_get",
        "capabilities_get",
        "openapi_get",
        "bootstrap_get",
        "observability_spec_get",
        "analytics_get",
        "workflow_metrics_get",
        "issues_chat_clarify_stream",
        "runs_logs_download",
        "issues_chat_clarify",
        "issues_chat_clarify_cancel",
        "clarification_chat",
        "clarification_cancel",
    }
)

_TAPD_CLARIFY_ALLOW = (
    "lookup_tapd_tool",
    "lookup_tool_param_schema",
    "tql_syntax_reference",
    "proxy_execute_tool",
    "stories_get",
    "stories_list",
    "bugs_get",
    "bugs_list",
    "tasks_get",
    "tasks_list",
    "comments_get",
    "comments_list",
)

_GONGFENG_CLARIFY_ALLOW = ("get_issue_detail", "get_issue_notes")
_GONGFENG_ASSISTANT_READS = (
    "get_commit_info",
    "get_commits_list",
    "get_project_detail",
    "get_repository_tree",
    "get_blob_content",
    "get_file_base64_content",
    "search_project_code",
    "search_project_issues",
    "search_merge_request",
    "get_merge_request_changes",
    "compare",
    "get_file_blame",
    "get_tag_list",
    "get_branch_list",
)
_AGENTFLOW_CLARIFY_ALLOW = ("issues_get", "issues_list", "repositories_get", "projects_get")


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


def _set(obj: Any, value: Any, *names: str) -> None:
    if isinstance(obj, dict):
        obj[names[0]] = value
        return
    for name in names:
        if hasattr(obj, name):
            try:
                setattr(obj, name, value)
                return
            except Exception:
                return
    try:
        setattr(obj, names[-1], value)
    except Exception:
        return


def _mode_name(mode: Any) -> str:
    return str(getattr(mode, "value", mode) or "")


def _schema_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return gh.go_json_marshal(value)


def schema_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value).decode("utf-8", errors="replace")
    elif isinstance(value, str):
        raw = value
    else:
        return value
    text = raw.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return raw


def _schema_bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    if value is None:
        return b""
    return gh.go_json_marshal(value).encode("utf-8")


@dataclass
class AgentToolDescriptor:
    name: str = ""
    description: str = ""
    input_schema: Any = b""
    output_schema: Any = b""
    annotations: Any = b""
    kind: str = ""
    server_id: str = ""
    upstream_name: str = ""
    terminal: bool = False

    @property
    def Name(self) -> str:
        return self.name

    @property
    def Description(self) -> str:
        return self.description

    @property
    def InputSchema(self) -> Any:
        return self.input_schema

    @property
    def OutputSchema(self) -> Any:
        return self.output_schema

    @property
    def Annotations(self) -> Any:
        return self.annotations

    @property
    def Kind(self) -> str:
        return self.kind

    @property
    def ServerID(self) -> str:
        return self.server_id

    @property
    def UpstreamName(self) -> str:
        return self.upstream_name

    @property
    def Terminal(self) -> bool:
        return self.terminal

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": schema_value(default_tool_schema(self.input_schema)),
            "kind": self.kind,
        }
        if self.server_id:
            out["serverId"] = self.server_id
        if self.upstream_name:
            out["upstreamName"] = self.upstream_name
        if self.terminal:
            out["terminal"] = True
        return out

    def to_mcp_tool(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": schema_value(default_tool_schema(self.input_schema)),
        }
        if self.annotations:
            text = _schema_text(self.annotations).strip()
            if text and text != "null":
                parsed = schema_value(self.annotations)
                if parsed is not None:
                    out["annotations"] = parsed
        return out


agentToolDescriptor = AgentToolDescriptor


def normalize_descriptor(item: Any) -> AgentToolDescriptor:
    if isinstance(item, AgentToolDescriptor):
        return item
    if isinstance(item, dict):
        return AgentToolDescriptor(
            name=str(item.get("name") or ""),
            description=str(item.get("description") or ""),
            input_schema=item.get("inputSchema", item.get("input_schema", b"")),
            output_schema=item.get("outputSchema", item.get("output_schema", b"")),
            annotations=item.get("annotations", b""),
            kind=str(item.get("kind") or ""),
            server_id=str(item.get("serverId", item.get("server_id", "")) or ""),
            upstream_name=str(item.get("upstreamName", item.get("upstream_name", "")) or ""),
            terminal=bool(item.get("terminal", False)),
        )
    return AgentToolDescriptor(
        name=str(_get(item, "name", "Name", default="") or ""),
        description=str(_get(item, "description", "Description", default="") or ""),
        input_schema=_get(item, "input_schema", "InputSchema", default=b""),
        output_schema=_get(item, "output_schema", "OutputSchema", default=b""),
        annotations=_get(item, "annotations", "Annotations", default=b""),
        kind=str(_get(item, "kind", "Kind", default="") or ""),
        server_id=str(_get(item, "server_id", "ServerID", default="") or ""),
        upstream_name=str(_get(item, "upstream_name", "UpstreamName", default="") or ""),
        terminal=bool(_get(item, "terminal", "Terminal", default=False)),
    )


class AgentToolCatalogCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.items: dict[str, tuple[list[Any], float]] = {}

    def get(self, key: str) -> tuple[list[Any], bool]:
        with self._lock:
            item = self.items.get(key)
            if item is None or time.monotonic() > item[1]:
                return [], False
            return item[0], True

    def put(self, key: str, tools: list[Any]) -> None:
        with self._lock:
            self.items[key] = (list(tools), time.monotonic() + AGENT_TOOL_CATALOG_TTL)

    def clear(self) -> None:
        with self._lock:
            self.items = {}


agent_tool_upstream_cache = AgentToolCatalogCache()
agentToolUpstreamCache = agent_tool_upstream_cache


def reset_agent_tool_catalog_cache_for_test() -> None:
    global agent_tool_upstream_cache, agentToolUpstreamCache
    agent_tool_upstream_cache = AgentToolCatalogCache()
    agentToolUpstreamCache = agent_tool_upstream_cache


resetAgentToolCatalogCacheForTest = reset_agent_tool_catalog_cache_for_test


def namespace_agent_tool(kind: str, name: str) -> str:
    kind = (kind or "").strip()
    name = (name or "").strip()
    if kind == "":
        return name
    return kind + "__" + name


def sanitize_agent_tool_namespace(ident: str, name: str) -> str:
    raw = (ident or "").strip().lower()
    if raw == "":
        raw = (name or "").strip().lower()
    out_chars: list[str] = []
    for ch in raw:
        if "a" <= ch <= "z" or "0" <= ch <= "9":
            out_chars.append(ch)
        else:
            out_chars.append("_")
    out = "".join(out_chars).strip("_")
    while "__" in out:
        out = out.replace("__", "_")
    if out in ("", "tapd", "gongfeng", "agentflow"):
        return "mcp"
    return out


def strip_agent_tool_server_prefix(name: str) -> str:
    name = (name or "").strip()
    for prefix in ("mcp__" + AGENT_TOOL_SESSION_MCP_NAME + "__", AGENT_TOOL_SESSION_MCP_NAME + "__"):
        name = name.removeprefix(prefix)
    return name


def parse_namespaced_agent_tool(name: str) -> tuple[str, str, bool]:
    name = strip_agent_tool_server_prefix(name)
    if name == "":
        return "", "", False
    if "__" not in name:
        return "", name, False
    kind, tool = name.split("__", 1)
    if (kind or "").strip() == "" or (tool or "").strip() == "":
        return "", name, False
    return kind, tool, True


def assistant_public_operations() -> dict[str, Any]:
    try:
        from hhcortex.application.operations import public_operations

        return {op.name: op for op in public_operations()}
    except Exception:
        return {}


assistantPublicOperations = assistant_public_operations()


def _refresh_public_operations() -> dict[str, Any]:
    if assistantPublicOperations:
        return assistantPublicOperations
    return assistant_public_operations()


def assistant_risky_tool_name(tool: str) -> bool:
    tool = (tool or "").strip()
    if tool == "sync_start":
        return True
    return bool(_RISKY_TOOL_RE.search(tool))


assistantRiskyToolName = assistant_risky_tool_name


def agentflow_noisy_tool(name: str) -> bool:
    return name in _AGENTFLOW_NOISY


agentflowNoisyTool = agentflow_noisy_tool


def _public_operations_list() -> list[Any]:
    try:
        from hhcortex.application.operations import public_operations

        return list(public_operations())
    except Exception:
        return []


def agentflow_assistant_read_tool_names() -> list[str]:
    return [
        op.name
        for op in _public_operations_list()
        if op.read_only and not agentflow_noisy_tool(op.name)
    ]


def agentflow_assistant_write_tool_names(exec_mode: Any) -> list[str]:
    if not bool(_get(exec_mode, "auto_write", "AutoWrite", default=False)):
        return []
    names: list[str] = []
    confirm_dangerous = bool(_get(exec_mode, "confirm_dangerous", "ConfirmDangerous", default=False))
    for op in _public_operations_list():
        if op.read_only or agentflow_noisy_tool(op.name):
            continue
        if confirm_dangerous and assistant_risky_tool_name(op.name):
            continue
        names.append(op.name)
    return names


def assistant_platform_tool_allowed(exec_mode: Any, name: str) -> bool:
    op = _refresh_public_operations().get(name)
    if op is None or agentflow_noisy_tool(name):
        return False
    if op.read_only:
        return True
    if not bool(_get(exec_mode, "auto_write", "AutoWrite", default=False)):
        return False
    return not bool(_get(exec_mode, "confirm_dangerous", "ConfirmDangerous", default=False)) or not assistant_risky_tool_name(name)


assistantPlatformToolAllowed = assistant_platform_tool_allowed


def agentflow_scheduled_tool_names() -> list[str]:
    return [op.name for op in _public_operations_list() if not agentflow_noisy_tool(op.name)]


def agent_tool_allows_assistant_reads(mode: Any) -> bool:
    mode_name = _mode_name(mode)
    return mode_name in ("assistant", "scheduled")


def agent_tool_kind_allowlist_names(mode: Any, kind: str) -> list[str]:
    mode_name = _mode_name(mode)
    if mode_name == "scheduled" and kind != "agentflow":
        return []
    if kind == "tapd":
        return list(_TAPD_CLARIFY_ALLOW)
    if kind == "gongfeng":
        names = list(_GONGFENG_CLARIFY_ALLOW)
        if agent_tool_allows_assistant_reads(mode):
            names.extend(_GONGFENG_ASSISTANT_READS)
        return names
    if kind == "agentflow":
        if mode_name == "clarify":
            return list(_AGENTFLOW_CLARIFY_ALLOW)
        if mode_name == "assistant":
            return agentflow_assistant_read_tool_names()
        if mode_name == "scheduled":
            return agentflow_scheduled_tool_names()
        return []
    return []


def agent_tool_kind_allowlist(mode: Any, kind: str) -> dict[str, bool]:
    return {name: True for name in agent_tool_kind_allowlist_names(mode, kind)}


def agent_tool_name_allowed(mode: Any, kind: str, tool: str) -> bool:
    mode_name = _mode_name(mode)
    tool = (tool or "").strip()
    if mode_name == "report":
        return False
    if tool == "":
        return False
    if mode_name in ("scheduled", "assistant") and kind != "agentflow":
        return True
    allowed = agent_tool_kind_allowlist(mode, kind)
    if allowed:
        return bool(allowed.get(tool))
    if kind == "other":
        from hhcortex.httpapi.clarify_mcp import clarify_mcp_write_name

        return not clarify_mcp_write_name(tool)
    return False


def tapd_inner_tool_allowed(mode: Any, name: str) -> bool:
    from hhcortex.httpapi.clarify_mcp import clarify_mcp_write_name, normalize_clarify_tapd_tool

    name = normalize_clarify_tapd_tool((name or "").strip())
    if name == "" or name == "proxy_execute_tool":
        return False
    mode_name = _mode_name(mode)
    if mode_name in ("scheduled", "assistant"):
        return True
    if not agent_tool_name_allowed(mode, "tapd", name):
        return False
    return not clarify_mcp_write_name(name)


agentToolNameAllowed = agent_tool_name_allowed
tapdInnerToolAllowed = tapd_inner_tool_allowed


def default_tool_schema(raw: Any) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        if len(data) == 0 or data.decode("utf-8", errors="replace").strip() == "null":
            return b'{"type":"object"}'
        return data
    if isinstance(raw, str):
        text = raw.strip()
        if text == "" or text == "null":
            return b'{"type":"object"}'
        return raw
    if raw is None:
        return b'{"type":"object"}'
    return _schema_bytes(raw)


def platform_tool_input_schema(op: Any) -> dict[str, Any]:
    try:
        from hhcortex.mcpserver import schema as mcp_schema

        return mcp_schema.tool_input_schema(op)
    except Exception:
        return {"type": "object"}


def _go_map_marshal(value: Any) -> str:
    def sort_value(item: Any) -> Any:
        if isinstance(item, dict):
            return {str(key): sort_value(item[key]) for key in sorted(item.keys(), key=str)}
        if isinstance(item, (list, tuple)):
            return [sort_value(entry) for entry in item]
        return item

    return gh.go_json_marshal(sort_value(value))


def _platform_schema_bytes(op: Any) -> bytes:
    return _go_map_marshal(platform_tool_input_schema(op)).encode("utf-8")


def lookup_agent_tool(catalog: list[AgentToolDescriptor], name: str) -> tuple[AgentToolDescriptor | None, bool]:
    name = strip_agent_tool_server_prefix(name)
    for item in catalog:
        if item.name == name:
            return item, True
    return None, False


lookupAgentTool = lookup_agent_tool


def redact_authorization_values(text: str) -> str:
    if not text:
        return text
    out: list[str] = []
    lower = text.lower()
    start = 0
    while True:
        idx = lower.find("authorization", start)
        if idx < 0:
            out.append(text[start:])
            break
        out.append(text[start:idx])
        rest = text[idx:]
        colon = -1
        for i, ch in enumerate(rest):
            if ch in ":=":
                colon = i
                break
        if colon < 0 or colon > 24:
            out.append("authorization")
            start = idx + len("authorization")
            continue
        out.append(rest[: colon + 1])
        cursor = colon + 1
        while cursor < len(rest) and rest[cursor] in (' ', '"', "'"):
            out.append(rest[cursor])
            cursor += 1
        out.append("[redacted]")
        while cursor < len(rest) and rest[cursor] not in ('"', "'", ",", "}", "\n", "\r"):
            cursor += 1
        start = idx + cursor
        if start > len(text):
            break
    return "".join(out)


def redact_agent_tool_result(text: str, user: Any) -> str:
    try:
        from hhcortex.httpapi.assistant_native_approval import redact_agent_tool_result as _redact

        cleaned = str(_redact(text, user))
    except Exception:
        cleaned = (text or "").strip()
    return redact_authorization_values(cleaned)


redactAgentToolResult = redact_agent_tool_result
redactAuthorizationValues = redact_authorization_values


def publish_artifact_descriptor(session: Any, workspace: bool = False) -> AgentToolDescriptor:
    space = str(_get(session, "space_id", "SpaceID", default="") or "").strip() != ""
    props: dict[str, Any] = {"title": {"type": "string"}}
    parts: list[str] = []
    if workspace:
        props["path"] = {"type": "string", "description": "工作区里的文本文件，相对工作区根目录"}
        parts.append(
            "传 path 把工作区里的文本文件（HTML demo、Markdown/文本报告、JSON、CSV 等，单个不超过 1MB）附在本轮回复里："
            "HTML 在产物栏以沙箱方式可交互预览，其他文件可查看和下载。每轮最多 4 个；同名文件以最新内容为准，改完文件后重新发布即可。"
            "工作区地址只在工作区存活时能在侧栏「浏览器」页签打开，要让用户留存的文件就用它发布"
        )
    if space:
        props["kind"] = {
            "type": "string",
            "enum": ["doc", "prototype", "api", "diff", "report", "ppt", "browser", "file"],
        }
        props["format"] = {
            "type": "string",
            "enum": ["markdown", "html", "json", "text", "png", "jpeg", "gif", "webp"],
        }
        for key in ("body", "url", "summary", "imageBase64"):
            props[key] = {"type": "string"}
        parts.append(
            "不传 path 时把页面、PPT、图片或文档内容发布到当前会话侧边栏，用户看不到服务器磁盘路径：prototype+html 是可交互页面；"
            "ppt+markdown 用 --- 分页；图片传 imageBase64；browser 传 https url"
        )
    schema = _go_map_marshal(
        {"type": "object", "properties": props, "additionalProperties": False}
    ).encode("utf-8")
    return AgentToolDescriptor(
        name="workbench_publish_artifact",
        description="把产物交给用户。" + "。".join(parts) + "。",
        input_schema=schema,
        kind="workbench",
    )


publishArtifactDescriptor = publish_artifact_descriptor


def _workspace_open_descriptor_fallback() -> AgentToolDescriptor:
    try:
        from hhcortex.httpapi.assistant_workspace_open import workspace_open_descriptor

        return normalize_descriptor(workspace_open_descriptor())
    except Exception:
        return AgentToolDescriptor(name="workbench_workspace_open", kind="workspace")


async def workspace_open_descriptor_for(handler: Any, session: Any) -> AgentToolDescriptor:
    try:
        from hhcortex.httpapi.assistant_workspace_open import (
            AssistantWorkspaceOpenMixin,
        )

        class _Proxy(AssistantWorkspaceOpenMixin):
            def __init__(self, h: Any) -> None:
                self._handler = h

            def __getattr__(self, name: str) -> Any:
                return getattr(self._handler, name)

        result = _Proxy(handler).workspace_open_descriptor_for(session)
        result = await gh.await_maybe(result)
        return normalize_descriptor(result)
    except Exception:
        return _workspace_open_descriptor_fallback()


def _main_bot_browser_tools(session: Any) -> list[AgentToolDescriptor]:
    try:
        from hhcortex.httpapi.assistant_browser import main_bot_browser_tools

        return [normalize_descriptor(item) for item in (main_bot_browser_tools(session) or [])]
    except Exception:
        return []


def _main_bot_workspace_tools(session: Any) -> list[Any]:
    try:
        from hhcortex.httpapi.assistant_workspace import main_bot_workspace_tools

        return list(main_bot_workspace_tools(session) or [])
    except Exception:
        return []


def _clarify_source_tools() -> list[AgentToolDescriptor]:
    try:
        from hhcortex.httpapi.clarify_source import CLARIFY_SOURCE_TOOLS

        return [normalize_descriptor(item) for item in CLARIFY_SOURCE_TOOLS]
    except Exception:
        return []


def _sop_designer_read_tools() -> list[str]:
    try:
        from hhcortex.httpapi.assistant_sop_designer import SOP_DESIGNER_READ_TOOLS

        return list(SOP_DESIGNER_READ_TOOLS)
    except Exception:
        return []


async def _list_upstream_tools(handler: Any, ctx: Any, session: Any, server: Any) -> list[Any]:
    key = str(_get(server, "id", "ID", default="") or "").strip() + "|" + str(
        _get(server, "url", "URL", default="") or ""
    ).strip()
    # Read the current singleton each time: tests reset it.
    cache = agent_tool_upstream_cache
    tools, ok = cache.get(key)
    if ok:
        return tools
    caller = _get(session, "user", "User", default=None)
    scope = str(_get(server, "scope", "Scope", default="") or "")
    mode_name = _mode_name(_get(session, "mode", "Mode", default=""))
    if scope != "personal" and mode_name == "clarify" and handler is not None:
        try:
            from types import SimpleNamespace

            issue = SimpleNamespace(project_id=str(_get(session, "project_id", "ProjectID", default="") or ""))
            caller = await clarify_mcp_user(handler, issue, caller)
        except Exception:
            pass
    bound = server
    try:
        from hhcortex.httpapi.mcp_probe import bind_assistant_mcp_async

        store = _repo_of(handler)
        bound = await bind_assistant_mcp_async(store, server, caller)
    except Exception as exc:
        if exc.__class__.__name__ == "RuntimeError" and "未绑定" in str(exc):
            raise
        try:
            from hhcortex.httpapi.mcp_probe import bind_assistant_mcp

            bound = bind_assistant_mcp(_repo_of(handler), server, caller)
        except Exception:
            raise exc from None
    url = str(_get(bound, "url", "URL", default="") or "").strip()
    headers = _get(bound, "headers", "Headers", default=None)
    from hhcortex import mcpclient as _mcpclient

    client = _mcpclient.new_client(url, headers)
    if hasattr(client, "with_timeout"):
        client.with_timeout(20.0)
    tools = await client.list_tools_context(20.0)
    cache.put(key, list(tools))
    return list(tools)


def _repo_of(handler: Any) -> Any:
    if handler is None:
        return None
    repo = _get(handler, "repo", "store", default=None)
    if repo is not None:
        return repo
    deps = _get(handler, "deps", default=None)
    if deps is not None:
        return _get(deps, "repo", "store", default=None)
    return None


async def clarify_mcp_user(handler: Any, issue: Any, responsible: Any) -> Any:
    try:
        from hhcortex.httpapi.clarify_mcp import StreamClarifyMCPMixin

        class _Facade(StreamClarifyMCPMixin):
            def __init__(self, store: Any) -> None:
                self.store = store

        return await _Facade(_repo_of(handler)).clarify_mcp_user(issue, responsible)
    except Exception:
        return responsible


async def knowledge_reference_catalog(handler: Any, ctx: Any, session: Any) -> list[AgentToolDescriptor]:
    refs = list(_get(session, "knowledge_refs", "KnowledgeRefs", default=[]) or [])
    if not refs:
        return []
    exec_ = _executor_of(handler)
    if exec_ is None:
        return []
    try:
        from hhcortex.domain.constants import KnowledgeCallTimeout
        from hhcortex.httpapi.agent_tool_session import log_agent_tool_event
        from hhcortex.httpapi.knowledge_reference import knowledge_tool_description, knowledge_tool_namespace
    except Exception:
        KnowledgeCallTimeout = 15.0
        try:
            from hhcortex.httpapi.knowledge_reference import knowledge_tool_description, knowledge_tool_namespace
        except Exception:
            return []

    out: list[AgentToolDescriptor] = []
    started = time.monotonic()
    mode_name = _mode_name(_get(session, "mode", "Mode", default=""))
    user_id = int(_get(session, "user_id", "UserID", default=0) or 0)
    user = _get(session, "user", "User", default=None)
    for ref in refs:
        if time.monotonic() - started > float(KnowledgeCallTimeout):
            break
        try:
            conn, tools = await gh.await_maybe(exec_.reference_tools(ctx, user_id, ref))
        except Exception as exc:
            connector_id = str(_get(ref, "connector_id", "ConnectorID", default="") or "")
            log_agent_tool_event("knowledge-catalog-err", f"mode={mode_name}", f"connector={connector_id}", f"err={str(exc)[:160]}")
            _diagnostics_platform(session, "knowledge.unavailable", connector_id + "：" + str(exc), user)
            continue
        if not tools:
            connector_id = str(_get(ref, "connector_id", "ConnectorID", default="") or "")
            conn_type = str(_get(conn, "type", "Type", default="") or "")
            log_agent_tool_event("knowledge-catalog-empty", f"mode={mode_name}", f"connector={connector_id}", f"type={conn_type}")
            _diagnostics_platform(
                session,
                "knowledge.empty_tools",
                connector_id + "：未发现声明为只读（readOnlyHint）的工具",
                user,
            )
            continue
        connector_id = str(_get(ref, "connector_id", "ConnectorID", default="") or "")
        ns = knowledge_tool_namespace(connector_id)
        conn_name = str(_get(conn, "name", "Name", default="") or "")
        conn_type = str(_get(conn, "type", "Type", default="") or "")
        conn_id = str(_get(conn, "id", "ID", default="") or connector_id)
        for tool in tools:
            tool_name = str(_get(tool, "name", "Name", default="") or "")
            out.append(
                AgentToolDescriptor(
                    name=ns + "__" + tool_name,
                    kind="knowledge",
                    server_id=connector_id,
                    upstream_name=tool_name,
                    input_schema=default_tool_schema(_get(tool, "input_schema", "InputSchema", default=b"")),
                    output_schema=_get(tool, "output_schema", "OutputSchema", default=b""),
                    annotations=_get(tool, "annotations", "Annotations", default=b""),
                    description=knowledge_tool_description(
                        conn_name,
                        conn_type,
                        conn_id,
                        tool_name,
                        str(_get(tool, "description", "Description", default="") or ""),
                    ),
                )
            )
    return out


knowledgeReferenceCatalog = knowledge_reference_catalog


def _executor_of(handler: Any) -> Any:
    if handler is None:
        return None
    deps = _get(handler, "deps", default=None)
    for target in (deps, handler):
        if target is None:
            continue
        fn = _get(target, "executor", "Executor", default=None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                return None
    return None


def _diagnostics_platform(session: Any, kind: str, message: str, user: Any) -> None:
    diag_fn = _get(session, "diagnostics", default=None)
    if not callable(diag_fn):
        return
    try:
        diag = diag_fn()
        fn = _get(diag, "platform", "Platform", default=None)
        if callable(fn):
            fn(kind, message, user)
    except Exception:
        return


def sop_designer_catalog(session: Any) -> list[AgentToolDescriptor]:
    from hhcortex.httpapi.agent_tool_terminal import terminal_tool_descriptors

    with _session_lock(session):
        terminal_only = bool(_get(session, "terminal_only", "TerminalOnly", default=False))
        mode = _get(session, "mode", "Mode", default="")
        exec_mode = _get(session, "exec_mode", "ExecMode", default=None)
    if terminal_only:
        return terminal_tool_descriptors(mode, exec_mode)
    ops = _refresh_public_operations()
    out: list[AgentToolDescriptor] = []
    for name in _sop_designer_read_tools():
        op = ops.get(name)
        if op is None or not op.read_only:
            continue
        out.append(
            AgentToolDescriptor(
                name=namespace_agent_tool("agentflow", name),
                description=op.description + " (" + op.method + " " + op.path + ")",
                input_schema=_platform_schema_bytes(op),
                kind="agentflow",
                upstream_name=name,
            )
        )
    schema = b'{"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}'
    out.append(
        AgentToolDescriptor(
            name="workbench_tool_schema",
            description="读取平台工具的准确参数契约。提交 workflows_save 草稿前先读取它的 schema；不要猜字段或参数包装。",
            input_schema=schema,
            kind="workbench",
        )
    )
    out.extend(terminal_tool_descriptors(mode, exec_mode))
    return out


sopDesignerCatalog = sop_designer_catalog


def _session_lock(session: Any) -> Any:
    lock = _get(session, "lock", "_lock", default=None)
    if lock is not None and hasattr(lock, "__enter__"):
        return lock

    class _Null:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *args: object) -> bool:
            return False

    return _Null()


async def build_catalog(handler: Any, ctx: Any, session: Any) -> list[AgentToolDescriptor]:
    from hhcortex.httpapi.agent_tool_memory import memory_tool_descriptor, memory_tool_offered
    from hhcortex.httpapi.agent_tool_terminal import terminal_tool_descriptors

    mode = _get(session, "mode", "Mode", default="")
    mode_name = _mode_name(mode)
    exec_mode = _get(session, "exec_mode", "ExecMode", default=None)
    runtime_mode = str(_get(session, "runtime_mode", "RuntimeMode", default="") or "")

    if session is not None and runtime_mode == "workspace":
        try:
            from hhcortex.httpapi.assistant_workspace_mode import workspace_integration_catalog

            out = [normalize_descriptor(item) for item in (workspace_integration_catalog(session) or [])]
        except Exception:
            out = []
        out.extend(await knowledge_reference_catalog(handler, ctx, session))
        if await memory_tool_offered(handler, session):
            out.append(normalize_descriptor(memory_tool_descriptor()))
        for index, tool in enumerate(out):
            if tool.name == "workbench_workspace_open":
                out[index] = await workspace_open_descriptor_for(handler, session)
        selected = _get(session, "selected_mcp_ids", "SelectedMCPIDs", default={}) or {}
        for server in list(_get(session, "mcp_servers", "MCPServers", default=[]) or []):
            server_id = str(_get(server, "id", "ID", default="") or "")
            if not selected.get(server_id):
                continue
            if classify_server(server) == "agentflow":
                continue
            kind = classify_server(server)
            prefix = kind
            if kind == "other":
                prefix = sanitize_agent_tool_namespace(
                    server_id, str(_get(server, "name", "Name", default="") or "")
                )
            try:
                tools = await _list_upstream_tools(handler, ctx, session, server)
            except Exception:
                logger.warning("skip unavailable MCP server in workspace catalog: %s", server_id)
                continue
            for tool in tools:
                tool_name = str(_get(tool, "name", "Name", default="") or "")
                out.append(
                    AgentToolDescriptor(
                        name=namespace_agent_tool(prefix, tool_name),
                        description=str(_get(tool, "description", "Description", default="") or ""),
                        input_schema=default_tool_schema(_get(tool, "input_schema", "InputSchema", default=b"")),
                        output_schema=_get(tool, "output_schema", "OutputSchema", default=b""),
                        annotations=_get(tool, "annotations", "Annotations", default=b""),
                        kind=kind,
                        server_id=server_id,
                        upstream_name=tool_name,
                    )
                )
        return out
    if session is None:
        return []
    sop_fn = _get(session, "sop_designer", "sopDesigner", default=None)
    if callable(sop_fn) and sop_fn():
        result = sop_designer_catalog(session)
        return await gh.await_maybe(result)
    with _session_lock(session):
        terminal_only = bool(_get(session, "terminal_only", "TerminalOnly", default=False))
        if terminal_only or mode_name == "report":
            return terminal_tool_descriptors(mode, exec_mode)
        cached = _get(session, "catalog", "Catalog", default=None)
        if cached:
            return [normalize_descriptor(item) for item in cached]
        clarify_repos = list(_get(session, "clarify_repos", "ClarifyRepos", default=[]) or [])
    clarify_has_repos = len(clarify_repos) > 0

    out: list[AgentToolDescriptor] = []
    if mode_name == "clarify" and clarify_has_repos:
        out.extend(_clarify_source_tools())
    seen: set[str] = set()
    for server in list(_get(session, "mcp_servers", "MCPServers", default=[]) or []):
        kind = classify_server(server)
        prefix = kind
        if kind == "other":
            prefix = sanitize_agent_tool_namespace(
                str(_get(server, "id", "ID", default="") or ""),
                str(_get(server, "name", "Name", default="") or ""),
            )
        try:
            tools = await _list_upstream_tools(handler, ctx, session, server)
        except Exception as exc:
            server_name = str(_get(server, "name", "Name", default="") or "")
            try:
                from hhcortex.httpapi.agent_tool_session import log_agent_tool_event
            except Exception:
                log_agent_tool_event = None
            if log_agent_tool_event is not None:
                log_agent_tool_event(
                    "catalog-hide", f"mode={mode_name}", f"kind={kind}", f"err={str(exc)[:120]}"
                )
            _diagnostics_platform(
                session,
                "mcp.upstream_catalog_failed",
                "外部 MCP 服务 " + server_name + "（" + kind + "）拉取工具列表失败：" + str(exc),
                _get(session, "user", "User", default=None),
            )
            continue
        server_id = str(_get(server, "id", "ID", default="") or "")
        server_name = str(_get(server, "name", "Name", default="") or "")
        for tool in tools:
            tool_name = str(_get(tool, "name", "Name", default="") or "")
            if not agent_tool_name_allowed(mode, kind, tool_name):
                continue
            name = namespace_agent_tool(prefix, tool_name)
            if name in seen:
                continue
            seen.add(name)
            desc = str(_get(tool, "description", "Description", default="") or "").strip()
            if desc == "":
                desc = server_name + " " + tool_name
            out.append(
                AgentToolDescriptor(
                    name=name,
                    description=desc,
                    input_schema=default_tool_schema(_get(tool, "input_schema", "InputSchema", default=b"")),
                    output_schema=_get(tool, "output_schema", "OutputSchema", default=b""),
                    annotations=_get(tool, "annotations", "Annotations", default=b""),
                    kind=kind,
                    server_id=server_id,
                    upstream_name=tool_name,
                )
            )
    if mode_name in ("assistant", "clarify", "scheduled"):
        for name in agent_tool_kind_allowlist_names(mode, "agentflow"):
            if mode_name == "scheduled" and bool(_get(exec_mode, "defer_sop", "DeferSOP", default=False)):
                try:
                    from hhcortex.httpapi.assistant_write import assistant_deferred_sop_tool
                except Exception:
                    assistant_deferred_sop_tool = None
                if assistant_deferred_sop_tool is not None and assistant_deferred_sop_tool(name):
                    continue
            ns = namespace_agent_tool("agentflow", name)
            if ns in seen:
                continue
            seen.add(ns)
            op = _refresh_public_operations().get(name)
            if op is None:
                continue
            out.append(
                AgentToolDescriptor(
                    name=ns,
                    description=op.description + " (" + op.method + " " + op.path + ")",
                    input_schema=_platform_schema_bytes(op),
                    kind="agentflow",
                    upstream_name=name,
                )
            )
    if mode_name == "assistant":
        for name in agentflow_assistant_write_tool_names(exec_mode):
            ns = namespace_agent_tool("agentflow", name)
            if ns in seen:
                continue
            seen.add(ns)
            op = _refresh_public_operations().get(name)
            if op is None:
                continue
            write_policy = "平台写入工具（已授权直接执行）："
            if bool(_get(exec_mode, "review_writes", "ReviewWrites", default=False)):
                write_policy = "平台写入工具（执行前由独立 AI 审查并直接决定放行或拒绝，无需人工确认）："
            out.append(
                AgentToolDescriptor(
                    name=ns,
                    description=write_policy + op.description + " (" + op.method + " " + op.path + ")",
                    input_schema=_platform_schema_bytes(op),
                    kind="agentflow",
                    upstream_name=name,
                )
            )
    if mode_name == "assistant":
        schema = b'{"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}'
        out.append(
            AgentToolDescriptor(
                name="workbench_tool_schema",
                description="读取平台工具的准确参数契约。提交写入草稿前先读取对应工具 schema；不要猜字段、路径或参数包装。",
                input_schema=schema,
                kind="workbench",
            )
        )
        if str(_get(session, "space_id", "SpaceID", default="") or "").strip() != "":
            out.append(publish_artifact_descriptor(session, False))
        if await memory_tool_offered(handler, session):
            out.append(normalize_descriptor(memory_tool_descriptor()))
    if _main_bot_workspace_tools(session):
        out.append(await workspace_open_descriptor_for(handler, session))
    out.extend(await knowledge_reference_catalog(handler, ctx, session))
    out.extend(_main_bot_browser_tools(session))
    out.extend(terminal_tool_descriptors(mode, exec_mode))
    with _session_lock(session):
        try:
            _set(session, list(out), "catalog", "Catalog")
        except Exception:
            pass
    return out


buildCatalog = build_catalog
defaultToolSchema = default_tool_schema
namespaceAgentTool = namespace_agent_tool
parseNamespacedAgentTool = parse_namespaced_agent_tool
platformToolInputSchema = platform_tool_input_schema
sanitizeAgentToolNamespace = sanitize_agent_tool_namespace
stripAgentToolServerPrefix = strip_agent_tool_server_prefix


def classify_server(server: Any) -> str:
    from hhcortex.httpapi.clarify_mcp import classify_clarify_mcp

    return classify_clarify_mcp(server)


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AGENT_TOOL_CATALOG_TTL",
    "AGENT_TOOL_SESSION_MCP_NAME",
    "ERR_AGENT_TOOL_FORBIDDEN",
    "ERR_AGENT_TOOL_INVALID_SESSION",
    "ERR_AGENT_TOOL_TERMINAL_COMMITTED",
    "ERR_AGENT_TOOL_UNKNOWN",
    "AgentToolCatalogCache",
    "AgentToolDescriptor",
    "agentToolCatalogTTL",
    "agentToolDescriptor",
    "agentToolNameAllowed",
    "agentToolSessionMCPName",
    "agentToolUpstreamCache",
    "agent_tool_upstream_cache",
    "assistantPlatformToolAllowed",
    "assistantPublicOperations",
    "assistantRiskyToolName",
    "buildCatalog",
    "build_catalog",
    "defaultToolSchema",
    "default_tool_schema",
    "errAgentToolForbidden",
    "errAgentToolInvalidSession",
    "errAgentToolTerminalCommitted",
    "errAgentToolUnknown",
    "knowledgeReferenceCatalog",
    "knowledge_reference_catalog",
    "lookupAgentTool",
    "lookup_agent_tool",
    "namespaceAgentTool",
    "namespace_agent_tool",
    "normalize_descriptor",
    "parseNamespacedAgentTool",
    "parse_namespaced_agent_tool",
    "platformToolInputSchema",
    "platform_tool_input_schema",
    "publishArtifactDescriptor",
    "publish_artifact_descriptor",
    "redactAgentToolResult",
    "redactAuthorizationValues",
    "redact_agent_tool_result",
    "redact_authorization_values",
    "register_routes",
    "resetAgentToolCatalogCacheForTest",
    "reset_agent_tool_catalog_cache_for_test",
    "sanitizeAgentToolNamespace",
    "sanitize_agent_tool_namespace",
    "schema_value",
    "sopDesignerCatalog",
    "sop_designer_catalog",
    "stripAgentToolServerPrefix",
    "strip_agent_tool_server_prefix",
    "tapdInnerToolAllowed",
    "tapd_inner_tool_allowed",
    ]