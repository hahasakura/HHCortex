"""Generic read-only MCP knowledge connector."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import time
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from hhcortex import apperr
from hhcortex.domain import knowledge_ref
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    ConnectorAuthBearer,
    ConnectorAuthHeaders,
    ConnectorAuthOAuth,
    ConnectorTypeMCP,
    KnowledgeStatusEmpty,
    KnowledgeStatusHit,
    KnowledgeStatusUnavailable,
    KnowledgeStatusUnstructured,
)
from hhcortex.mcpclient import RPCError, Tool, new_client
from hhcortex.mcpclient.errors import HTTPError

from .connector import (
    CALL_TIMEOUT,
    CallResult,
    CheckResult,
    ConnectorSpec,
    Source,
    SourceScope,
    clean_list,
    first_non_empty,
    go_quote,
    normalize_header_map,
    strip_bearer,
    truncate_runes,
)
from .connector_common import (
    arg_string,
    arg_string_list,
    go_json_marshal,
    validate_connector_endpoint_ip,
)
from .crypto import redact_secrets
from .debug_log import log_knowledge_debug_call, log_knowledge_mcp_tools
from .evidence import arg_int, extract_evidences_with_rule
from .oauth import (
    OAuthModeAuto,
    OAuthModeCustom,
    OAuthModeNone,
    OAuthModePreset,
    oauth_mode,
    oauth_mode_active,
    oauth_token_header,
    validate_auth_url,
)
from .tool_adapter import resolve_knowledge_tool_rule

TOOL_SEARCH = "kb_search"
TOOL_FETCH = "kb_fetch"
TOOL_LIST_SOURCES = "kb_list_sources"
TOOL_GET_SOURCE = "kb_get_source"

WEKNORA_TOOL_LIST_KNOWLEDGE_BASES = "list_knowledge_bases"
WEKNORA_TOOL_SEARCH_KNOWLEDGE = "search_knowledge"
WEKNORA_TOOL_LIST_DOCUMENTS = "list_documents"
WEKNORA_TOOL_READ_DOCUMENT = "read_document"

MCP_TOOLS_CACHE_TTL = 180.0
MCP_TOOLS_CACHE_MAX = 256
DEFAULT_CONNECTOR_MAX_CONCUR = 3
MAX_CONNECTOR_RETRY_ATTEMPTS = 2
MCP_RETRY_BASE_DELAY_DEFAULT = 0.5

mcp_retry_base_delay = MCP_RETRY_BASE_DELAY_DEFAULT

_mcp_clients: dict[str, Any] = {}
_mcp_tools_cache: dict[str, tuple[list[Tool], float]] = {}
_mcp_tools_inflight: dict[str, asyncio.Future[Any]] = {}
_mcp_semaphores: dict[str, dict[str, Any]] = {}


def _meta() -> domain_models.ConnectorTypeMeta:
    return domain_models.ConnectorTypeMeta(
        type=ConnectorTypeMCP,
        name="通用知识 MCP（Streamable HTTP）",
        description="接入遵循 Streamable HTTP MCP 协议的任意只读知识库服务（含 LightCloud 等），仅放行 readOnlyHint 工具",
        supports_sub_sources=True,
        default_auth_type=ConnectorAuthBearer,
        fields=[
            domain_models.ConnectorFieldSpec(
                key="endpoint",
                label="MCP 服务地址",
                kind="url",
                placeholder="https://kb-mcp.example.com/mcp",
                required=True,
                help="填写 http(s):// Streamable HTTP MCP Endpoint（不能内嵌账号密码）",
            ),
            domain_models.ConnectorFieldSpec(
                key="token",
                label="Bearer Token（可选）",
                kind="secret",
                placeholder="Bearer Token（留空则不发送或使用自定义请求头）",
                required=False,
                help="将自动放入 Authorization: Bearer 头，保存后 AES-GCM 加密存储",
                secret=True,
            ),
            domain_models.ConnectorFieldSpec(
                key="headers",
                label="认证请求头（可选）",
                kind="kv",
                placeholder="X-API-Key: your-key",
                required=False,
                help="每行填写一个 Header: Value（例如 Authorization: <TOKEN> 或 X-Lark-MCP-TAT: xxx），保存后加密存储",
                secret=True,
            ),
            domain_models.ConnectorFieldSpec(
                key="allowedTools",
                label="允许工具白名单（可选）",
                kind="text",
                placeholder="例如：fetch-doc, search-doc 或 manage.search_file, get_content",
                required=False,
                help="逗号或换行分隔；留空按默认只读策略放行，配置后仅放行列表内的工具（推荐用于飞书远程端点与腾讯文档）",
            ),
            domain_models.ConnectorFieldSpec(
                key="oauth",
                label="OAuth 2.0 授权",
                kind="oauth",
                required=False,
                help="开启后按 OAuth 2.0 / MCP OAuth 2.1 完成授权，访问令牌到期自动刷新",
            ),
        ],
    )


class MCPFactory:
    def meta(self) -> domain_models.ConnectorTypeMeta:
        return _meta()

    def validate_and_normalize(
        self,
        endpoint: str,
        cfg: domain_models.KnowledgeConnectorConfig,
        secret: domain_models.KnowledgeConnectorSecret,
        has_existing_secret: bool,
    ) -> tuple[str, domain_models.KnowledgeConnectorConfig, domain_models.KnowledgeConnectorSecret]:
        endpoint = (endpoint or "").strip()
        if endpoint == "":
            raise apperr.new(apperr.Kind.INVALID, "MCP 服务地址不能为空")
        for ch in endpoint:
            if ord(ch) < 0x20 or ord(ch) == 0x7F:
                raise apperr.new(apperr.Kind.INVALID, "MCP 地址包含非法控制字符")
        try:
            u = urlsplit(endpoint)
            _ = u.port
        except ValueError as exc:
            raise apperr.new(
                apperr.Kind.INVALID, "MCP 服务地址必须是 http(s)://host/mcp 形式"
            ) from exc
        if (
            (u.scheme or "").lower() not in ("http", "https")
            or (u.netloc or "").strip() == ""
            or (u.hostname or "").strip() == ""
        ):
            raise apperr.new(
                apperr.Kind.INVALID, "MCP 服务地址必须是 http(s)://host/mcp 形式"
            )
        if u.username is not None or u.password is not None:
            raise apperr.new(apperr.Kind.INVALID, "MCP 服务地址不能内嵌账号密码")
        validate_connector_endpoint_ip(endpoint, True, "MCP ")
        if cfg.timeout_sec < 0 or cfg.timeout_sec > 300:
            raise apperr.new(apperr.Kind.INVALID, "超时时间须在 0~300 秒之间")
        cfg = replace(cfg)
        secret = replace(secret)
        cfg.headers = normalize_header_map(cfg.headers) or {}
        cfg.default_sources = clean_list(cfg.default_sources)
        cfg.allowed_tools = clean_list(cfg.allowed_tools)
        secret.token = strip_bearer(secret.token)
        secret.headers = normalize_header_map(secret.headers) or {}
        mode = oauth_mode(cfg)
        if mode not in (
            OAuthModeNone,
            OAuthModeAuto,
            OAuthModePreset,
            OAuthModeCustom,
        ):
            raise apperr.new(apperr.Kind.INVALID, "oauthMode 取值无效")
        if mode != OAuthModeNone:
            extra = cfg.extra or {}
            for raw in (
                first_non_empty(secret.oauth_token_url, extra.get("oauthTokenUrl", "")),
                extra.get("oauthAuthorizeUrl", ""),
            ):
                if (raw or "").strip() == "":
                    continue
                try:
                    validate_auth_url(raw)
                except Exception as exc:
                    raise apperr.new(apperr.Kind.INVALID, str(exc)) from exc
            secret.auth_type = ConnectorAuthOAuth
        elif secret.auth_type == ConnectorAuthOAuth:
            secret.auth_type = ""
        if (secret.auth_type or "").strip() == "":
            if (secret.headers or {}) and secret.token == "":
                secret.auth_type = ConnectorAuthHeaders
            else:
                secret.auth_type = ConnectorAuthBearer
        return endpoint, cfg, secret

    def new(self, spec: ConnectorSpec) -> MCPConnector:
        headers = mcp_connector_headers(spec.config, spec.secret)
        timeout = CALL_TIMEOUT
        if spec.config.timeout_sec > 0:
            timeout = float(spec.config.timeout_sec)
        client = get_or_create_mcp_client(
            spec.owner_user_id,
            (spec.id or "").strip(),
            (spec.endpoint or "").strip(),
            headers,
            timeout,
        )
        return MCPConnector(spec=spec, client=client, secret=spec.secret, resolve=spec.resolve_secret)


def new_mcp_factory() -> MCPFactory:
    return MCPFactory()


def mcp_connector_headers(
    cfg: domain_models.KnowledgeConnectorConfig,
    secret: domain_models.KnowledgeConnectorSecret,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in (cfg.headers or {}).items():
        headers[k] = v
    for k, v in (secret.headers or {}).items():
        headers[k] = v
    token = (secret.token or "").strip()
    if token:
        header, prefix = "Authorization", "Bearer "
        if oauth_mode_active(cfg):
            header, prefix = oauth_token_header(cfg)
        headers[header] = prefix + token
    return headers


def reset_mcp_tools_cache_for_test() -> None:
    _mcp_tools_cache.clear()
    _mcp_tools_inflight.clear()


def is_reusable_mcp_connector_id(connector_id: str) -> bool:
    connector_id = (connector_id or "").strip()
    return connector_id != "" and connector_id != "probe"


def _format_timeout(timeout: float) -> str:
    return str(round(timeout * 1_000_000_000))


def get_or_create_mcp_client(
    owner_user_id: int,
    connector_id: str,
    endpoint: str,
    headers: dict[str, str],
    timeout: float,
) -> Any:
    connector_id = (connector_id or "").strip()

    def make_client() -> Any:
        return new_client(endpoint, headers).with_timeout(timeout)

    if not is_reusable_mcp_connector_id(connector_id):
        return make_client()
    cache_key = f"u:{owner_user_id}|id:{connector_id}|{endpoint}|{_format_timeout(timeout)}"
    client = _mcp_clients.get(cache_key)
    if client is not None:
        client.set_headers(headers)
        return client
    if len(_mcp_clients) >= 256:
        _mcp_clients.clear()
    client = make_client()
    _mcp_clients[cache_key] = client
    return client


async def acquire_connector_slot(
    ctx: Any, owner_user_id: int, connector_id: str, max_concur: int
) -> Any:
    if not is_reusable_mcp_connector_id(connector_id):
        def noop() -> None:
            return None

        return noop
    if max_concur <= 0:
        max_concur = DEFAULT_CONNECTOR_MAX_CONCUR
    max_concur = min(max_concur, 16)
    key = f"u:{owner_user_id}|{connector_id}|{max_concur}"
    entry = _mcp_semaphores.get(key)
    if entry is None or entry["max"] != max_concur:
        entry = {"sem": asyncio.Semaphore(max_concur), "refs": 0, "max": max_concur}
        _mcp_semaphores[key] = entry
    entry["refs"] += 1
    try:
        await entry["sem"].acquire()
    except BaseException:
        entry["refs"] -= 1
        if entry["refs"] == 0 and _mcp_semaphores.get(key) is entry:
            del _mcp_semaphores[key]
        raise
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        entry["sem"].release()
        entry["refs"] -= 1
        if entry["refs"] == 0 and _mcp_semaphores.get(key) is entry:
            del _mcp_semaphores[key]

    return release


def connector_max_concurrency(cfg: domain_models.KnowledgeConnectorConfig) -> int:
    raw = ((cfg.extra or {}).get("max_concurrency") or "").strip()
    if raw:
        try:
            n = int(raw)
        except ValueError:
            n = 0
        if n > 0:
            return min(n, 16)
    return DEFAULT_CONNECTOR_MAX_CONCUR


def _updated_at_unix_nano(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, dt.datetime):
        t = value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
        return int(t.timestamp() * 1_000_000_000)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.UTC)
            return int(parsed.timestamp() * 1_000_000_000)
        except ValueError:
            pass
    return 0


def _parse_annotation_hints(raw: bytes | str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        data = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def build_allowed_tool_set(allowed: list[str] | None) -> set[str] | None:
    if not allowed:
        return None
    out = {n.strip() for n in allowed if (n or "").strip()}
    return out or None


def describe_read_only_mcp_tool(
    tool: Tool, allow_set: set[str] | None
) -> tuple[bool, str]:
    name = (tool.name or "").strip()
    if name == "":
        return False, "empty_name"
    if allow_set:
        if name in allow_set:
            return True, "allowed_by_allowlist"
        return False, "not_in_allowlist"
    hints = _parse_annotation_hints(tool.annotations)
    if hints is not None:
        destructive = hints.get("destructiveHint")
        if isinstance(destructive, bool) and destructive:
            return False, "destructiveHint"
        read_only = hints.get("readOnlyHint")
        if isinstance(read_only, bool):
            if read_only:
                return True, "readOnlyHint"
            return False, "readOnlyHint=false"
    return True, "unannotated_allowed"


def is_allowed_read_only_mcp_tool(tool: Tool) -> bool:
    allowed, _ = describe_read_only_mcp_tool(tool, None)
    return allowed


def is_mcp_source_list_tool(name: str) -> bool:
    return (name or "").strip() in (
        WEKNORA_TOOL_LIST_KNOWLEDGE_BASES,
        TOOL_LIST_SOURCES,
        "ragflow_list_datasets",
        "query_space_list",
    )


def parse_sources_from_mcp_text(raw: str) -> list[Source]:
    try:
        parsed = json.loads((raw or "").strip())
    except (ValueError, UnicodeDecodeError):
        return []
    out: list[Source] = []
    seen: set[str] = set()

    def walk(v: Any) -> None:
        if isinstance(v, list):
            for item in v:
                if not isinstance(item, dict):
                    continue
                sid = first_non_empty(
                    arg_string(item.get("id")).strip(),
                    arg_string(item.get("dataset_id")).strip(),
                    arg_string(item.get("space_id")).strip(),
                )
                if sid == "" or sid in seen:
                    continue
                seen.add(sid)
                name = first_non_empty(
                    arg_string(item.get("name")),
                    arg_string(item.get("title")),
                    arg_string(item.get("dataset_name")),
                    arg_string(item.get("space_name")),
                    sid,
                )
                doc_count = arg_int(item.get("doc_count"), 0)
                if doc_count == 0:
                    doc_count = arg_int(item.get("knowledge_count"), 0)
                if doc_count == 0:
                    doc_count = arg_int(item.get("document_count"), 0)
                out.append(
                    Source(
                        id=sid,
                        name=name,
                        description=arg_string(item.get("description")).strip(),
                        status=first_non_empty(
                            arg_string(item.get("status")),
                            arg_string(item.get("type")),
                            "ready",
                        ),
                        doc_count=doc_count,
                    )
                )
        elif isinstance(v, dict):
            for key in (
                "knowledge_bases",
                "sources",
                "datasets",
                "spaces",
                "space_list",
                "items",
                "data",
            ):
                if key in v:
                    walk(v[key])

    walk(parsed)
    return out


def tool_schema_properties(schema: bytes | str | None) -> dict[str, Any] | None:
    if not schema:
        return None
    try:
        text = schema.decode("utf-8") if isinstance(schema, (bytes, bytearray)) else schema
        obj = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    props = obj.get("properties")
    return props if isinstance(props, dict) else None


def apply_scope_to_mcp_args(
    tool: Tool, args: dict[str, Any] | None, scope: SourceScope
) -> dict[str, Any]:
    cloned: dict[str, Any] = dict(args or {})
    allowed = scope.allowlist()
    if not allowed:
        if (scope.mode or "").strip() == "allowlist":
            raise ValueError("知识库范围为空")
        return cloned
    for single_key in ("source", "knowledge_base_id", "kb_id", "dataset_id", "space_id"):
        val = arg_string(cloned.get(single_key)).strip()
        if val != "" and not scope.allows(val):
            raise ValueError(f"知识库来源 {go_quote(val)} 不在当前授权范围内")
    has_array_arg = False
    for list_key in ("knowledge_base_ids", "sources", "dataset_ids", "space_ids"):
        if list_key in cloned:
            req = arg_string_list(cloned[list_key])
            filtered = scope.filter_ids(req)
            cloned[list_key] = filtered
            has_array_arg = True
    tool_name = (tool.name or "").strip()
    if (
        not has_array_arg
        and not knowledge_ref.is_knowledge_read_tool(tool_name)
        and tool_name != TOOL_GET_SOURCE
        and tool_name != WEKNORA_TOOL_LIST_DOCUMENTS
    ):
        props = tool_schema_properties(tool.input_schema)
        if props is not None:
            if "knowledge_base_ids" in props:
                cloned["knowledge_base_ids"] = allowed
            elif "dataset_ids" in props:
                cloned["dataset_ids"] = allowed
            elif "space_ids" in props:
                cloned["space_ids"] = allowed
            elif "sources" in props or tool_name == TOOL_SEARCH:
                cloned["sources"] = allowed
    return cloned


def filter_mcp_sources_json(raw: str, scope: SourceScope) -> str:
    try:
        root = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return raw
    if not isinstance(root, dict):
        return raw
    changed = False
    for key in ("knowledge_bases", "sources", "datasets", "spaces", "space_list"):
        arr = root.get(key)
        if not isinstance(arr, list):
            continue
        kept: list[Any] = []
        for item in arr:
            if isinstance(item, dict):
                sid = first_non_empty(
                    arg_string(item.get("id")).strip(),
                    arg_string(item.get("dataset_id")).strip(),
                    arg_string(item.get("space_id")).strip(),
                )
                if sid != "" and not scope.allows(sid):
                    continue
            kept.append(item)
        root[key] = kept
        changed = True
    if not changed:
        return raw
    try:
        return go_json_marshal(root, sort_keys=True)
    except (TypeError, ValueError):
        return raw


def is_knowledge_tool_may_write(tool: Tool) -> bool:
    hints = _parse_annotation_hints(tool.annotations)
    if hints is not None:
        destructive = hints.get("destructiveHint")
        if isinstance(destructive, bool) and destructive:
            return True
        read_only = hints.get("readOnlyHint")
        if isinstance(read_only, bool):
            return not read_only
    for tok in split_tool_name_tokens(tool.name or ""):
        if _WRITE_VERBS.get(tok):
            return True
    return False


_WRITE_VERBS = {
    verb: True
    for verb in (
        "create", "add", "insert", "append", "write",
        "edit", "update", "patch", "put", "set",
        "delete", "del", "remove", "rm", "drop",
        "move", "rename", "copy", "upload", "share",
        "grant", "revoke", "publish", "archive",
        "restore", "clear",
        "post", "send", "submit", "exec", "execute",
        "modify", "replace", "merge", "destroy", "purge",
        "upsert",
    )
}


def split_tool_name_tokens(name: str) -> list[str]:
    out: list[str] = []
    cur: list[str] = []

    def flush() -> None:
        if cur:
            out.append("".join(cur).lower())
            cur.clear()

    runes = list(name or "")
    for i, r in enumerate(runes):
        if r in (".", "_", "-", "/", ":") or r.isspace():
            flush()
            continue
        if r.isupper() and cur:
            prev = cur[-1]
            if prev.islower() or prev.isdigit() or prev.isupper() and i + 1 < len(runes) and runes[i + 1].islower():
                flush()
        cur.append(r)
    flush()
    return out


def _is_unauthorized(err: BaseException) -> bool:
    return isinstance(err, HTTPError) and err.status_code == 401


def _is_retryable_mcp_error(err: BaseException | None) -> bool:
    if err is None or isinstance(err, (asyncio.CancelledError, TimeoutError)):
        return False
    if isinstance(err, HTTPError):
        return err.status_code in (429, 502, 503, 504)
    if isinstance(err, EOFError):
        return True
    msg = str(err).lower()
    return "connection reset by peer" in msg or "broken pipe" in msg or "eof" in msg


def _mcp_retry_delay(attempt: int, err: BaseException) -> float:
    if isinstance(err, HTTPError):
        raw = (err.retry_after or "").strip()
        if raw:
            try:
                secs = int(raw)
            except ValueError:
                secs = 0
            if secs > 0:
                return float(min(secs, 5))
    base = mcp_retry_base_delay
    if base is None or base <= 0:
        base = MCP_RETRY_BASE_DELAY_DEFAULT
    return base if attempt == 0 else base * 3


class MCPConnector:
    def __init__(
        self,
        spec: ConnectorSpec,
        client: Any,
        secret: domain_models.KnowledgeConnectorSecret,
        resolve: Any = None,
    ) -> None:
        self.spec = spec
        self.client = client
        self.secret = secret
        self.resolve = resolve

    def type(self) -> str:
        return ConnectorTypeMCP

    def _tools_cache_key(self) -> str:
        allowed = sorted(self.spec.config.allowed_tools or [])
        return (
            f"u:{self.spec.owner_user_id}|{(self.spec.id or '').strip()}|"
            f"{(self.spec.endpoint or '').strip()}|"
            f"{_updated_at_unix_nano(self.spec.updated_at)}|{','.join(allowed)}"
        )

    async def tools(self, ctx: Any = None) -> list[Tool]:
        return await self._tools(ctx, False)

    async def _tools(self, ctx: Any, force_refresh: bool) -> list[Tool]:
        key = self._tools_cache_key()
        use_cache = is_reusable_mcp_connector_id(self.spec.id)
        if use_cache and not force_refresh:
            now = time.monotonic()
            entry = _mcp_tools_cache.get(key)
            if entry is not None and now < entry[1]:
                return list(entry[0])
            flight = _mcp_tools_inflight.get(key)
            if flight is not None:
                return list(await asyncio.shield(flight))
            loop = asyncio.get_running_loop()
            flight = loop.create_future()
            _mcp_tools_inflight[key] = flight
            try:
                tools = await self._fetch_tools_upstream(ctx)
            except BaseException as exc:
                _mcp_tools_inflight.pop(key, None)
                if not flight.done():
                    flight.set_exception(exc)
                # suppress "Future exception was never retrieved" when no waiters
                try:
                    flight.exception()
                except BaseException:
                    pass
                raise
            _mcp_tools_inflight.pop(key, None)
            _evict_expired_mcp_tools(time.monotonic())
            _mcp_tools_cache[key] = (list(tools), time.monotonic() + MCP_TOOLS_CACHE_TTL)
            if not flight.done():
                flight.set_result(list(tools))
            return list(tools)
        tools = await self._fetch_tools_upstream(ctx)
        if use_cache:
            _evict_expired_mcp_tools(time.monotonic())
            _mcp_tools_cache[key] = (list(tools), time.monotonic() + MCP_TOOLS_CACHE_TTL)
        return tools

    async def _fetch_tools_upstream(self, ctx: Any) -> list[Tool]:
        release = await acquire_connector_slot(
            ctx,
            self.spec.owner_user_id,
            self.spec.id,
            connector_max_concurrency(self.spec.config),
        )
        try:
            used, err = await self._sync_secret(ctx, False, "")
            if err is not None:
                raise self._auth_error(err)
            holder: dict[str, Any] = {"tools": []}

            async def invoke() -> None:
                try:
                    holder["tools"] = await self.client.list_tools_context()
                except Exception as list_err:
                    if self._can_refresh() and _is_unauthorized(list_err):
                        _, refresh_err = await self._sync_secret(ctx, True, used.token)
                        if refresh_err is not None:
                            raise refresh_err
                        holder["tools"] = await self.client.list_tools_context()
                    else:
                        raise

            try:
                await self._retry_read_only(ctx, invoke)
            except Exception as exc:
                log_knowledge_mcp_tools(self.spec, 0, 0, [], exc)
                raise self._auth_error(exc)
            all_tools: list[Tool] = holder["tools"]
            out: list[Tool] = []
            blocked: list[str] = []
            allow_set = build_allowed_tool_set(self.spec.config.allowed_tools)
            for t in all_tools:
                allowed, reason = describe_read_only_mcp_tool(t, allow_set)
                if allowed:
                    out.append(t)
                else:
                    blocked.append((t.name or "").strip() + "(" + reason + ")")
            log_knowledge_mcp_tools(self.spec, len(all_tools), len(out), blocked, None)
            return out
        finally:
            release()

    async def check(self, ctx: Any = None) -> CheckResult:
        started = time.monotonic()
        try:
            tools = await self._tools(ctx, True)
        except Exception as exc:
            return CheckResult(
                connector_id=self.spec.id,
                ok=False,
                error=str(self._auth_error(exc)),
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        latency = int((time.monotonic() - started) * 1000)
        names = [t.name for t in tools]
        try:
            sources = await self.list_sources(ctx)
        except Exception:
            sources = []
        return CheckResult(
            connector_id=self.spec.id,
            ok=True,
            latency_ms=latency,
            sources=sources,
            tools=names,
        )

    async def list_sources(self, ctx: Any = None) -> list[Source]:
        tools = await self.tools(ctx)
        source_tool = ""
        for candidate in (
            WEKNORA_TOOL_LIST_KNOWLEDGE_BASES,
            TOOL_LIST_SOURCES,
            "ragflow_list_datasets",
            "query_space_list",
        ):
            for t in tools:
                if t.name == candidate:
                    source_tool = candidate
                    break
            if source_tool:
                break
        if source_tool == "":
            return []
        try:
            text, _, _ = await self._call_tool_raw(ctx, source_tool, {}, True)
        except Exception as exc:
            raise self._safe_error(exc) from exc
        return parse_sources_from_mcp_text(text)

    async def call_tool(
        self, ctx: Any, tool: str, args: dict[str, Any], scope: SourceScope
    ) -> CallResult:
        tool_name = (tool or "").strip()
        tools = await self.tools(ctx)
        matched: Tool | None = None
        for t in tools:
            if t.name == tool_name:
                matched = t
                break
        if matched is None:
            raise apperr.new(
                apperr.Kind.FORBIDDEN, f"MCP 连接器未开放只读工具 {go_quote(tool_name)}"
            )
        try:
            call_args = apply_scope_to_mcp_args(matched, args, scope)
        except Exception as exc:
            raise apperr.new(apperr.Kind.FORBIDDEN, str(exc)) from exc
        started = time.monotonic()
        may_write = is_knowledge_tool_may_write(matched)
        try:
            text, structured, _ = await self._call_tool_raw(
                ctx, tool_name, call_args, not may_write
            )
        except Exception as call_err:
            auth_err = self._auth_error(call_err)
            res = CallResult(
                status=KnowledgeStatusUnavailable,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            log_knowledge_debug_call(
                self.spec, "upstream_mcp", tool_name, scope, call_args, res, auth_err
            )
            raise auth_err from call_err
        latency = int((time.monotonic() - started) * 1000)
        trimmed = (text or "").strip()
        if trimmed == "" and structured:
            trimmed = structured.decode("utf-8", errors="replace").strip()
        if scope.allowlist() and is_mcp_source_list_tool(tool_name):
            trimmed = filter_mcp_sources_json(trimmed, scope)
        trimmed = truncate_runes(trimmed, 32000)
        if trimmed.strip() == "":
            return CallResult(
                status=KnowledgeStatusEmpty,
                text=trimmed,
                citeable=not knowledge_ref.is_knowledge_catalog_tool(tool_name),
                latency_ms=latency,
            )
        rule = resolve_knowledge_tool_rule(self.spec.config.extra, tool_name)
        extract_input = trimmed
        if structured:
            extract_input = structured.decode("utf-8", errors="replace").strip()
        targets, evidences, is_json, json_list_count = extract_evidences_with_rule(
            extract_input, self.spec.id, rule
        )
        status = KnowledgeStatusHit
        hits = len(evidences)
        if is_json and json_list_count >= 0:
            hits = json_list_count
        elif not is_json and targets and hits == 0:
            hits = len(targets)
        if is_json and json_list_count == 0:
            status = KnowledgeStatusEmpty
            evidences = []
        elif not evidences and not knowledge_ref.is_knowledge_catalog_tool(tool_name):
            status = KnowledgeStatusUnstructured
        if knowledge_ref.is_knowledge_catalog_tool(tool_name):
            evidences = []
        res = CallResult(
            status=status,
            text=trimmed,
            hits=hits,
            targets=targets,
            evidences=evidences,
            citeable=not knowledge_ref.is_knowledge_catalog_tool(tool_name),
            latency_ms=latency,
        )
        log_knowledge_debug_call(
            self.spec, "upstream_mcp", tool_name, scope, call_args, res, None
        )
        return res

    async def _sync_secret(
        self, ctx: Any, force: bool, failed_token: str
    ) -> tuple[domain_models.KnowledgeConnectorSecret, Exception | None]:
        if self.resolve is None:
            return self.secret, None
        try:
            res = self.resolve(ctx, force, failed_token)
            if inspect.isawaitable(res):
                res = await res
        except Exception as exc:
            return self.secret, exc
        self.secret = res
        self.client.set_headers(mcp_connector_headers(self.spec.config, res))
        return res, None

    def _can_refresh(self) -> bool:
        return self.resolve is not None and (self.secret.refresh_token or "").strip() != ""

    async def _call_tool_raw(
        self, ctx: Any, name: str, args: dict[str, Any], retryable: bool
    ) -> tuple[str, bytes, Exception | None]:
        release = await acquire_connector_slot(
            ctx,
            self.spec.owner_user_id,
            self.spec.id,
            connector_max_concurrency(self.spec.config),
        )
        try:
            used, err = await self._sync_secret(ctx, False, "")
            if err is not None:
                raise self._auth_error(err)
            last_token = used.token
            state: dict[str, Any] = {"text": "", "structured": b""}

            async def invoke() -> None:
                nonlocal last_token
                try:
                    text, structured = await self.client.call_tool_structured_context(
                        name, args
                    )
                except Exception as call_err:
                    if self._can_refresh() and _is_unauthorized(call_err):
                        refreshed, refresh_err = await self._sync_secret(
                            ctx, True, last_token
                        )
                        if refresh_err is not None:
                            raise refresh_err
                        last_token = refreshed.token
                        text, structured = await self.client.call_tool_structured_context(
                            name, args
                        )
                    else:
                        raise
                state["text"] = text or ""
                state["structured"] = structured or b""

            if retryable:
                await self._retry_read_only(ctx, invoke)
            else:
                await invoke()
            return state["text"], state["structured"], None
        finally:
            release()

    async def _retry_read_only(self, ctx: Any, fn: Any) -> None:
        attempt = 0
        while True:
            try:
                await fn()
                return
            except asyncio.CancelledError:
                raise
            except Exception as err:
                if attempt >= MAX_CONNECTOR_RETRY_ATTEMPTS or not _is_retryable_mcp_error(err):
                    raise
                delay = _mcp_retry_delay(attempt, err)
                await asyncio.sleep(delay)
                attempt += 1

    def _auth_error(self, err: Exception | None) -> Exception | None:
        if err is None:
            return None
        if isinstance(err, apperr.AppError):
            return err
        return self._safe_error(err)

    def _safe_error(self, err: Exception | None) -> Exception | None:
        if err is None:
            return None
        msg = redact_secrets(str(err), self.spec.secret)
        msg = redact_secrets(msg, self.secret)
        if isinstance(err, (TimeoutError, asyncio.TimeoutError)) or "timed out" in str(err).lower():
            return apperr.new(apperr.Kind.UPSTREAM, "知识库 MCP 服务超时")
        if isinstance(err, HTTPError) and err.status_code == 429:
            return apperr.new(apperr.Kind.UPSTREAM, "上游知识库接口触发频率限制，请稍后重试")
        if "gateway HTTP 403:" in msg or "gateway HTTP 401:" in msg:
            return apperr.new(apperr.Kind.UPSTREAM, "知识库 MCP 服务拒绝访问")
        if isinstance(err, RPCError) and err.code == -32602:
            detail = redact_secrets((err.message or "").strip(), self.spec.secret)
            detail = redact_secrets(detail, self.secret)
            if detail and "http://" not in detail and "https://" not in detail:
                return apperr.new(
                    apperr.Kind.INVALID,
                    "知识库工具参数错误：" + truncate_runes(detail, 180),
                )
            return apperr.new(apperr.Kind.INVALID, "知识库工具参数错误")
        if isinstance(err, HTTPError) and err.status_code == 400:
            return apperr.new(apperr.Kind.INVALID, "知识库工具参数错误")
        if (
            msg.startswith("mcp tool ")
            and "http://" not in msg
            and "https://" not in msg
        ):
            return apperr.new(apperr.Kind.UPSTREAM, truncate_runes(msg.strip(), 200))
        return apperr.new(apperr.Kind.UPSTREAM, "知识库 MCP 服务不可用或调用失败")


def _evict_expired_mcp_tools(now: float) -> None:
    for key in [k for k, (_, exp) in _mcp_tools_cache.items() if now >= exp]:
        del _mcp_tools_cache[key]
    if len(_mcp_tools_cache) >= MCP_TOOLS_CACHE_MAX:
        _mcp_tools_cache.clear()


__all__ = [
    "DEFAULT_CONNECTOR_MAX_CONCUR",
    "MAX_CONNECTOR_RETRY_ATTEMPTS",
    "MCP_TOOLS_CACHE_MAX",
    "MCP_TOOLS_CACHE_TTL",
    "TOOL_FETCH",
    "TOOL_GET_SOURCE",
    "TOOL_LIST_SOURCES",
    "TOOL_SEARCH",
    "MCPConnector",
    "MCPFactory",
    "acquire_connector_slot",
    "apply_scope_to_mcp_args",
    "build_allowed_tool_set",
    "connector_max_concurrency",
    "describe_read_only_mcp_tool",
    "filter_mcp_sources_json",
    "get_or_create_mcp_client",
    "is_allowed_read_only_mcp_tool",
    "is_knowledge_tool_may_write",
    "is_mcp_source_list_tool",
    "is_reusable_mcp_connector_id",
    "mcp_connector_headers",
    "mcp_retry_base_delay",
    "new_mcp_factory",
    "parse_sources_from_mcp_text",
    "reset_mcp_tools_cache_for_test",
    "split_tool_name_tokens",
    "tool_schema_properties",
]