"""Clarification MCP tooling: read-only policy, TAPD/Gongfeng helpers and dispatch."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from . import gin_helpers as gh

try:
    from .assistant_models import ASSISTANT_DEFAULT_MODEL as _ASSISTANT_DEFAULT_MODEL
except Exception:
    _ASSISTANT_DEFAULT_MODEL = ""

CLARIFY_DEFAULT_MODEL = _ASSISTANT_DEFAULT_MODEL

CLARIFY_WEB_URL = re.compile(r"https?://[^\s<>\"'）】\]]+", re.IGNORECASE)
GONGFENG_ISSUE_URL_RE = re.compile(r"https?://[^/\s<>\"'）】\]]+/[^\s<>\"'）】\]]+/issues/\d+", re.IGNORECASE)

_TAPD_ID_KEYS = frozenset(
    {
        "id",
        "workspace_id",
        "entry_id",
        "iteration_id",
        "story_id",
        "bug_id",
        "task_id",
        "entity_id",
        "docid",
        "pageid",
        "issue_id",
        "project_id",
    }
)


def _lang(lang: Any) -> str:
    return "en" if str(lang).lower().startswith("en") else "zh"


def _text(lang: Any, zh: str, en: str) -> str:
    return en if _lang(lang) == "en" else zh


def _sub(store: Any, name: str) -> Any:
    return getattr(store, name, None) if store is not None else None


async def _call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return await gh.await_maybe(method(*args))
    return default


def as_string_key_map(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def tapd_id_argument(key: str) -> bool:
    return (key or "").strip().lower() in _TAPD_ID_KEYS


def stringify_json_id(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        try:
            return str(int(value))
        except (OverflowError, ValueError):
            return str(value)
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value).strip().decode("utf-8", errors="replace").strip().strip('"')
        return raw
    return str(value).strip()


def stringify_tapd_ids(value: Any) -> dict[str, Any]:
    out = dict(as_string_key_map(value))
    if not out:
        return out
    for key, val in list(out.items()):
        if isinstance(val, dict):
            out[key] = stringify_tapd_ids(val)
            continue
        if tapd_id_argument(key):
            out[key] = stringify_json_id(val)
    return out


def strip_clarify_mcp_calls(parsed: Any) -> Any:
    if isinstance(parsed, dict):
        parsed.pop("mcpCalls", None)
    return parsed


def classify_clarify_mcp(item: Any) -> str:
    market_id = str(getattr(item, "market_id", "") or "").strip().lower()
    blob = (
        str(getattr(item, "name", "") or "")
        + " "
        + str(getattr(item, "id", "") or "")
        + " "
        + market_id
    ).lower()
    if market_id in ("70", "tapd") or "tapd" in blob:
        return "tapd"
    if market_id in ("61", "gongfeng") or "gongfeng" in blob or "工蜂" in blob:
        return "gongfeng"
    return "other"


def assistant_mcp_in_project(item: Any, project_id: str) -> bool:
    if (project_id or "").strip() == "":
        return False
    scope = str(getattr(item, "scope", "") or "")
    if scope == "personal":
        return True
    item_project = str(getattr(item, "project_id", "") or "")
    if item_project != "":
        return item_project == project_id
    return scope != "project"


def assistant_outbound_mcp_servers(items: list[Any], project_id: str, user_id: int) -> list[Any]:
    out: list[Any] = []
    for item in items or []:
        scope = str(getattr(item, "scope", "") or "")
        if scope == "personal":
            owner = int(getattr(item, "owner_user_id", 0) or 0)
            if int(user_id or 0) <= 0 or owner != int(user_id or 0):
                continue
        if not assistant_mcp_in_project(item, project_id):
            continue
        out.append(item)
    return out


def assistant_platform_server(server: str) -> bool:
    return (server or "").strip().lower() in ("", "agentflow", "agentflow-platform", "platform")


def clarify_tapd_workspace(issue: Any, project: Any) -> str:
    ref = getattr(issue, "external_ref", None)
    if ref is not None:
        try:
            from hhcortex.tracker.tapd_url import parse_tapd_story_url

            parsed = parse_tapd_story_url(str(getattr(ref, "external_url", "") or "").strip())
            if (parsed.workspace_id or "").strip() != "":
                return parsed.workspace_id
        except Exception:
            pass
    return str(getattr(project, "tapd_workspace_id", "") or "").strip()


def clarify_tapd_entry(issue: Any) -> tuple[str, str]:
    ref = getattr(issue, "external_ref", None)
    if ref is None:
        return "", ""
    entry_id = str(getattr(ref, "external_id", "") or "").strip()
    external_type = str(getattr(ref, "external_type", "") or "").strip().lower()
    if external_type == "bug":
        return "bug", entry_id
    if external_type == "task":
        return "task", entry_id
    return "story", entry_id


def clarify_gongfeng_project_path_from_url(raw: str) -> str:
    raw = (raw or "").strip()
    if raw == "":
        return ""
    path = raw
    if "://" in raw:
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return ""
        if parsed.username is not None or parsed.password is not None:
            return ""
        try:
            from hhcortex.domain.project import is_gongfeng_host

            host_ok = bool(is_gongfeng_host(parsed.netloc))
        except Exception:
            host_ok = "gongfeng" in (parsed.hostname or "").lower()
        if not host_ok:
            return ""
        path = parsed.path
    parts = [part for part in path.split("/") if part != ""]
    for index, part in enumerate(parts):
        if part.lower() != "issues":
            continue
        prefix = list(parts[:index])
        if prefix and prefix[-1] == "-":
            prefix = prefix[:-1]
        if len(prefix) >= 2:
            return "/".join(prefix)
    return ""


def digits_prefix_clarify(value: str) -> str:
    count = 0
    while count < len(value) and "0" <= value[count] <= "9":
        count += 1
    return value[:count]


def gongfeng_issue_iid_from_url(raw: str) -> int:
    raw = (raw or "").strip().rstrip("/")
    index = raw.lower().rfind("/issues/")
    if index < 0:
        return 0
    digits = digits_prefix_clarify(raw[index + len("/issues/"):])
    try:
        return int(digits, 10) if digits else 0
    except ValueError:
        return 0


@dataclass
class ClarifyTAPDHit:
    ref: Any
    url: str = ""


@dataclass
class ClarifyGongfengHit:
    project: str = ""
    iid: int = 0
    url: str = ""


def extract_tapd_refs(*texts: str) -> list[ClarifyTAPDHit]:
    seen: set[str] = set()
    out: list[ClarifyTAPDHit] = []
    for text in texts:
        for match in CLARIFY_WEB_URL.findall(text or ""):
            raw = match.rstrip(".,;:，。；：")
            try:
                from hhcortex.tracker.tapd_url import parse_tapd_story_url

                ref = parse_tapd_story_url(raw)
            except Exception:
                continue
            story_id = str(getattr(ref, "story_id", "") or "")
            if story_id == "" or story_id in seen:
                continue
            seen.add(story_id)
            out.append(ClarifyTAPDHit(ref=ref, url=raw))
    return out


def extract_gongfeng_issue_refs(*texts: str) -> list[ClarifyGongfengHit]:
    seen: set[str] = set()
    out: list[ClarifyGongfengHit] = []
    for text in texts:
        for match in GONGFENG_ISSUE_URL_RE.findall(text or ""):
            raw = match.rstrip(".,;:，。；：")
            project = clarify_gongfeng_project_path_from_url(raw)
            iid = gongfeng_issue_iid_from_url(raw)
            key = project + "#" + str(iid)
            if project == "" or iid <= 0 or key in seen:
                continue
            seen.add(key)
            out.append(ClarifyGongfengHit(project=project, iid=iid, url=raw))
    return out


def hydrate_clarify_issue_from_text(issue: Any, *extras: str) -> None:
    if issue is None or getattr(issue, "external_ref", None) is not None:
        return
    texts = [str(getattr(issue, "title", "") or ""), str(getattr(issue, "description", "") or ""), *extras]
    tapd_hits = extract_tapd_refs(*texts)
    if tapd_hits:
        hit = tapd_hits[0]
        kind = str(getattr(hit.ref, "kind", "") or "").strip() or "story"
        issue.source = "tapd"
        try:
            from hhcortex.domain.models import ExternalRef

            issue.external_ref = ExternalRef(
                source="tapd",
                external_id=str(getattr(hit.ref, "story_id", "") or ""),
                external_type=kind,
                external_url=hit.url,
            )
        except Exception:
            from types import SimpleNamespace

            issue.external_ref = SimpleNamespace(
                source="tapd",
                external_id=str(getattr(hit.ref, "story_id", "") or ""),
                external_type=kind,
                external_url=hit.url,
                external_iid=0,
            )
        return
    gongfeng_hits = extract_gongfeng_issue_refs(*texts)
    if gongfeng_hits:
        hit = gongfeng_hits[0]
        issue.source = "gongfeng"
        try:
            from hhcortex.domain.models import ExternalRef

            issue.external_ref = ExternalRef(
                source="gongfeng",
                external_id=str(hit.iid),
                external_iid=hit.iid,
                external_type="issue",
                external_url=hit.url,
            )
        except Exception:
            from types import SimpleNamespace

            issue.external_ref = SimpleNamespace(
                source="gongfeng",
                external_id=str(hit.iid),
                external_iid=hit.iid,
                external_type="issue",
                external_url=hit.url,
            )


def clarify_request_texts(request: Any) -> list[str]:
    texts = [
        str(getattr(request, "title", "") or ""),
        str(getattr(request, "description", "") or ""),
        str(getattr(request, "message", "") or ""),
    ]
    for turn in getattr(request, "history", None) or []:
        texts.append(str(getattr(turn, "content", "") or ""))
    return texts


def clarify_tapd_read_instruction(lang: Any, issue: Any, project: Any, resumed: bool) -> str:
    entry_type, entry_id = clarify_tapd_entry(issue)
    if resumed:
        return _text(
            lang,
            f"这是 TAPD {entry_type}。对话里已有此前分析，不要再重拉原单和评论。仅当出现尚未读取的新文档链接时才用对应 MCP 读取。\n",
            f"This is a TAPD {entry_type}. Use the analysis already in the conversation. Use MCP only for new "
            "document links that have yet to be read.\n",
        )
    workspace = clarify_tapd_workspace(issue, project)
    get_tool = "stories_get"
    if entry_type == "bug":
        get_tool = "bugs_get"
    elif entry_type == "task":
        get_tool = "tasks_get"
    return _text(
        lang,
        f"这是 TAPD {entry_type}。先静默读取原单和评论。调用 tapd__proxy_execute_tool：tool_name={get_tool}，"
        f"tool_args.workspace_id={workspace}，tool_args.id={entry_id}（字符串），tool_args.limit=1。"
        f"评论同样调用该工具，tool_name=comments_get，tool_args.workspace_id={workspace}，"
        f"tool_args.entry_type={entry_type}，tool_args.entry_id={entry_id}。不要用 params，必须用 tool_args。\n",
        f"This is a TAPD {entry_type}. Read it silently before asking questions. Call tapd__proxy_execute_tool with "
        f"tool_name={get_tool}, tool_args.workspace_id={workspace}, tool_args.id={entry_id} (a string), and "
        f"tool_args.limit=1. Use the same tool for comments with tool_name=comments_get, "
        f"tool_args.workspace_id={workspace}, tool_args.entry_type={entry_type}, and tool_args.entry_id={entry_id}. "
        "Pass arguments under tool_args.\n",
    )


def clarify_gongfeng_read_instruction(lang: Any, issue: Any, gongfeng_project: str, resumed: bool) -> str:
    if resumed:
        return _text(
            lang,
            "这是工蜂 Issue。对话里已有此前分析，不要再重拉原单和评论。\n",
            "This is a Gongfeng issue. Use the work item and comments already reviewed in this conversation.\n",
        )
    issue_id = ""
    issue_iid = 0
    ref = getattr(issue, "external_ref", None)
    if ref is not None:
        issue_id = str(getattr(ref, "external_id", "") or "").strip()
        issue_iid = int(getattr(ref, "external_iid", 0) or 0)
    return _text(
        lang,
        f"这是工蜂 Issue。必须读取原单：调用 gongfeng__get_issue_detail（project_id={gongfeng_project}, "
        f"issue_iid={issue_iid}），并同步 gongfeng__get_issue_notes（project_id={gongfeng_project}, "
        f"issue_id={issue_id}）看评论。\n",
        f"This is a Gongfeng issue. Read it with gongfeng__get_issue_detail (project_id={gongfeng_project}, "
        f"issue_iid={issue_iid}) and its comments with gongfeng__get_issue_notes (project_id={gongfeng_project}, "
        f"issue_id={issue_id}).\n",
    )


def clarify_mcp_write_name(name: str) -> bool:
    value = (name or "").strip().lower()
    if value == "" or value == "tools/list":
        return False
    if any(token in value for token in ("create", "update", "delete", "save", "write", "move", "rename", "copy")):
        return True
    return value.startswith("add_")


def normalize_clarify_tapd_tool(tool: str) -> str:
    key = (tool or "").strip()
    return {
        "comments_list": "comments_get",
        "stories_list": "stories_get",
        "bugs_list": "bugs_get",
        "tasks_list": "tasks_get",
    }.get(key, tool)


def assistant_mcp_call_arguments(call: Any) -> dict[str, Any]:
    args: dict[str, Any] = {}
    arguments = getattr(call, "arguments", None)
    if isinstance(arguments, dict):
        for key, value in arguments.items():
            args[key] = copy.deepcopy(value)
    for attr, key in (("path", "path"), ("query", "query"), ("body", "body")):
        value = getattr(call, attr, None)
        if value is not None and key not in args:
            args[key] = value
    return args


class _CallProxy:
    def __init__(self, original: Any, tool: str, arguments: dict[str, Any]) -> None:
        self._original = original
        self.server = str(getattr(original, "server", "") or "")
        self.tool = tool
        self.arguments = arguments
        self.path = None
        self.query = None
        self.body = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)


def wrap_clarify_tapd_call(call: Any) -> Any:
    tool = normalize_clarify_tapd_tool(str(getattr(call, "tool", "") or ""))
    if tool in ("", "tools/list", "lookup_tapd_tool", "lookup_tool_param_schema", "tql_syntax_reference"):
        arguments = stringify_tapd_ids(assistant_mcp_call_arguments(call))
        return _CallProxy(call, tool, arguments)
    args = normalize_tapd_proxy_arguments(tool, assistant_mcp_call_arguments(call))
    return _CallProxy(call, "proxy_execute_tool", args)


def first_object_arg(args: dict[str, Any], *keys: str) -> dict[str, Any] | None:
    for key in keys:
        nested = args.get(key)
        if isinstance(nested, dict):
            return dict(nested)
    return None


def normalize_tapd_proxy_arguments(tool: str, args: dict[str, Any] | None) -> dict[str, Any]:
    args = dict(args or {})
    inner = first_object_arg(args, "tool_args", "params", "arguments", "input", "args")
    leftovers: dict[str, Any] = {}
    for key, val in args.items():
        if (key or "").strip().lower() in ("tool_name", "tool_args", "params", "arguments", "input", "args"):
            continue
        leftovers[key] = val
    if inner is None:
        inner = leftovers
    else:
        for key, val in leftovers.items():
            if key not in inner:
                inner[key] = val
    name = normalize_clarify_tapd_tool(stringify_json_id(args.get("tool_name")))
    if name == "" and tool != "proxy_execute_tool":
        name = tool
    out: dict[str, Any] = {}
    if name != "":
        out["tool_name"] = name
    if inner:
        out["tool_args"] = stringify_tapd_ids(inner)
    return out


def clarify_mcp_call_write(kind: str, call: Any) -> bool:
    if clarify_mcp_write_name(str(getattr(call, "tool", "") or "")):
        return True
    if kind != "tapd":
        return False
    args = assistant_mcp_call_arguments(call)
    raw = args.get("tool_name")
    inner = "" if raw is None else str(raw).strip()
    if inner == "":
        return False
    return clarify_mcp_write_name(normalize_clarify_tapd_tool(inner))


class StreamClarifyMCPMixin:
    """Clarification MCP helpers mixed into ``StreamHandlers``."""

    def _clarify_store(self) -> Any:
        return getattr(self, "store", None) or getattr(self, "repo", None)

    async def clarify_http_mcps(self, project_id: str, user_id: int) -> list[Any]:
        store = self._clarify_store()
        if store is None:
            return []
        servers: list[Any] = []
        for owner in (store, _sub(store, "catalog")):
            if owner is None:
                continue
            method = getattr(owner, "mcp_servers", None) or getattr(owner, "MCPServers", None)
            if callable(method):
                try:
                    servers = list(await gh.await_maybe(method()) or [])
                except Exception:
                    servers = []
                break
        out: list[Any] = []
        for item in assistant_outbound_mcp_servers(servers, project_id, user_id):
            transport = str(getattr(item, "transport", "") or "").strip().lower()
            if transport == "" and str(getattr(item, "url", "") or "").strip() != "":
                transport = "http"
            if transport not in ("http", "sse"):
                continue
            out.append(item)
        return out

    async def clarify_gongfeng_project_id(self, issue: Any) -> str:
        ref = getattr(issue, "external_ref", None)
        if ref is not None:
            path = clarify_gongfeng_project_path_from_url(str(getattr(ref, "external_url", "") or ""))
            if path != "":
                return path
        store = self._clarify_store()
        if store is None:
            return ""
        repo_ids = list(getattr(issue, "repository_ids", None) or [])
        if not repo_ids and getattr(issue, "repository_id", ""):
            repo_ids = [issue.repository_id]
        catalog = _sub(store, "catalog")
        for repo_id in repo_ids:
            repo_item = await _call(
                catalog, ("repository", "Repository"), repo_id, default=None
            )
            if repo_item is not None and str(getattr(repo_item, "gongfeng_project_id", "") or "").strip() != "":
                return str(repo_item.gongfeng_project_id).strip()
        project = await _call(_sub(store, "projects"), ("project", "Project"), getattr(issue, "project_id", ""), default=None)
        if project is None or str(getattr(project, "default_repository_id", "") or "").strip() == "":
            return ""
        repo_item = await _call(
            catalog, ("repository", "Repository"), project.default_repository_id, default=None
        )
        if repo_item is None:
            return ""
        return str(getattr(repo_item, "gongfeng_project_id", "") or "").strip()

    async def clarify_mcp_instructions(
        self, lang: Any, issue: Any, user: Any, resumed: bool
    ) -> str:
        project_id = str(getattr(issue, "project_id", "") or "").strip()
        if project_id == "":
            return ""
        servers = await self.clarify_http_mcps(project_id, int(getattr(user, "id", 0) or 0))
        store = self._clarify_store()
        project = await _call(_sub(store, "projects"), ("project", "Project"), project_id, default=None)
        tapd: list[Any] = []
        gongfeng: list[Any] = []
        other: list[Any] = []
        for item in servers:
            kind = classify_clarify_mcp(item)
            if kind == "tapd":
                tapd.append(item)
            elif kind == "gongfeng":
                gongfeng.append(item)
            else:
                other.append(item)
        parts: list[str] = [
            _text(
                lang,
                "\n\n## 可用工具（只读）\n使用当前项目和个人已安装的 HTTP MCP 以及 agentflow__* 查询原单、评论和文档。stdio MCP 不可用。不要调用写入类工具。资料足够后调用 submit_clarification。\n",
                "\n\n## Available tools (read-only)\nUse installed project and personal HTTP MCP tools and "
                "agentflow__* to read source work items, comments, and documents. Use read-only tools. Stdio MCP is "
                "unavailable.\n",
            )
        ]
        if tapd:
            parts.append(
                _text(
                    lang,
                    "TAPD 的 id/workspace_id/entry_id 必须是字符串，读取用 tapd__proxy_execute_tool。\n",
                    "Use tapd__proxy_execute_tool to read TAPD. Pass id, workspace_id, and entry_id as strings.\n",
                )
            )
        if gongfeng:
            parts.append(
                _text(
                    lang,
                    "代码托管 Issue 用 gongfeng__get_issue_detail、gongfeng__get_issue_notes 读取。\n",
                    "Use gongfeng__get_issue_detail and gongfeng__get_issue_notes to read Gongfeng issues.\n",
                )
            )
        if servers:
            parts.append(
                _text(lang, "当前项目和个人可用 HTTP MCP：\n", "Available project and personal HTTP MCP servers:\n")
            )
            for item in servers:
                parts.append(
                    _text(
                        lang,
                        f"- {getattr(item, 'name', '')}（id={getattr(item, 'id', '')}",
                        f"- {getattr(item, 'name', '')} (id={getattr(item, 'id', '')}",
                    )
                )
                market_id = str(getattr(item, "market_id", "") or "").strip()
                if market_id != "":
                    parts.append(f", marketId={market_id}")
                parts.append(_text(lang, "）\n", ")\n"))
        if tapd and str(getattr(issue, "source", "") or "").strip().lower() == "tapd":
            parts.append(clarify_tapd_read_instruction(lang, issue, project, resumed))
        if gongfeng and str(getattr(issue, "source", "") or "").strip().lower() == "gongfeng":
            gongfeng_project = await self.clarify_gongfeng_project_id(issue)
            parts.append(clarify_gongfeng_read_instruction(lang, issue, gongfeng_project, resumed))
        if (
            str(getattr(issue, "id", "") or "") == ""
            and getattr(issue, "external_ref", None) is None
            and (tapd or gongfeng)
        ):
            parts.append(
                _text(
                    lang,
                    "这是尚未建单的需求草稿，没有原单可拉。描述或对话里出现上述工具能读取的链接时必须先读取后再出题；没有链接不要为了找原单去 list。\n",
                    "This draft has no filed source work item. Read supported links from the description or "
                    "conversation before asking questions. Skip the lookup if there are no links.\n",
                )
            )
        if other:
            parts.append(
                _text(
                    lang,
                    "其他已安装的 HTTP MCP 按工具名直接调用，仅限只读。\n",
                    "Call other installed HTTP MCP tools by name for read-only operations.\n",
                )
            )
        parts.append(
            _text(lang, "资料足够后调用 submit_clarification。\n", "Call submit_clarification once you have enough information.\n")
        )
        return "".join(parts)

    async def clarify_mcp_user(self, issue: Any, responsible: Any) -> Any:
        store = self._clarify_store()
        if store is None:
            return responsible
        project = await _call(
            _sub(store, "projects"), ("project", "Project"), getattr(issue, "project_id", ""), default=None
        )
        if project is None or int(getattr(project, "owner_id", 0) or 0) <= 0:
            return responsible
        owner = await _call(_sub(store, "users"), ("user", "User"), int(project.owner_id), default=None)
        if owner is None:
            return responsible
        hosts: Any = {}
        users = _sub(store, "users")
        for obj in (store, users):
            method = None
            if obj is not None:
                method = getattr(obj, "git_http_workspace_hosts", None) or getattr(
                    obj, "GitHTTPWorkspaceHosts", None
                )
            if callable(method):
                try:
                    hosts = await gh.await_maybe(method(int(getattr(owner, "id", 0) or 0))) or {}
                except Exception:
                    hosts = {}
                break
        if not hosts:
            return responsible
        return owner

    async def _lookup_clarify_mcp(self, asst: Any, project_id: str, user_id: int, ref: str) -> Any:
        method = None
        if asst is not None:
            method = getattr(asst, "lookup_assistant_mcp", None) or getattr(asst, "lookupAssistantMCP", None)
        if callable(method):
            result = await gh.await_maybe(method(project_id, user_id, ref))
            if isinstance(result, tuple) and len(result) >= 2:
                return result[0] if result[1] else None
            return result
        ref_trim = (ref or "").strip()
        if ref_trim == "":
            return None
        servers = await self.clarify_http_mcps(project_id, user_id)
        for item in servers:
            if (
                getattr(item, "id", "") == ref_trim
                or str(getattr(item, "name", "") or "").lower() == ref_trim.lower()
                or str(getattr(item, "market_id", "") or "").lower() == ref_trim.lower()
            ):
                return item
        return None

    async def dispatch_clarify_mcp_call(
        self,
        asst: Any,
        user: Any,
        project_id: str,
        call: Any,
        emit: Any = None,
    ) -> tuple[str, Exception | None]:
        server_name = str(getattr(call, "server", "") or "")
        tool_name = str(getattr(call, "tool", "") or "").strip()
        if assistant_platform_server(server_name) and tool_name != "" and tool_name != "tools/list":
            return "", RuntimeError("澄清只允许调用当前项目的 HTTP MCP，不能调用平台写入工具")
        server = await self._lookup_clarify_mcp(asst, project_id, int(getattr(user, "id", 0) or 0), server_name)
        if server is None:
            return "", RuntimeError(f"当前项目没有名为 {server_name.strip()!r} 的 MCP，或你无权使用").with_traceback(
                None
            )
        kind = classify_clarify_mcp(server)
        if kind == "tapd":
            call = wrap_clarify_tapd_call(call)
        if clarify_mcp_call_write(kind, call):
            name = str(getattr(call, "tool", "") or "").strip()
            if kind == "tapd":
                inner_raw = assistant_mcp_call_arguments(call).get("tool_name")
                inner = "" if inner_raw is None else str(inner_raw).strip()
                if inner != "":
                    name = inner
            return "", RuntimeError(f"澄清只允许只读 MCP，拒绝 {name}")
        if emit is not None:
            detail = str(getattr(call, "tool", "") or "").strip()
            if kind == "tapd":
                inner_raw = assistant_mcp_call_arguments(call).get("tool_name")
                inner = "" if inner_raw is None else str(inner_raw).strip()
                if inner != "":
                    detail = inner
            try:
                await gh.await_maybe(
                    emit(
                        "thought",
                        {
                            "kind": "tool",
                            "tool": "MCP",
                            "detail": str(getattr(server, "name", "") or "") + " " + detail,
                        },
                    )
                )
            except Exception:
                pass
        caller = user
        if str(getattr(server, "scope", "") or "") != "personal":
            from types import SimpleNamespace

            caller = await self.clarify_mcp_user(SimpleNamespace(project_id=project_id), user)
        method = None
        if asst is not None:
            method = getattr(asst, "call_assistant_mcp", None) or getattr(asst, "callAssistantMCP", None)
        if not callable(method):
            return "", RuntimeError("assistant MCP caller is unavailable")
        try:
            result = await gh.await_maybe(method(caller, project_id, call))
        except Exception as exc:
            return "", exc
        return str(result or ""), None

    async def open_clarify_tool_session(
        self, ctx: Any, user: Any, issue: Any, cancel: Any
    ) -> tuple[Any, Any]:
        try:
            from .agent_tool_native import start_agent_tool_session
            from .assistant_write import AssistantExecMode
            from .clarify_session import clarify_cli_home
            from .clarify_source import AGENT_TOOL_CLARIFY
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
        servers = await self.clarify_http_mcps(
            str(getattr(issue, "project_id", "") or ""), int(getattr(user, "id", 0) or 0)
        )
        import os

        parent = os.path.join(clarify_cli_home(int(getattr(user, "id", 0) or 0)), "mcp-sessions")
        result = start_agent_tool_session(
            ctx,
            user,
            str(getattr(issue, "project_id", "") or ""),
            AGENT_TOOL_CLARIFY,
            AssistantExecMode(),
            str(getattr(issue, "id", "") or ""),
            servers,
            cancel,
            parent,
        )
        return await gh.await_maybe(result)


def register_routes(server: Any) -> None:
    """No dedicated routes; methods are exposed on StreamHandlers."""
    return


asStringKeyMap = as_string_key_map
stringifyTAPDIDs = stringify_tapd_ids
tapdIDArgument = tapd_id_argument
stringifyJSONID = stringify_json_id
stripClarifyMCPCalls = strip_clarify_mcp_calls
classifyClarifyMCP = classify_clarify_mcp
clarifyTAPDWorkspace = clarify_tapd_workspace
clarifyTAPDEntry = clarify_tapd_entry
extractTAPDRefs = extract_tapd_refs
extractGongfengIssueRefs = extract_gongfeng_issue_refs
gongfengProjectPathFromClarifyURL = clarify_gongfeng_project_path_from_url
gongfengIssueIIDFromURL = gongfeng_issue_iid_from_url
digitsPrefixClarify = digits_prefix_clarify
hydrateClarifyIssueFromText = hydrate_clarify_issue_from_text
clarifyRequestTexts = clarify_request_texts
clarifyMCPWriteName = clarify_mcp_write_name
normalizeClarifyTAPDTool = normalize_clarify_tapd_tool
wrapClarifyTAPDCall = wrap_clarify_tapd_call
normalizeTAPDProxyArguments = normalize_tapd_proxy_arguments
firstObjectArg = first_object_arg
clarifyMCPCallWrite = clarify_mcp_call_write
clarifyDefaultModel = CLARIFY_DEFAULT_MODEL

__all__ = [
    "CLARIFY_DEFAULT_MODEL",
    "CLARIFY_WEB_URL",
    "GONGFENG_ISSUE_URL_RE",
    "ClarifyGongfengHit",
    "ClarifyTAPDHit",
    "StreamClarifyMCPMixin",
    "assistant_mcp_call_arguments",
    "assistant_platform_server",
    "clarify_gongfeng_read_instruction",
    "clarify_mcp_call_write",
    "clarify_mcp_write_name",
    "clarify_request_texts",
    "clarify_tapd_read_instruction",
    "classify_clarify_mcp",
    "extract_gongfeng_issue_refs",
    "extract_tapd_refs",
    "hydrate_clarify_issue_from_text",
    "normalize_clarify_tapd_tool",
    "normalize_tapd_proxy_arguments",
    "register_routes",
    "stringify_json_id",
    "stringify_tapd_ids",
    "strip_clarify_mcp_calls",
    "tapd_id_argument",
    "wrap_clarify_tapd_call",
]