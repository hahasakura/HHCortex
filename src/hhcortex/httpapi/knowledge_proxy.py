"""Stateless Streamable HTTP MCP proxy for SOP and runner agents."""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from hhcortex.httpapi import auth_context as ac
from hhcortex.httpapi import gin_helpers as gh

logger = logging.getLogger(__name__)

KNOWLEDGE_ACTIVITY_LIMIT = 200


def _rfc3339(value: dt.datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    text = value.astimezone(dt.UTC).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


class KnowledgeActivityLog:
    """In-memory ring of recent proxied agent tool calls."""

    def __init__(self, limit: int = KNOWLEDGE_ACTIVITY_LIMIT) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self.items: list[dict[str, Any]] = []

    def add(self, item: dict[str, Any]) -> None:
        with self._lock:
            self.items.append(item)
            if len(self.items) > self.limit:
                self.items = self.items[len(self.items) - self.limit :]

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.items)


def _activity_wire(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if item.get("runId"):
        out["runId"] = item["runId"]
    if item.get("nodeId"):
        out["nodeId"] = item["nodeId"]
    if item.get("serverId"):
        out["serverId"] = item["serverId"]
    if item.get("origin"):
        out["origin"] = item["origin"]
    at = item.get("at")
    out["at"] = _rfc3339(at) if isinstance(at, dt.datetime) else at
    out["tool"] = item.get("tool", "")
    if item.get("projectId"):
        out["projectId"] = item["projectId"]
    if item.get("agentId"):
        out["agentId"] = item["agentId"]
    if item.get("userId"):
        out["userId"] = item["userId"]
    if item.get("query"):
        out["query"] = item["query"]
    out["hits"] = int(item.get("hits", 0) or 0)
    out["ok"] = bool(item.get("ok"))
    if item.get("error"):
        out["error"] = item["error"]
    out["latencyMs"] = int(item.get("latencyMs", 0) or 0)
    return out


def default_tool_schema(raw: Any) -> Any:
    if raw is None or raw == "" or raw == b"" or raw == "null" or raw == b"null":
        return {"type": "object"}
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
        if text.strip() == "" or text.strip() == "null":
            return {"type": "object"}
        try:
            return json.loads(text)
        except ValueError:
            return {"type": "object"}
    if isinstance(raw, str):
        text = raw.strip()
        if text == "" or text == "null":
            return {"type": "object"}
        try:
            return json.loads(text)
        except ValueError:
            return {"type": "object"}
    return raw


def mcp_tool_text_result(text: str, is_error: bool) -> dict[str, Any]:
    if not text.endswith("\n"):
        text += "\n"
    return {
        "content": [{"text": text, "type": "text"}],
        "isError": bool(is_error),
    }


def rpc_response(request_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    return out


def rpc_error(code: int, message: str, data: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "message": message}
    if data is not None and data != "":
        out["data"] = data
    return out


def protocol_version(params: Any) -> str:
    if not isinstance(params, dict):
        return "2025-06-18"
    version = params.get("protocolVersion")
    if version in ("2024-11-05", "2025-03-26", "2025-06-18"):
        return version
    return "2025-06-18"


async def _run_state(store: Any, run_id: str) -> Any:
    if store is None:
        return None
    runs = getattr(store, "runs", None) or store
    for name in ("run_state", "RunState"):
        method = getattr(runs, name, None)
        if callable(method):
            try:
                return await gh.await_maybe(method(run_id))
            except Exception:
                return None
    return None


async def _subrepo_find(store: Any, sub: str, method: str, key: str) -> Any:
    if store is None:
        return None
    repo = getattr(store, sub, None)
    if repo is None:
        return None
    fn = getattr(repo, method, None)
    if not callable(fn):
        return None
    try:
        return await gh.await_maybe(fn(key))
    except Exception:
        return None


class KnowledgeProxyMixin:
    async def proxy_mcp(self, request: Request) -> Response:
        raw_token, _ok = ac.bearer_token(request)
        try:
            from hhcortex.knowledge.token import verify_proxy_token

            claims = verify_proxy_token(raw_token, dt.datetime.now(dt.UTC))
        except Exception:
            return gh.json_response(
                {"error": "invalid knowledge token"},
                401,
                {"www-authenticate": 'Bearer realm="AgentFlow Knowledge"'},
            )
        if not (claims.run_id or "").strip() or not (claims.node_id or "").strip():
            return gh.json_response({"error": "节点执行身份已失效"}, 403)
        repo = getattr(self, "repo", None)
        run = await _run_state(repo, claims.run_id)
        node = None
        if run is not None:
            nodes = getattr(run, "nodes", None) or {}
            node = nodes.get(claims.node_id)
        if (
            run is None
            or node is None
            or getattr(node, "status", "") != "running"
            or int(getattr(node, "attempt", 0) or 0) != int(claims.attempt)
            or (getattr(run.execution_context, "project_id", "") or "") != claims.project_id
            or int(getattr(run.execution_context, "responsible_user_id", 0) or 0) != int(claims.user_id)
            or int(getattr(run.execution_context, "responsible_user_id", 0) or 0) != int(claims.user_id)
        ):
            return gh.json_response({"error": "节点执行身份已失效"}, 403)
        if request.method.upper() != "POST":
            return gh.json_response(
                {"error": "stateless Streamable HTTP accepts JSON-RPC POST requests"},
                405,
                {"allow": "POST"},
            )
        try:
            body = await request.body()
        except Exception:
            body = b""
        if len(body) > (1 << 20):
            body = body[: 1 << 20]
        try:
            payload = gh.parse_json(body)
            if not isinstance(payload, dict):
                raise gh.HTTPError(
                    400,
                    f"json: cannot unmarshal {type(payload).__name__} into Go value of type httpapi.agentToolRPCRequest",
                )
        except gh.HTTPError as exc:
            return gh.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "data": exc.message, "message": "parse error"},
                },
                400,
            )
        request_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params")
        if method.startswith("notifications/"):
            return gh.empty_response(202)
        response = await self._handle_proxy_rpc(request, claims, request_id, method, params)
        if response is None:
            return gh.empty_response(202)
        return gh.json_response(response)

    async def _handle_proxy_rpc(
        self, request: Request, claims: Any, request_id: Any, method: str, params: Any
    ) -> dict[str, Any]:
        exec_ = self.executor()  # type: ignore[attr-defined]

        def reply(result: Any) -> dict[str, Any]:
            return rpc_response(request_id, result=result)

        def fail(code: int, msg: str) -> dict[str, Any]:
            return rpc_response(request_id, error=rpc_error(code, msg))

        if method == "initialize":
            conn_name, conn_type = await self._proxy_server_meta(claims.user_id, claims.ref.connector_id if claims.ref else "")
            from hhcortex.domain.knowledge import is_native_rest_connector_type

            instructions = (
                "用户为当前任务绑定的只读知识连接器（"
                + conn_name
                + "）。请先检索与读取原文再下结论，采用事实时在引用处紧跟输出直接支撑该句事实的 [[knowledge:<id>]] 标记（勿放入反引号，不漏标不多标）。"
            )
            if is_native_rest_connector_type(conn_type):
                instructions = (
                    "个人知识连接器（"
                    + conn_name
                    + " · "
                    + conn_type
                    + "，只读）。先 list_knowledge_bases 或 search_knowledge 检索，再用 read_document 读原文；采用结论时在引用处紧跟输出直接支撑该句事实的 [[knowledge:<id>]] 标记（勿放入反引号，不漏标不多标）。"
                )
            capabilities = {"tools": {"listChanged": False}}
            server_info = {"name": "agentflow-knowledge", "version": "1.0.0"}
            return reply(
                {
                    "capabilities": capabilities,
                    "instructions": instructions,
                    "protocolVersion": protocol_version(params),
                    "serverInfo": server_info,
                }
            )
        if method == "ping":
            return reply({})
        if method == "tools/list":
            if claims.ref is None:
                return fail(-32602, "missing knowledge connector reference")
            try:
                conn, tools = await exec_.reference_tools(request, claims.user_id, claims.ref)
            except Exception as exc:
                logger.info(
                    "knowledge-proxy-tools connector=%s user=%d run=%s node=%s ok=false err=%r",
                    claims.ref.connector_id,
                    claims.user_id,
                    claims.run_id,
                    claims.node_id,
                    str(exc),
                )
                return fail(-32603, str(exc))
            from .knowledge_reference import knowledge_tool_description

            out: list[dict[str, Any]] = []
            for tool in tools or []:
                item: dict[str, Any] = {
                    "description": knowledge_tool_description(
                        conn.name, conn.type, conn.id, getattr(tool, "name", ""), getattr(tool, "description", "")
                    ),
                    "inputSchema": default_tool_schema(getattr(tool, "input_schema", b"")),
                    "name": getattr(tool, "name", ""),
                }
                annotations = getattr(tool, "annotations", b"")
                if annotations:
                    if isinstance(annotations, (bytes, bytearray)):
                        text = bytes(annotations).decode("utf-8", errors="replace")
                    else:
                        text = str(annotations)
                    if text and text != "null":
                        try:
                            item["annotations"] = json.loads(text)
                        except ValueError:
                            item["annotations"] = text
                out.append({key: item[key] for key in sorted(item)})
            return reply({"tools": out})
        if method == "tools/call":
            if claims.ref is None:
                return fail(-32602, "missing knowledge connector reference")
            if params is None:
                return fail(-32602, "unexpected end of JSON input")
            if not isinstance(params, dict):
                return fail(-32602, "invalid tools/call params")
            name = str(params.get("name") or "").strip()
            raw_args = params.get("arguments")
            args = raw_args if isinstance(raw_args, dict) else {}
            try:
                may_write = await exec_.tool_may_write(request, claims.user_id, claims.ref, name)
            except Exception:
                may_write = False
            if may_write:
                return reply(
                    mcp_tool_text_result(
                        "SOP 无人值守运行未开放只读工具外的写入操作（" + name + "），请走知识沉淀审核队列", True
                    )
                )
            started = time.time()
            engine = getattr(self, "engine", None)
            prior_reads: list[Any] = []
            if claims.run_id and claims.node_id and engine is not None:
                fn = getattr(engine, "node_knowledge_reads", None) or getattr(engine, "NodeKnowledgeReads", None)
                if callable(fn):
                    try:
                        prior_reads = await gh.await_maybe(fn(claims.run_id, claims.node_id, claims.attempt)) or []
                    except Exception:
                        prior_reads = []
            caller = await self._build_sop_usage_caller(claims)
            from hhcortex.domain import models as domain_models
            from hhcortex.domain.constants import KnowledgeCallOriginModelTool
            from hhcortex.knowledge.executor import knowledge_call_query_summary
            from hhcortex.knowledge.usage import with_usage_caller

            try:
                call_ctx = with_usage_caller(request, caller)
            except Exception:
                call_ctx = request
            read = None
            text = ""
            err: BaseException | None = None
            try:
                read, text = await exec_.execute_reference_tool_with_history(
                    call_ctx,
                    claims.user_id,
                    claims.ref,
                    name,
                    args,
                    KnowledgeCallOriginModelTool,
                    prior_reads,
                )
            except Exception as exc:
                err = exc
                read = domain_models.KnowledgeRead(
                    origin=KnowledgeCallOriginModelTool,
                    server_id=claims.ref.connector_id,
                    tool=name,
                    status="unavailable",
                    warning=str(exc)[:200],
                )
            if read is not None:
                try:
                    read.query = knowledge_call_query_summary(args)
                except Exception:
                    pass
                read.attempt = claims.attempt
            hits = 0
            if read is not None:
                hits = len(getattr(read, "evidences", None) or [])
                if hits == 0:
                    hits = len(getattr(read, "targets", None) or [])
            latency_ms = int((time.time() - started) * 1000)
            activity = {
                "runId": claims.run_id,
                "nodeId": claims.node_id,
                "serverId": claims.ref.connector_id,
                "origin": KnowledgeCallOriginModelTool,
                "at": dt.datetime.now(dt.UTC),
                "tool": name,
                "projectId": claims.project_id,
                "agentId": claims.agent_id,
                "userId": claims.user_id,
                "query": getattr(read, "query", "") if read is not None else "",
                "hits": hits,
                "ok": err is None,
                "error": str(err)[:200] if err is not None else "",
                "latencyMs": latency_ms,
            }
            log = getattr(self, "activity", None)
            if log is not None:
                log.add(activity)
            if claims.run_id and claims.node_id and engine is not None and read is not None:
                rec = getattr(engine, "record_knowledge_read", None) or getattr(engine, "RecordKnowledgeRead", None)
                if callable(rec):
                    try:
                        await gh.await_maybe(rec(claims.run_id, claims.node_id, read))
                    except Exception:
                        pass
                attrs: dict[str, Any] = {
                    "attempt": claims.attempt,
                    "hits": hits,
                    "knowledgeReadId": getattr(read, "id", ""),
                    "latencyMs": latency_ms,
                    "hhcortex.knowledge.origin": KnowledgeCallOriginModelTool,
                    "ok": err is None,
                    "origin": KnowledgeCallOriginModelTool,
                }
                if getattr(read, "query", ""):
                    attrs["query"] = read.query
                if getattr(read, "targets", None):
                    attrs["targets"] = list(read.targets)
                try:
                    from hhcortex.domain import models as dm

                    event = dm.TelemetryEvent(
                        run_id=claims.run_id,
                        node_id=claims.node_id,
                        category="tool",
                        name="knowledge.call",
                        phase="finish",
                        message=claims.ref.connector_id + " · " + name + " · " + getattr(read, "status", ""),
                        attributes=attrs,
                    )
                    ingest = getattr(engine, "ingest_otlp_traces", None) or getattr(engine, "IngestOTLPTraces", None)
                    if callable(ingest):
                        await gh.await_maybe(ingest([event]))
                except Exception:
                    pass
            if err is not None:
                return reply(mcp_tool_text_result(str(err), True))
            return reply(mcp_tool_text_result(text, False))
        return fail(-32601, "method not found")

    async def _proxy_server_meta(self, uid: int, connector_id: str) -> tuple[str, str]:
        svc = self.service()  # type: ignore[attr-defined]
        if svc is not None:
            try:
                conn = await svc.get_connector(uid, connector_id)
            except Exception:
                conn = None
            if conn is not None:
                return (conn.name.strip() or conn.id), conn.type
        return connector_id, ""

    async def _build_sop_usage_caller(self, claims: Any) -> Any:
        from hhcortex.domain import models as domain_models
        from hhcortex.domain.constants import KnowledgeCallerSOP

        caller = domain_models.KnowledgeUsageCaller(
            kind=KnowledgeCallerSOP,
            run_id=(claims.run_id or "").strip(),
            node_id=(claims.node_id or "").strip(),
            agent_id=(claims.agent_id or "").strip(),
            project_id=(claims.project_id or "").strip(),
        )
        repo = getattr(self, "repo", None)
        if repo is None:
            return caller
        if caller.run_id:
            run = await _run_state(repo, caller.run_id)
            if run is not None:
                caller.workflow_id = (getattr(run, "workflow_id", "") or "").strip()
                snapshot = getattr(run, "workflow_snapshot", None)
                caller.workflow_name = (getattr(snapshot, "name", "") or "").strip()
                ctx = getattr(run, "execution_context", None)
                if not caller.project_id:
                    caller.project_id = (getattr(ctx, "project_id", "") or "").strip()
                for node in getattr(snapshot, "nodes", None) or []:
                    if getattr(node, "id", "") == caller.node_id:
                        caller.node_name = (getattr(node, "name", "") or "").strip()
                        if not caller.agent_id:
                            caller.agent_id = (getattr(node, "agent_id", "") or "").strip()
                        break
        if caller.agent_id:
            agent = await _subrepo_find(repo, "catalog", "agent", caller.agent_id)
            if agent is not None:
                caller.agent_name = (getattr(agent, "name", "") or "").strip()
        return caller


def proxy_handler(server: Any) -> Any:
    from .knowledge import knowledge_handler

    return knowledge_handler(server)


def register_routes(server: Any) -> None:
    from hhcortex.knowledge.rules import PROXY_PATH

    handler = proxy_handler(server)
    server.any(PROXY_PATH, handler.proxy_mcp)


defaultToolSchema = default_tool_schema
mcpToolTextResult = mcp_tool_text_result

__all__ = [
    "KNOWLEDGE_ACTIVITY_LIMIT",
    "KnowledgeActivityLog",
    "KnowledgeProxyMixin",
    "defaultToolSchema",
    "default_tool_schema",
    "mcpToolTextResult",
    "mcp_tool_text_result",
    "protocol_version",
    "register_routes",
    "rpc_error",
    "rpc_response",
]