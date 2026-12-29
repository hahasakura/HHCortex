"""Assistant MCP dispatch, platform tools and secret redaction."""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from . import gin_helpers as gh

ASSISTANT_MCP_CALL_TIMEOUT = 60 * 60.0
ASSISTANT_ASSET_OBSERVER_KEY = "assistant_asset_observer"


@dataclass
class AssistantMCPCall:
    server: str = ""
    tool: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    path: dict[str, Any] | None = None
    query: dict[str, Any] | None = None
    body: Any = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"server": self.server}
        if self.tool:
            out["tool"] = self.tool
        if self.arguments:
            out["arguments"] = self.arguments
        if self.path:
            out["path"] = self.path
        if self.query:
            out["query"] = self.query
        if self.body is not None:
            out["body"] = self.body
        return out


@dataclass
class AssistantToolInput:
    path: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    body: Any = None


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    if hasattr(obj, name):
        return getattr(obj, name)
    if camel and hasattr(obj, camel):
        return getattr(obj, camel)
    return default


def _trim(value: Any) -> str:
    return str(value or "").strip()


def _sprint(value: Any) -> str:
    if value is None:
        return "<nil>"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _wire_value(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return value


def _go_json(value: Any) -> str:
    raw = json.dumps(_wire_value(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _truncate_runes(value: str, limit: int) -> str:
    try:
        from .assistant_activity import truncate_runes

        return truncate_runes(value, limit)
    except Exception:
        return value[:limit]


def _repo(handler: Any) -> Any:
    if handler is None:
        return None
    return getattr(handler, "repo", None) or getattr(handler, "store", None)


def assistant_mcp_in_project(item: Any, project_id: str) -> bool:
    project_id = _trim(project_id)
    if project_id == "":
        return False
    scope = _trim(_get(item, "scope", "Scope", ""))
    if scope == "personal":
        return True
    item_project = _trim(_get(item, "project_id", "ProjectID", ""))
    if item_project != "":
        return item_project == project_id
    return scope != "project"


def assistant_outbound_mcp_servers(items: list[Any], project_id: str, user_id: int) -> list[Any]:
    try:
        from .mcp_market import visible_mcp_servers_for_user
    except Exception:
        def visible_mcp_servers_for_user(values: list[Any], uid: int, allowed: Any) -> list[Any]:
            out: list[Any] = []
            for value in values or []:
                if _trim(_get(value, "scope", "Scope", "")) == "personal":
                    if uid <= 0 or int(_get(value, "owner_user_id", "OwnerUserID", 0) or 0) != uid:
                        continue
                out.append(value)
            return out

    out: list[Any] = []
    for item in visible_mcp_servers_for_user(list(items or []), int(user_id or 0), None):
        if not assistant_mcp_in_project(item, project_id):
            continue
        out.append(item)
    return out


_PLATFORM_SERVER_NAMES = frozenset({"", "agentflow", "agentflow-platform", "platform"})


def assistant_platform_server(server: str) -> bool:
    return _trim(server).lower() in _PLATFORM_SERVER_NAMES


def assistant_mcp_call_arguments(call: Any) -> dict[str, Any]:
    arguments = _get(call, "arguments", "Arguments", None) or {}
    args: dict[str, Any] = dict(arguments) if isinstance(arguments, dict) else {}
    path = _get(call, "path", "Path", None)
    if path is not None and "path" not in args:
        args["path"] = path
    query = _get(call, "query", "Query", None)
    if query is not None and "query" not in args:
        args["query"] = query
    body = _get(call, "body", "Body", None)
    if body is not None and "body" not in args:
        args["body"] = body
    return args


def assistant_tool_input(call: Any) -> AssistantToolInput:
    tool_input = AssistantToolInput()
    arguments = assistant_mcp_call_arguments(call)
    if not arguments:
        return tool_input
    tool = _trim(_get(call, "tool", "Tool", ""))
    try:
        from hhcortex.mcpserver.schema import normalize_tool_arguments

        from .agent_tool_catalog import assistant_public_operations

        operations = assistant_public_operations()
        op = operations.get(tool)
        if op is not None:
            arguments = normalize_tool_arguments(op, arguments)
    except Exception:
        pass
    path = arguments.get("path")
    if isinstance(path, dict):
        for key, value in path.items():
            text = _sprint(value).strip()
            if text != "" and text != "<nil>":
                tool_input.path[str(key)] = text
    query = arguments.get("query")
    if isinstance(query, dict):
        for key, value in query.items():
            text = _sprint(value).strip()
            if text != "" and text != "<nil>":
                tool_input.query[str(key)] = text
    if "body" in arguments:
        tool_input.body = arguments["body"]
    if not tool_input.path:
        ident = arguments.get("id")
        if isinstance(ident, str) and ident.strip() != "":
            tool_input.path["id"] = ident.strip()
    return tool_input


def assistant_project_scoped_save_tool(tool: str) -> bool:
    tool = _trim(tool)
    return tool != "assistant_tasks_save" and (tool.endswith("_save") or tool == "workflows_clone")


def assistant_global_save_tool(tool: str) -> bool:
    return _trim(tool) in ("projects_save", "business_domains_save", "sync_config_save")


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
    if "projectId" not in obj or blank:
        obj["projectId"] = project_id
        return True
    return False


async def assistant_save_target_exists(handler: Any, tool: str, body: dict[str, Any]) -> bool:
    ident = body.get("id")
    ident = ident.strip() if isinstance(ident, str) else ""
    repo = _repo(handler)
    if ident == "" or repo is None:
        return False
    getters = {
        "workflows_save": ("workflow", "Workflow"),
        "agents_save": ("agent", "Agent"),
        "rules_save": ("rule", "Rule"),
        "skills_save": ("skill", "Skill"),
        "mcp_servers_save": ("mcp_server", "MCPServer"),
        "sandboxes_save": ("sandbox", "Sandbox"),
        "repositories_save": ("repository", "Repository"),
        "schedule_jobs_save": ("schedule_job", "ScheduleJob"),
        "issues_save": ("issue", "Issue"),
    }
    names = getters.get(tool)
    if names is None:
        return False
    fn = None
    for target in (repo, getattr(repo, "catalog", None), getattr(repo, "issues", None)):
        if target is None:
            continue
        for name in names:
            candidate = getattr(target, name, None)
            if callable(candidate):
                fn = candidate
                break
        if fn is not None:
            break
    if fn is None:
        return False
    try:
        value = await gh.await_maybe(fn(ident))
    except Exception:
        return False
    return value is not None


async def inject_assistant_write_project_id(
    handler: Any, tool: str, tool_input: Any, project_id: str
) -> Any:
    body = _get(tool_input, "body", "Body", None)
    if not assistant_project_scoped_save_tool(tool):
        return body
    if body is None:
        return body
    obj: dict[str, Any] | None = None
    if isinstance(body, dict):
        obj = dict(body)
    else:
        raw: bytes | None = None
        if isinstance(body, str):
            raw = body.encode("utf-8")
        elif isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        else:
            try:
                raw = json.dumps(_wire_value(body), ensure_ascii=False, default=str).encode("utf-8")
            except Exception:
                return body
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            return body
        if not isinstance(parsed, dict):
            return body
        obj = parsed
    if obj is None:
        return body
    if not assistant_global_save_tool(tool):
        existing = obj.get("projectId")
        if (isinstance(existing, str) and existing.strip() != "") or _trim(project_id) == "":
            return body
        if await assistant_save_target_exists(handler, tool, obj):
            return body
    if not scope_assistant_save_project_id(tool, obj, project_id):
        return body
    return obj


assistantProjectScopedSaveTool = assistant_project_scoped_save_tool
assistantGlobalSaveTool = assistant_global_save_tool
scopeAssistantSaveProjectID = scope_assistant_save_project_id


def assistant_reject_foreign_project_value(project_id: str, value: dict[str, Any]) -> None:
    pid = value.get("projectId")
    if isinstance(pid, str) and pid.strip() != "" and pid != project_id:
        raise RuntimeError("该资源不属于当前项目")


def assistant_reject_foreign_project(project_id: str, body: Any, allow_shared_workflow: bool) -> None:
    project_id = _trim(project_id)
    if project_id == "" or body is None:
        return
    payload: Any
    if isinstance(body, dict):
        payload = body
    else:
        try:
            if isinstance(body, (bytes, bytearray)):
                raw = bytes(body)
            else:
                raw = str(body).encode("utf-8")
            if len(raw) == 0:
                return
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return
    if not isinstance(payload, dict):
        return
    shared = payload.get("shared")
    if allow_shared_workflow and isinstance(shared, bool) and shared:
        return
    issue = payload.get("issue")
    if isinstance(issue, dict):
        assistant_reject_foreign_project_value(project_id, issue)
    assistant_reject_foreign_project_value(project_id, payload)


def assistant_session_read_operation(name: str) -> bool:
    return name in ("assistant_sessions_list", "assistant_sessions_get")


def _secret_field(user: Any, snake: str, camel: str) -> str:
    return _trim(_get(user, snake, camel, ""))


def redact_assistant_secrets(text: str, user: Any) -> str:
    if text is None:
        return ""
    text = str(text)
    if user is None:
        return text
    claude_raw = _secret_field(user, "claude_code_api_key", "ClaudeCodeAPIKey")
    claude_secret = claude_raw
    try:
        from hhcortex.domain.user import split_claude_code_credential

        claude_secret, _mode = split_claude_code_credential(claude_raw)
    except Exception:
        claude_secret = claude_raw
    secrets = (
        _secret_field(user, "code_buddy_api_key", "CodeBuddyAPIKey"),
        _secret_field(user, "codex_api_key", "CodexAPIKey"),
        _trim(claude_secret),
        _secret_field(user, "git_token", "GitToken"),
    )
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    try:
        from hhcortex.runtime.agent_cli import agent_cli_user_credentials

        credentials = agent_cli_user_credentials(user) or {}
        for credential in credentials.values():
            key = _trim(_get(credential, "api_key", "APIKey", ""))
            if key:
                text = text.replace(key, "[redacted]")
    except Exception:
        pass
    try:
        from .agent_tool_git_credential import git_secret_redactions

        return git_secret_redactions.redact(text, "[redacted]")
    except Exception:
        return text


def normalize_assistant_issue_branch_body(body: dict[str, Any]) -> bool:
    def generic(value: Any) -> bool:
        return isinstance(value, str) and value.strip() in ("master", "main")

    changed = False
    if generic(body.get("baseBranch")):
        body["baseBranch"] = ""
        changed = True
    branches = body.get("repositoryBranches")
    if isinstance(branches, dict):
        for key in list(branches.keys()):
            if generic(branches.get(key)):
                del branches[key]
                changed = True
    return changed


normalizeAssistantIssueBranchBody = normalize_assistant_issue_branch_body


def _validate_scheduled_assets(handler: Any, ctx: Any, project_id: str) -> Any:
    fn = getattr(handler, "validate_scheduled_assets", None) or getattr(
        handler, "validateScheduledAssets", None
    )
    if not callable(fn):
        return None
    return fn(ctx, project_id)


async def _call_maybe_async(value: Any) -> Any:
    return await gh.await_maybe(value)


def _review_refusal(tool: str, rationale: str) -> str:
    return (
        f"帮我批准未执行 {tool}：{rationale}。帮我批准模式下无需人工审批草稿，"
        "请不要绕过审查、提交 drafts 或重复尝试，改为调整方案或在回复中向用户说明未执行原因"
    )


def _review_action(ctx: Any, tool: str, description: str, args: dict[str, Any]) -> Any:
    for module_name in ("assistant_approval_review",):
        try:
            from importlib import import_module

            module = import_module(f".{module_name}", __package__)
        except Exception:
            continue
        reviewer = getattr(module, "review_assistant_action", None)
        if not callable(reviewer):
            continue
        try:
            source_fn = getattr(module, "with_approval_action_source", None)
            local_ctx = ctx
            if callable(source_fn):
                try:
                    local_ctx = source_fn(ctx, "builtin_platform")
                except Exception:
                    local_ctx = ctx
            return reviewer(local_ctx, tool, description, args)
        except Exception:
            break

    class _UnavailableReview:
        outcome = "unavailable"
        rationale = "自动审批缺少对话授权上下文，操作未执行"

        def allows(self) -> bool:
            return False

    return _UnavailableReview()


def _review_allows(review: Any) -> bool:
    fn = getattr(review, "allows", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    outcome = _get(review, "outcome", "Outcome", "")
    return str(outcome) == "allow"


def _review_rationale(review: Any) -> str:
    value = _get(review, "rationale", "Rationale", "")
    return str(value or "")


def _asset_observer(ctx: Any) -> Any:
    if ctx is None:
        return None
    if isinstance(ctx, dict):
        observer = ctx.get(ASSISTANT_ASSET_OBSERVER_KEY) or ctx.get("assistantAssetObserver")
    else:
        observer = getattr(ctx, ASSISTANT_ASSET_OBSERVER_KEY, None) or getattr(
            ctx, "assistantAssetObserver", None
        )
    return observer if callable(observer) else None


async def _invoke_platform_api(handler: Any, ctx: Any, user: Any, op: Any, tool_input: Any) -> Any:
    api = getattr(handler, "api", None) if handler is not None else None
    try:
        from hhcortex.mcpserver.server import LocalInvoker
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc

    if api is None:
        server = getattr(handler, "server", None) if handler is not None else None
        if server is None:
            raise RuntimeError("未连接数据源")
        api = _server_local_invoker(server, user)

    invoke = getattr(api, "invoke", None)
    if callable(invoke):
        try:
            result = invoke(op, tool_input)
        except TypeError:
            result = invoke(ctx, op, tool_input)
        return await gh.await_maybe(result)

    invoker = LocalInvoker(api) if not hasattr(api, "routes") else LocalInvoker.for_asgi(api)
    return await gh.await_maybe(invoker.invoke(op, tool_input))


def _server_local_invoker(server: Any, user: Any, main_bot_workspace_run: str = "") -> Any:
    """Build a LocalInvoker over the server ASGI app with the acting user injected."""
    import httpx

    try:
        from hhcortex.httpapi.auth_context import domain_user_to_auth, set_request_user
        from hhcortex.httpapi.server import create_app
        from hhcortex.mcpserver.server import LocalInvoker
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc

    app = create_app(server)
    auth_user = domain_user_to_auth(user) if user is not None else None

    async def handler(request: Any) -> Any:
        async def wrapped(scope: Any, receive: Any, send: Any) -> None:
            if scope.get("type") == "http":
                if auth_user is not None:
                    set_request_user(scope, auth_user)
                if main_bot_workspace_run:
                    state = scope.setdefault("state", {})
                    state["main_bot_workspace_run"] = main_bot_workspace_run
                    state["mainBotWorkspaceRun"] = main_bot_workspace_run
            await app(scope, receive, send)

        transport = httpx.ASGITransport(app=wrapped)
        async with httpx.AsyncClient(transport=transport, base_url="http://hhcortex.local") as client:
            response = await client.request(
                request.method, request.path, headers=request.headers, content=request.body
            )
            from hhcortex.mcpserver.server import LocalResponse

            return LocalResponse(
                status=response.status_code,
                headers={key: value for key, value in response.headers.items()},
                body=response.content,
            )

    return LocalInvoker(handler)


def _scheduled_assets_version(handler: Any, ctx: Any) -> Any:
    try:
        from .assistant_schedule_assets import scheduled_assets_from

        return scheduled_assets_from(ctx).version
    except Exception:
        return None


async def call_assistant_platform(
    handler: Any, ctx: Any, user: Any, project_id: str, call: Any
) -> str:
    if handler is None or getattr(handler, "api", None) is None and getattr(handler, "server", None) is None:
        raise RuntimeError("未连接数据源")
    await _call_maybe_async(_validate_scheduled_assets(handler, ctx, project_id))
    tool = _trim(_get(call, "tool", "Tool", ""))
    try:
        from .agent_tool_catalog import assistant_public_operations

        operations = assistant_public_operations()
    except Exception:
        operations = {}
    if tool == "" or tool == "tools/list":
        names = sorted(operations.keys())
        reads = sorted(name for name, op in operations.items() if bool(_get(op, "read_only", "ReadOnly", False)))
        writes = sorted(name for name, op in operations.items() if not bool(_get(op, "read_only", "ReadOnly", False)))
        return _go_json({"server": "agentflow", "name": "HHCortex / 慧核", "tools": names, "readOnly": reads, "write": writes})
    op = operations.get(tool)
    if op is None:
        raise RuntimeError(f"未知平台工具 {json.dumps(tool, ensure_ascii=False)}")
    from .assistant_write import assistant_exec_mode_from

    mode = assistant_exec_mode_from(ctx)
    op_name = str(_get(op, "name", "Name", tool) or tool)
    read_only = bool(_get(op, "read_only", "ReadOnly", False))
    if not read_only:
        if not mode.auto_write:
            raise RuntimeError(f"{op_name} 是写入工具，请放入 drafts 供用户确认后再执行")
        if mode.confirm_dangerous:
            try:
                from .agent_tool_catalog import assistant_risky_tool_name

                risky = assistant_risky_tool_name(op_name)
            except Exception:
                risky = False
            if risky:
                raise RuntimeError(
                    f"{op_name} 是危险写入工具（删除/发布/派发/启动类），当前审批模式下需要用户确认：请把它连同完整参数放入 drafts 供用户确认后执行"
                )
        if mode.defer_sop:
            try:
                from .assistant_write import assistant_deferred_sop_tool

                deferred = assistant_deferred_sop_tool(op_name)
            except Exception:
                deferred = False
            if deferred:
                raise RuntimeError(f"{op_name} 由平台定时任务在提示词执行结束后进行，本轮已跳过")
    tool_input = assistant_tool_input(call)
    if op_name == "runs_start" and project_id != "":
        body = tool_input.body
        if isinstance(body, dict):
            ident = body.get("projectId")
            ident = ident.strip() if isinstance(ident, str) else ""
            version = _scheduled_assets_version(handler, ctx)
            version_id = _trim(_get(version, "id", "ID", "")) if version is not None else ""
            if ident != "" and ident != project_id and version_id != "":
                raise RuntimeError("只能在当前项目启动 LOOP")
            if ident == "":
                body["projectId"] = project_id
    if op_name == "runs_control_get":
        repo = _repo(handler)
        run = None
        if repo is not None:
            getter = getattr(repo, "run_state", None) or getattr(repo, "RunState", None)
            if callable(getter):
                run = await gh.await_maybe(getter(tool_input.path.get("id", "")))
        execution = _get(run, "execution_context", "ExecutionContext", None) if run is not None else None
        run_project = _trim(_get(execution, "project_id", "ProjectID", "")) if execution is not None else ""
        if run is None or run_project != project_id:
            raise RuntimeError("只能操作当前项目的任务")
        try:
            from .run_control import assistant_control_scope_from

            scope = assistant_control_scope_from(ctx)
        except Exception:
            scope = None
        scope_run = _trim(_get(scope, "run_id", "runId", "")) if scope is not None else ""
        run_id = _trim(_get(run, "id", "ID", ""))
        if scope_run != "" and scope_run != run_id:
            raise RuntimeError("只能操作当前会话绑定的任务")
    if op_name in ("issues_save", "issues_import_tapd"):
        if isinstance(tool_input.body, dict):
            normalize_assistant_issue_branch_body(tool_input.body)
    if mode.auto_write and op_name == "issues_save":
        try:
            from .assistant_write import merge_issue_save_body

            merged = merge_issue_save_body(handler, tool_input.body, tool_input.path)
            tool_input.body = await gh.await_maybe(merged)
        except Exception:
            pass
    if not read_only:
        tool_input.body = await inject_assistant_write_project_id(
            handler, op_name, tool_input, project_id
        )
    fields: list[str] = []
    ids: list[str] = []
    if read_only:
        try:
            from .assistant_tool_result import (
                ASSISTANT_RESULT_FIELDS_PARAM,
                ASSISTANT_RESULT_IDS_PARAM,
                assistant_result_fields,
            )
        except Exception:
            ASSISTANT_RESULT_FIELDS_PARAM = "fields"
            ASSISTANT_RESULT_IDS_PARAM = "ids"

            def assistant_result_fields(raw: Any) -> list[str]:
                return [part.strip() for part in str(raw or "").split(",") if part.strip()]

        fields = assistant_result_fields(tool_input.query.get(ASSISTANT_RESULT_FIELDS_PARAM))
        tool_input.query.pop(ASSISTANT_RESULT_FIELDS_PARAM, None)
        if op_name.endswith("_list"):
            ids = assistant_result_fields(tool_input.query.get(ASSISTANT_RESULT_IDS_PARAM))
            tool_input.query.pop(ASSISTANT_RESULT_IDS_PARAM, None)
    if op_name.endswith("_list") and _trim(project_id) != "":
        tool_input.query["projectId"] = project_id
        if op_name in ("skills_list", "workflows_list") and "includeShared" not in tool_input.query:
            tool_input.query["includeShared"] = "true"
    if op_name == "issues_list":
        if _trim(tool_input.query.get("limit", "")) == "":
            tool_input.query["limit"] = "50"
    if not read_only and mode.review_writes:
        args = {"path": tool_input.path, "query": tool_input.query, "body": tool_input.body}
        review = _review_action(ctx, op_name, str(_get(op, "description", "Description", "") or ""), args)
        if not _review_allows(review):
            raise RuntimeError(_review_refusal(op_name, _review_rationale(review)))
    result = await _invoke_platform_api(handler, ctx, user, op, tool_input)
    status = int(getattr(result, "status", 0) or 0)
    raw_body = getattr(result, "body", b"") or b""
    if isinstance(raw_body, str):
        text = raw_body.strip()
    else:
        text = bytes(raw_body).decode("utf-8", errors="replace").strip()
    if status < 200 or status >= 300:
        if text == "":
            text = f"HTTP {status}"
        raise RuntimeError(_truncate_runes(text, 500))
    try:
        from .assistant_schedule_assets import scheduled_asset_read

        asset_read = scheduled_asset_read(ctx, project_id, op_name, tool_input.path.get("id", ""))
    except Exception:
        asset_read = False
    if not assistant_session_read_operation(op_name) and not asset_read:
        assistant_reject_foreign_project(project_id, raw_body, op_name == "workflows_get")
    result_body: Any = raw_body
    run_result = getattr(handler, "assistant_run_result", None) or getattr(
        handler, "assistantRunResult", None
    )
    if callable(run_result):
        try:
            result_body = await gh.await_maybe(run_result(op_name, raw_body))
        except Exception:
            result_body = raw_body
    if isinstance(result_body, (bytes, bytearray)):
        text = bytes(result_body).decode("utf-8", errors="replace").strip()
    else:
        text = str(result_body).strip()
    try:
        from .assistant_tool_result import filter_assistant_result_ids, project_assistant_result

        text = project_assistant_result(filter_assistant_result_ids(text, ids), fields)
    except Exception:
        pass
    observer = _asset_observer(ctx)
    if observer is not None:
        kind = {
            "agents_save": "role",
            "workflows_save": "sop",
            "workflows_clone": "sop",
            "workflows_publish": "sop",
            "runs_start": "run",
            "issues_dispatch": "run",
        }.get(op_name, "")
        if kind != "":
            try:
                asset = json.loads(bytes(raw_body).decode("utf-8")) if not isinstance(raw_body, str) else json.loads(raw_body)
            except Exception:
                asset = None
            if isinstance(asset, dict):
                ident = str(asset.get("id") or "")
                if kind == "run" and asset.get("runId"):
                    ident = str(asset.get("runId"))
                if ident != "":
                    ref: Any
                    try:
                        from hhcortex.domain.models import AssistantAssetRef

                        ref = AssistantAssetRef(
                            kind=kind,
                            id=ident,
                            name=str(asset.get("name") or ""),
                            status=str(asset.get("status") or ""),
                            project_id=project_id,
                            tool=op_name,
                        )
                    except Exception:
                        ref = {
                            "kind": kind,
                            "id": ident,
                            "name": str(asset.get("name") or ""),
                            "status": str(asset.get("status") or ""),
                            "projectId": project_id,
                            "tool": op_name,
                        }
                    try:
                        await gh.await_maybe(observer(ref))
                    except Exception:
                        pass
    return redact_assistant_secrets(text, user)


async def lookup_assistant_mcp(handler: Any, project_id: str, user_id: int, ref: str) -> tuple[Any, bool]:
    ref = _trim(ref)
    if ref == "":
        return None, False
    repo = _repo(handler)
    if repo is None:
        return None, False
    items: list[Any] = []
    getter = getattr(repo, "mcp_servers", None) or getattr(repo, "MCPServers", None)
    if not callable(getter):
        catalog = getattr(repo, "catalog", None)
        getter = getattr(catalog, "mcp_servers", None) if catalog is not None else None
    if callable(getter):
        try:
            items = list(await gh.await_maybe(getter()) or [])
        except Exception:
            items = []
    for item in assistant_outbound_mcp_servers(items, project_id, int(user_id or 0)):
        if (
            _trim(_get(item, "id", "ID", "")) == ref
            or _trim(_get(item, "name", "Name", "")).lower() == ref.lower()
            or _trim(_get(item, "market_id", "MarketID", "")).lower() == ref.lower()
        ):
            return item, True
    return None, False


def mcp_server_name(handler: Any, session: Any, ref: str) -> str:
    lookup = None
    if handler is not None:
        lookup = getattr(handler, "lookup_server", None) or getattr(handler, "lookupServer", None)
    if callable(lookup):
        try:
            found = lookup(session, ref)
        except Exception:
            found = None
        if isinstance(found, tuple):
            if len(found) >= 2 and isinstance(found[1], bool):
                found = found[0] if found[1] else None
            elif found:
                found = found[0]
        if found is not None and _trim(_get(found, "name", "Name", "")) != "":
            return _trim(_get(found, "name", "Name", ""))
    return _trim(ref)


async def call_assistant_mcp(
    handler: Any,
    user: Any,
    project_id: str,
    call: Any,
) -> str:
    return await call_assistant_mcp_context(handler, None, user, project_id, call)


async def call_assistant_mcp_context(
    handler: Any,
    ctx: Any,
    user: Any,
    project_id: str,
    call: Any,
) -> str:
    if handler is None or _repo(handler) is None:
        raise RuntimeError("未连接数据源")
    if _trim(project_id) == "":
        raise RuntimeError("请先在顶栏选择项目后再调用项目 MCP")
    user_id = int(_get(user, "id", "ID", 0) or 0)
    ref = _trim(_get(call, "server", "Server", ""))
    server, ok = await lookup_assistant_mcp(handler, project_id, user_id, ref)
    if not ok or server is None:
        raise RuntimeError(f"当前项目没有名为 {json.dumps(ref, ensure_ascii=False)} 的 MCP，或你无权使用")
    server_name = _trim(_get(server, "name", "Name", ""))
    transport = _trim(_get(server, "transport", "Transport", "")).lower()
    url = _trim(_get(server, "url", "URL", ""))
    if transport == "" and url != "":
        transport = "http"
    if transport not in ("http", "sse"):
        raise RuntimeError(
            f"{server_name} 是 {transport} MCP，助手只代调当前项目的 HTTP MCP（如项目安装的 GitHub HTTP MCP），不能启动 stdio 命令"
        )
    try:
        from .mcp_probe import bind_assistant_mcp_async

        bound = await bind_assistant_mcp_async(_repo(handler), server, user)
    except Exception as exc:
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(str(exc)) from exc
    bound_url = _trim(_get(bound, "url", "URL", ""))
    parsed = urlsplit(bound_url)
    if parsed.hostname is None or parsed.scheme not in ("http", "https"):
        raise RuntimeError(f"MCP {server_name} 的 URL 无效")
    try:
        from hhcortex.mcpclient import new_client
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    headers = _get(bound, "headers", "Headers", None) or {}
    client = new_client(bound_url, headers)
    if hasattr(client, "with_timeout"):
        client = client.with_timeout(ASSISTANT_MCP_CALL_TIMEOUT)
    tool = _trim(_get(call, "tool", "Tool", ""))
    try:
        if tool == "" or tool == "tools/list":
            try:
                tools = await client.list_tools_context()
            except Exception as exc:
                raise RuntimeError(f"列出 {server_name} 工具失败: {exc}") from exc
            wires = [t.to_wire() if hasattr(t, "to_wire") else _wire_value(t) for t in (tools or [])]
            payload = _go_json(
                {
                    "server": _trim(_get(server, "id", "ID", "")),
                    "name": server_name,
                    "tools": wires,
                }
            )
            return redact_assistant_secrets(payload, user)
        arguments = _call_arguments_for_mcp(call)
        try:
            text = await client.call_tool_context(tool, arguments)
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc
        return redact_assistant_secrets(str(text or "").strip(), user)
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            try:
                await gh.await_maybe(close())
            except Exception:
                pass


def _call_arguments_for_mcp(call: Any) -> dict[str, Any]:
    # MCP call_tool forwards call.Arguments directly; call variants may
    # provide path/query/body fields instead.
    args = _get(call, "arguments", "Arguments", None)
    if isinstance(args, dict) and args:
        return dict(args)
    return assistant_mcp_call_arguments(call)


async def call_assistant_mcp_impl(handler: Any, ctx: Any, user: Any, project_id: str, call: Any) -> str:
    return await call_assistant_mcp_context(handler, ctx, user, project_id, call)


class AssistantMCPMixin:
    """Assistant MCP dispatch helpers attached to AssistantHandlers."""

    async def dispatch_assistant_mcp_call(
        self, ctx: Any, user: Any, project_id: str, call: Any
    ) -> str:
        await _call_maybe_async(_validate_scheduled_assets(self, ctx, project_id))
        if _repo(self) is not None:
            ref = _trim(_get(call, "server", "Server", ""))
            _server, ok = await lookup_assistant_mcp(
                self, project_id, int(_get(user, "id", "ID", 0) or 0), ref
            )
            if ok:
                return await call_assistant_mcp_context(self, ctx, user, project_id, call)
        tool = _trim(_get(call, "tool", "Tool", ""))
        server = _trim(_get(call, "server", "Server", ""))
        if tool == "" or tool == "tools/list":
            if assistant_platform_server(server):
                return await call_assistant_platform(self, ctx, user, project_id, call)
            return await call_assistant_mcp_context(self, ctx, user, project_id, call)
        try:
            from .agent_tool_catalog import assistant_public_operations

            public = assistant_public_operations()
        except Exception:
            public = {}
        if tool in public and assistant_platform_server(server):
            return await call_assistant_platform(self, ctx, user, project_id, call)
        return await call_assistant_mcp_context(self, ctx, user, project_id, call)

    async def call_assistant_platform(
        self, ctx: Any, user: Any, project_id: str, call: Any
    ) -> str:
        return await call_assistant_platform(self, ctx, user, project_id, call)

    async def call_assistant_mcp(self, user: Any, project_id: str, call: Any) -> str:
        return await call_assistant_mcp_context(self, None, user, project_id, call)

    async def call_assistant_mcp_context(
        self, ctx: Any, user: Any, project_id: str, call: Any
    ) -> str:
        return await call_assistant_mcp_context(self, ctx, user, project_id, call)

    async def lookup_assistant_mcp(
        self, project_id: str, user_id: int, ref: str
    ) -> tuple[Any, bool]:
        return await lookup_assistant_mcp(self, project_id, user_id, ref)

    async def inject_assistant_write_project_id(
        self, tool: str, tool_input: Any, project_id: str
    ) -> Any:
        return await inject_assistant_write_project_id(self, tool, tool_input, project_id)

    dispatchAssistantMCPCall = dispatch_assistant_mcp_call
    callAssistantPlatform = call_assistant_platform
    callAssistantMCP = call_assistant_mcp
    callAssistantMCPContext = call_assistant_mcp_context
    lookupAssistantMCP = lookup_assistant_mcp


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""


__all__ = [
    "ASSISTANT_ASSET_OBSERVER_KEY",
    "ASSISTANT_MCP_CALL_TIMEOUT",
    "AssistantMCPCall",
    "AssistantMCPMixin",
    "AssistantToolInput",
    "assistant_global_save_tool",
    "assistant_mcp_call_arguments",
    "assistant_mcp_in_project",
    "assistant_outbound_mcp_servers",
    "assistant_platform_server",
    "assistant_project_scoped_save_tool",
    "assistant_reject_foreign_project",
    "assistant_reject_foreign_project_value",
    "assistant_save_target_exists",
    "assistant_session_read_operation",
    "assistant_tool_input",
    "call_assistant_mcp",
    "call_assistant_mcp_context",
    "inject_assistant_write_project_id",
    "lookup_assistant_mcp",
    "mcp_server_name",
    "normalize_assistant_issue_branch_body",
    "redact_assistant_secrets",
    "register_routes",
    "scope_assistant_save_project_id",
]