"""WeKnora knowledge connector."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from hhcortex import apperr
from hhcortex.domain import knowledge as domain_knowledge
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    ConnectorAuthAPIKey,
    ConnectorTypeWeKnora,
    KnowledgeStatusEmpty,
    KnowledgeStatusHit,
    KnowledgeStatusPartial,
    KnowledgeStatusUnavailable,
)
from hhcortex.mcpclient import Tool

from .connector import (
    CallResult,
    CheckResult,
    ConnectorSpec,
    Source,
    SourceScope,
    clean_list,
    clip_text,
    first_non_empty,
    go_quote,
    normalize_header_map,
)
from .connector_common import (
    arg_string,
    arg_string_list,
    go_json_marshal,
    new_native_http_client,
    normalize_extra_map,
    strip_token_prefix,
    validate_connector_endpoint_ip,
)
from .crypto import redact_secrets
from .debug_log import log_knowledge_debug_call
from .evidence import MAX_KNOWLEDGE_READ_TARGETS, arg_int, clip_catalog_text

WEKNORA_TOOL_LIST_KNOWLEDGE_BASES = "list_knowledge_bases"
WEKNORA_TOOL_SEARCH_KNOWLEDGE = "search_knowledge"
WEKNORA_TOOL_LIST_DOCUMENTS = "list_documents"
WEKNORA_TOOL_READ_DOCUMENT = "read_document"

WEKNORA_DEFAULT_TIMEOUT = 60.0
WEKNORA_MAX_ERROR_BYTES = 1 << 20
WEKNORA_MAX_RESPONSE_BYTES = 8 << 20
WEKNORA_MAX_REDIRECTS = 5
WEKNORA_SEARCH_CONC = 4
WEKNORA_META_TTL = 60.0


def _meta() -> domain_models.ConnectorTypeMeta:
    return domain_models.ConnectorTypeMeta(
        type=ConnectorTypeWeKnora,
        name="WeKnora 知识库",
        description="通过只读 REST API 接入个人或团队 WeKnora 实例（支持列子库、混合检索与分块原文读取）",
        supports_sub_sources=True,
        default_auth_type=ConnectorAuthAPIKey,
        fields=[
            domain_models.ConnectorFieldSpec(
                key="endpoint",
                label="WeKnora 服务地址",
                kind="url",
                placeholder="https://weknora.example.com",
                required=True,
                help="填写 WeKnora 基础地址（例如 http://host:8080，不能带查询参数）",
            ),
            domain_models.ConnectorFieldSpec(
                key="token",
                label="API Key",
                kind="secret",
                placeholder="填写 WeKnora API Key（编辑留空则保留原密钥）",
                required=True,
                help="使用 X-API-Key 请求头鉴权，保存后 AES-GCM 加密存储",
                secret=True,
            ),
        ],
    )


def validate_outbound_weknora_url(raw: str) -> str:
    raw = (raw or "").strip()
    if raw == "":
        raise apperr.new(apperr.Kind.INVALID, "WeKnora 服务地址不能为空")
    for ch in raw:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise apperr.new(apperr.Kind.INVALID, "WeKnora 地址包含非法控制字符")
    try:
        u = urlsplit(raw)
        # Trigger validation of malformed ports/brackets during URL parsing.
        _ = u.port
    except ValueError as exc:
        raise apperr.new(apperr.Kind.INVALID, "WeKnora 地址无法解析，请检查格式") from exc
    scheme = (u.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise apperr.new(apperr.Kind.INVALID, "WeKnora 地址必须是 http(s)://host 形式")
    if (u.netloc or "").strip() == "" or (u.hostname or "").strip() == "":
        raise apperr.new(apperr.Kind.INVALID, "WeKnora 地址缺少主机名")
    if u.username is not None or u.password is not None:
        raise apperr.new(apperr.Kind.INVALID, "WeKnora 地址不能内嵌账号密码")
    if u.query != "" or raw.endswith("?"):
        raise apperr.new(apperr.Kind.INVALID, "WeKnora 地址不能包含查询参数")
    s = raw.split("#", 1)[0]
    s = s.rstrip("/")
    s = s.removesuffix("/api/v1")
    s = s.rstrip("/")
    if s == "":
        raise apperr.new(apperr.Kind.INVALID, "WeKnora 服务地址不能为空")
    validate_connector_endpoint_ip(s, True, "WeKnora ")
    return s


class WeKnoraFactory:
    def meta(self) -> domain_models.ConnectorTypeMeta:
        return _meta()

    def validate_and_normalize(
        self,
        endpoint: str,
        cfg: domain_models.KnowledgeConnectorConfig,
        secret: domain_models.KnowledgeConnectorSecret,
        has_existing_secret: bool,
    ) -> tuple[str, domain_models.KnowledgeConnectorConfig, domain_models.KnowledgeConnectorSecret]:
        normalized = validate_outbound_weknora_url(endpoint)
        cfg = replace(cfg)
        secret = replace(secret)
        if cfg.timeout_sec < 0 or cfg.timeout_sec > 300:
            raise apperr.new(apperr.Kind.INVALID, "超时时间须在 0~300 秒之间")
        cfg.headers = normalize_header_map(cfg.headers) or {}
        cfg.default_sources = clean_list(cfg.default_sources)
        cfg.extra = normalize_extra_map(cfg.extra) or {}

        secret.auth_type = first_non_empty((secret.auth_type or "").strip(), ConnectorAuthAPIKey)
        secret.token = strip_token_prefix(secret.token)
        secret.headers = normalize_header_map(secret.headers) or {}
        if not domain_knowledge.has_credential(secret) and not has_existing_secret:
            raise apperr.new(apperr.Kind.INVALID, "请填写 WeKnora API Key")
        return normalized, cfg, secret

    def new(self, spec: ConnectorSpec) -> WeKnoraConnector:
        base = validate_outbound_weknora_url(spec.endpoint)
        if not domain_knowledge.has_credential(spec.secret):
            raise apperr.new(apperr.Kind.INVALID, "WeKnora 连接器缺少 API Key 凭据")
        timeout = WEKNORA_DEFAULT_TIMEOUT
        if spec.config.timeout_sec > 0:
            timeout = float(spec.config.timeout_sec)
        client = new_native_http_client(timeout, base, False)
        new_spec = replace(spec, endpoint=base)
        return WeKnoraConnector(spec=new_spec, base_url=base, http=client)


def new_weknora_factory() -> WeKnoraFactory:
    return WeKnoraFactory()


def weknora_read_only_tool_definitions() -> list[Tool]:
    read_only_ann = (
        b'{"readOnlyHint":true,"destructiveHint":false,"idempotentHint":true,"openWorldHint":false}'
    )
    return [
        Tool(
            name=WEKNORA_TOOL_LIST_KNOWLEDGE_BASES,
            description="List accessible knowledge bases with id, name, description and document count.",
            input_schema=b'{"type":"object","properties":{}}',
            annotations=read_only_ann,
        ),
        Tool(
            name=WEKNORA_TOOL_SEARCH_KNOWLEDGE,
            description="Hybrid search across authorized knowledge bases and return matching passages with document ids and titles.",
            input_schema=(
                b'{"type":"object","properties":{"query":{"type":"string","description":"Search question or'
                b' keywords"},"knowledge_base_ids":{"type":"array","items":{"type":"string"},'
                b'"description":"Optional knowledge base IDs to restrict search"},"limit":{"type":"integer",'
                b'"description":"Maximum passages to return (default 10, max 30)"}},"required":["query"]}'
            ),
            annotations=read_only_ann,
        ),
        Tool(
            name=WEKNORA_TOOL_LIST_DOCUMENTS,
            description="List documents inside one authorized knowledge base.",
            input_schema=(
                b'{"type":"object","properties":{"knowledge_base_id":{"type":"string","description":'
                b'"Knowledge base ID"},"keyword":{"type":"string","description":"Optional title filter"},'
                b'"page":{"type":"integer"},"page_size":{"type":"integer"}},"required":["knowledge_base_id"]}'
            ),
            annotations=read_only_ann,
        ),
        Tool(
            name=WEKNORA_TOOL_READ_DOCUMENT,
            description="Read a document's text chunks in order by knowledge_id.",
            input_schema=(
                b'{"type":"object","properties":{"knowledge_id":{"type":"string","description":"Document ID"},'
                b'"offset":{"type":"integer","description":"0-based chunk offset"},"limit":{"type":"integer",'
                b'"description":"Chunks per page (default 20, max 100)"},"query":{"type":"string",'
                b'"description":"Optional case-insensitive keywords to filter chunks"}},'
                b'"required":["knowledge_id"]}'
            ),
            annotations=read_only_ann,
        ),
    ]


def _parse_weknora_error_message(status: int, raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if text == "":
        try:
            import http as _http

            return _http.HTTPStatus(status).phrase
        except Exception:
            return ""
    try:
        env = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        return clip_text(text, 200)
    if isinstance(env, dict):
        err = env.get("error")
        if err is not None and (not isinstance(err, str) or err.strip() != "null"):
            if isinstance(err, str) and err.strip() != "":
                return clip_text(err, 300)
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
                if msg.strip() != "":
                    return clip_text(msg, 300)
        msg = str(env.get("message") or "")
        if msg.strip() != "":
            return clip_text(msg, 300)
    return clip_text(text, 200)


def _num(v: Any, default: float = 0.0) -> float:
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _int(v: Any, default: int = 0) -> int:
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _parse_kb(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        "id": str(value.get("id") or ""),
        "name": str(value.get("name") or ""),
        "description": str(value.get("description") or ""),
        "type": str(value.get("type") or ""),
        "knowledge_count": _int(value.get("knowledge_count"), 0),
    }


def _parse_document(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {
        "id": str(value.get("id") or ""),
        "knowledge_base_id": str(value.get("knowledge_base_id") or ""),
        "title": str(value.get("title") or ""),
        "type": str(value.get("type") or ""),
        "file_name": str(value.get("file_name") or ""),
        "file_type": str(value.get("file_type") or ""),
        "parse_status": str(value.get("parse_status") or ""),
    }
    for key in ("error_message", "created_at", "updated_at"):
        v = value.get(key)
        if isinstance(v, str) and v != "":
            out[key] = v
    return out


def _parse_search_hit(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        "id": str(value.get("id") or ""),
        "content": str(value.get("content") or ""),
        "knowledge_id": str(value.get("knowledge_id") or ""),
        "chunk_index": _int(value.get("chunk_index"), 0),
        "knowledge_title": str(value.get("knowledge_title") or ""),
        "knowledge_filename": str(value.get("knowledge_filename") or ""),
        "score": _num(value.get("score"), 0.0),
        "start_at": _int(value.get("start_at"), 0),
        "end_at": _int(value.get("end_at"), 0),
    }


def _parse_chunk(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        "id": str(value.get("id") or ""),
        "content": str(value.get("content") or ""),
        "chunk_index": _int(value.get("chunk_index"), 0),
        "start_at": _int(value.get("start_at"), 0),
        "end_at": _int(value.get("end_at"), 0),
    }


def _summarize_chunk_range(chunks: list[dict[str, Any]]) -> str:
    if not chunks:
        return ""
    min_idx = max_idx = chunks[0]["chunk_index"]
    for ch in chunks[1:]:
        idx = ch["chunk_index"]
        min_idx = min(min_idx, idx)
        max_idx = max(max_idx, idx)
    if min_idx == max_idx:
        return f"#chunk-{min_idx}"
    return f"#chunk-{min_idx}..#chunk-{max_idx}"


class WeKnoraConnector:
    def __init__(self, spec: ConnectorSpec, base_url: str, http: Any) -> None:
        self.spec = spec
        self.base_url = base_url
        self.http = http
        self._kb_names: dict[str, str] | None = None
        self._kb_names_expires = 0.0
        self._doc_meta: dict[str, tuple[dict[str, Any], float]] = {}

    def type(self) -> str:
        return ConnectorTypeWeKnora

    async def tools(self, ctx: Any = None) -> list[Any]:
        return weknora_read_only_tool_definitions()

    async def _do_json(
        self, method: str, path_str: str, payload: Any = None
    ) -> Any:
        body: bytes | None = None
        if payload is not None:
            body = go_json_marshal(payload, sort_keys=True).encode("utf-8")
        headers: dict[str, str] = {}
        for k, v in (self.spec.config.headers or {}).items():
            headers[k] = v
        for k, v in (self.spec.secret.headers or {}).items():
            headers[k] = v
        tok = (self.spec.secret.token or "").strip()
        if tok:
            headers["X-API-Key"] = tok
        tid = ((self.spec.config.extra or {}).get("tenantId") or "").strip()
        if tid:
            headers["X-Tenant-ID"] = tid
        headers["Accept"] = "application/json"
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            resp = await self.http.request(
                method,
                self.base_url + path_str,
                headers=headers,
                content=body,
                follow_redirects=True,
            )
        except Exception as exc:
            raise RuntimeError(
                redact_secrets(str(exc), self.spec.secret)
            ) from exc
        if resp.status_code < 200 or resp.status_code >= 300:
            raw_err = resp.content[:WEKNORA_MAX_ERROR_BYTES] if resp.content else b""
            raise RuntimeError(
                f"WeKnora HTTP {resp.status_code}: "
                f"{redact_secrets(_parse_weknora_error_message(resp.status_code, raw_err), self.spec.secret)}"
            )
        try:
            raw = resp.content[:WEKNORA_MAX_RESPONSE_BYTES] if resp.content else b""
        except Exception as exc:
            raise RuntimeError(
                f"WeKnora {path_str} 响应读取失败：{exc}"
            ) from exc
        if len(raw) == 0:
            return None
        try:
            return json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                f"WeKnora {path_str} 返回无法解析："
                f"{clip_text(raw.decode('utf-8', errors='replace'), 200)}"
            ) from exc

    async def check(self, ctx: Any = None) -> CheckResult:
        started = time.monotonic()
        try:
            sources = await self.list_sources(ctx)
        except Exception as exc:
            return CheckResult(
                connector_id=self.spec.id,
                ok=False,
                error=redact_secrets(str(exc), self.spec.secret),
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        return CheckResult(
            connector_id=self.spec.id,
            ok=True,
            latency_ms=int((time.monotonic() - started) * 1000),
            sources=sources,
            tools=[t.name for t in weknora_read_only_tool_definitions()],
        )

    async def _list_knowledge_bases(self) -> list[dict[str, Any]]:
        env = await self._do_json("GET", "/api/v1/knowledge-bases", None)
        data = env.get("data") if isinstance(env, dict) else None
        if not isinstance(data, list):
            return []
        return [_parse_kb(x) for x in data if isinstance(x, dict)]

    async def list_sources(self, ctx: Any = None) -> list[Source]:
        kbs = await self._list_knowledge_bases()
        return [
            Source(
                id=kb["id"],
                name=kb["name"],
                description=kb["description"],
                status=first_non_empty(kb["type"], "ready"),
                doc_count=kb["knowledge_count"],
            )
            for kb in kbs
        ]

    async def call_tool(
        self, ctx: Any, tool: str, args: dict[str, Any], scope: SourceScope
    ) -> CallResult:
        if args is None:
            args = {}
        started = time.monotonic()
        try:
            res = await self._call_tool_inner(ctx, tool, args, scope)
        except Exception as exc:
            log_knowledge_debug_call(
                self.spec, "upstream_weknora", (tool or "").strip(), scope, args,
                CallResult(latency_ms=int((time.monotonic() - started) * 1000)), exc,
            )
            raise
        if res.latency_ms == 0:
            res.latency_ms = int((time.monotonic() - started) * 1000)
        log_knowledge_debug_call(
            self.spec, "upstream_weknora", (tool or "").strip(), scope, args, res, None
        )
        return res

    async def _call_tool_inner(
        self, ctx: Any, tool: str, args: dict[str, Any], scope: SourceScope
    ) -> CallResult:
        name = (tool or "").strip()
        if name == WEKNORA_TOOL_LIST_KNOWLEDGE_BASES:
            return await self._exec_list_kbs(ctx, scope)
        if name == WEKNORA_TOOL_SEARCH_KNOWLEDGE:
            query = arg_string(args.get("query")).strip()
            if query == "":
                raise apperr.new(apperr.Kind.INVALID, "query 不能为空")
            req_ids = arg_string_list(args.get("knowledge_base_ids"))
            if not req_ids:
                req_ids = arg_string_list(args.get("sources"))
            if not req_ids:
                single = arg_string(args.get("knowledge_base_id")).strip()
                if single != "":
                    req_ids = [single]
            limit = arg_int(args.get("limit"), 10)
            return await self._exec_search(ctx, query, req_ids, limit, scope)
        if name == WEKNORA_TOOL_LIST_DOCUMENTS:
            kb_id = arg_string(args.get("knowledge_base_id")).strip()
            keyword = arg_string(args.get("keyword")).strip()
            page = arg_int(args.get("page"), 1)
            page_size = arg_int(args.get("page_size"), 20)
            return await self._exec_list_docs(ctx, kb_id, keyword, page, page_size, scope)
        if name == WEKNORA_TOOL_READ_DOCUMENT:
            doc_id = arg_string(args.get("knowledge_id")).strip()
            if doc_id == "":
                doc_id = arg_string(args.get("path")).strip()
            offset = arg_int(args.get("offset"), 0)
            limit = arg_int(args.get("limit"), 20)
            query = arg_string(args.get("query")).strip()
            return await self._exec_read_doc(ctx, doc_id, offset, limit, query, scope)
        raise apperr.new(
            apperr.Kind.INVALID,
            f"知识库连接器不支持只读工具 {go_quote(tool)}",
        )

    async def _exec_list_kbs(
        self, ctx: Any, scope: SourceScope
    ) -> CallResult:
        started = time.monotonic()
        try:
            kbs = await self._list_knowledge_bases()
        except Exception as exc:
            _attach_result(
                exc,
                CallResult(
                    status=KnowledgeStatusUnavailable,
                    latency_ms=int((time.monotonic() - started) * 1000),
                ),
            )
            raise
        kept: list[dict[str, Any]] = []
        targets: list[str] = []
        for kb in kbs:
            if not scope.allows(kb["id"]):
                continue
            kept.append(kb)
            if len(targets) < MAX_KNOWLEDGE_READ_TARGETS:
                label = first_non_empty(kb["name"], kb["id"])
                if label:
                    targets.append(label)
        status = KnowledgeStatusHit if kept else KnowledgeStatusEmpty
        raw = go_json_marshal(
            {"knowledge_bases": kept, "status": status}, sort_keys=True
        )
        return CallResult(
            status=status,
            text=raw,
            hits=len(kept),
            targets=targets,
            citeable=False,
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    async def _exec_search(
        self,
        ctx: Any,
        query: str,
        req_ids: list[str],
        limit: int,
        scope: SourceScope,
    ) -> CallResult:
        if limit <= 0 or limit > 30:
            limit = 10
        try:
            scoped_ids = scope.filter_ids(req_ids)
        except Exception as exc:
            raise apperr.new(apperr.Kind.FORBIDDEN, str(exc)) from exc
        started = time.monotonic()
        kb_names = await self._cached_kb_names(ctx)
        if not scoped_ids:
            scoped_ids = sorted(kb_names.keys())
        if not scoped_ids:
            raw = go_json_marshal(
                {
                    "query": query,
                    "mode": "hybrid",
                    "status": KnowledgeStatusEmpty,
                    "results": [],
                },
                sort_keys=True,
            )
            return CallResult(
                status=KnowledgeStatusEmpty,
                text=raw,
                citeable=True,
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        sem = asyncio.Semaphore(WEKNORA_SEARCH_CONC)

        async def run_one(kb_id: str) -> tuple[str, list[dict[str, Any]], str]:
            async with sem:
                try:
                    env = await self._do_json(
                        "POST",
                        "/api/v1/knowledge-bases/"
                        + quote(kb_id, safe="")
                        + "/hybrid-search",
                        {"query_text": query, "match_count": limit},
                    )
                except Exception as exc:
                    return kb_id, [], f"kb {kb_id}: {exc}"
                data = env.get("data") if isinstance(env, dict) else None
                hits: list[dict[str, Any]] = []
                if isinstance(data, list):
                    for item in data:
                        h = _parse_search_hit(item)
                        h["source_kb_id"] = kb_id
                        hits.append(h)
                return kb_id, hits, ""

        outcomes = await asyncio.gather(*(run_one(i) for i in scoped_ids))
        all_hits: list[dict[str, Any]] = []
        partial_errs: list[str] = []
        succeeded = 0
        for _, hits, err in outcomes:
            if err:
                partial_errs.append(err)
                continue
            succeeded += 1
            all_hits.extend(hits)
        latency = int((time.monotonic() - started) * 1000)
        if succeeded == 0 and partial_errs:
            warning = "；".join(partial_errs)
            err = apperr.new(apperr.Kind.UPSTREAM, "检索失败：" + partial_errs[0])
            _attach_result(
                err,
                CallResult(
                    status=KnowledgeStatusUnavailable,
                    warning=warning,
                    latency_ms=latency,
                ),
            )
            raise err
        all_hits.sort(
            key=lambda h: (
                -h["score"],
                h["source_kb_id"],
                h["knowledge_id"],
                h["chunk_index"],
            )
        )
        if len(all_hits) > limit:
            all_hits = all_hits[:limit]

        results: list[dict[str, Any]] = []
        evidences: list[domain_models.KnowledgeEvidence] = []
        targets: list[str] = []
        seen_target: set[str] = set()
        for h in all_hits:
            source_name = kb_names.get(h["source_kb_id"], "")
            file_name = h["knowledge_filename"].strip()
            title = first_non_empty(h["knowledge_title"], file_name, h["knowledge_id"])
            item: dict[str, Any] = {"source": h["source_kb_id"]}
            if source_name:
                item["source_name"] = source_name
            item["path"] = h["knowledge_id"]
            if title:
                item["title"] = title
            if file_name:
                item["file_name"] = file_name
            item["chunk_index"] = h["chunk_index"]
            item["start_line"] = h["start_at"]
            item["end_line"] = h["end_at"]
            item["snippet"] = h["content"]
            item["score"] = h["score"]
            results.append(item)
            ev = domain_models.KnowledgeEvidence(
                connection_id=self.spec.id,
                source_id=h["source_kb_id"],
                source_name=clip_catalog_text(source_name, 120),
                document_id=h["knowledge_id"],
                title=clip_catalog_text(title, 120),
                file_name=clip_catalog_text(file_name, 120),
                locator=f"#chunk-{h['chunk_index']}",
            )
            evidences.append(ev)
            lbl = clip_catalog_text(
                first_non_empty(ev.file_name, ev.title, ev.document_id), 120
            )
            if lbl and lbl not in seen_target and len(targets) < MAX_KNOWLEDGE_READ_TARGETS:
                seen_target.add(lbl)
                targets.append(lbl)

        status = KnowledgeStatusHit
        warning = ""
        if partial_errs:
            status = KnowledgeStatusPartial
            warning = "部分知识库检索失败，结果可能不完整：" + "；".join(partial_errs)
        elif not results:
            status = KnowledgeStatusEmpty
        body: dict[str, Any] = {
            "query": query,
            "mode": "hybrid",
            "status": status,
            "results": results,
        }
        if warning:
            body["warning"] = warning
        raw = go_json_marshal(body, sort_keys=True)
        return CallResult(
            status=status,
            text=raw,
            hits=len(results),
            warning=warning,
            targets=targets,
            evidences=evidences,
            citeable=True,
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    async def _exec_list_docs(
        self,
        ctx: Any,
        kb_id: str,
        keyword: str,
        page: int,
        page_size: int,
        scope: SourceScope,
    ) -> CallResult:
        if kb_id == "":
            raise apperr.new(apperr.Kind.INVALID, "knowledge_base_id 不能为空")
        if not scope.allows(kb_id):
            raise apperr.new(
                apperr.Kind.FORBIDDEN,
                f"知识库来源 {go_quote(kb_id)} 不在当前授权范围内",
            )
        if page <= 0:
            page = 1
        if page_size <= 0 or page_size > 100:
            page_size = 20
        started = time.monotonic()
        q: dict[str, str] = {"page": str(page), "page_size": str(page_size)}
        if keyword:
            q["keyword"] = keyword
        endpoint = (
            "/api/v1/knowledge-bases/"
            + quote(kb_id, safe="")
            + "/knowledge?"
            + urlencode(sorted(q.items()))
        )
        try:
            env = await self._do_json("GET", endpoint, None)
        except Exception as exc:
            _attach_result(
                exc,
                CallResult(
                    status=KnowledgeStatusUnavailable,
                    latency_ms=int((time.monotonic() - started) * 1000),
                ),
            )
            raise
        if not isinstance(env, dict):
            env = {}
        data = env.get("data")
        docs: list[dict[str, Any]] = []
        if isinstance(data, list):
            docs = [_parse_document(x) for x in data if isinstance(x, dict)]
        total = _int(env.get("total"), 0)
        status = KnowledgeStatusHit if docs else KnowledgeStatusEmpty
        targets: list[str] = []
        for doc in docs:
            if len(targets) >= MAX_KNOWLEDGE_READ_TARGETS:
                break
            label = clip_catalog_text(
                first_non_empty(doc["file_name"], doc["title"], doc["id"]), 120
            )
            if label:
                targets.append(label)
        raw = go_json_marshal(
            {
                "documents": docs,
                "total": total,
                "page": page,
                "pageSize": page_size,
            },
            sort_keys=True,
        )
        return CallResult(
            status=status,
            text=raw,
            hits=len(docs),
            targets=targets,
            citeable=False,
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    async def _exec_read_doc(
        self,
        ctx: Any,
        doc_id: str,
        offset: int,
        limit: int,
        query: str,
        scope: SourceScope,
    ) -> CallResult:
        if doc_id == "":
            raise apperr.new(apperr.Kind.INVALID, "knowledge_id 不能为空")
        offset = max(offset, 0)
        if limit <= 0 or limit > 100:
            limit = 20
        started = time.monotonic()
        doc_meta: dict[str, Any] = {}
        meta_err: Exception | None = None
        try:
            doc_meta = await self._get_doc_meta(doc_id)
        except Exception as exc:
            meta_err = exc
        if (scope.mode or "").strip() == "allowlist":
            if meta_err is not None:
                _attach_result(
                    meta_err,
                    CallResult(
                        status=KnowledgeStatusUnavailable,
                        latency_ms=int((time.monotonic() - started) * 1000),
                    ),
                )
                raise meta_err
            kb_id = (meta_err is None and (doc_meta.get("knowledge_base_id") or "")) or ""
            if not scope.allows(kb_id):
                raise apperr.new(
                    apperr.Kind.FORBIDDEN,
                    f"文档 {go_quote(doc_id)} 所属知识库 {go_quote(kb_id)} 不在当前授权范围内",
                )
        start_page = (offset // limit) + 1
        in_page_offset = offset % limit
        try:
            chunks1, total = await self._list_chunks(doc_id, start_page, limit)
        except Exception as exc:
            _attach_result(
                exc,
                CallResult(
                    status=KnowledgeStatusUnavailable,
                    latency_ms=int((time.monotonic() - started) * 1000),
                ),
            )
            raise
        collected: list[dict[str, Any]] = []
        if in_page_offset < len(chunks1):
            collected.extend(chunks1[in_page_offset:])
        if (
            len(collected) < limit
            and len(chunks1) == limit
            and (total <= 0 or offset + len(collected) < total)
        ):
            try:
                chunks2, _ = await self._list_chunks(doc_id, start_page + 1, limit)
            except Exception:
                chunks2 = []
            if chunks2:
                need = min(limit - len(collected), len(chunks2))
                collected.extend(chunks2[:need])
        if len(collected) > limit:
            collected = collected[:limit]
        qlow = (query or "").lower()
        if qlow:
            words = qlow.split()
            filtered: list[dict[str, Any]] = []
            for ch in collected:
                low = (ch.get("content") or "").lower()
                if all(w in low for w in words):
                    filtered.append(ch)
            collected = filtered
        status = KnowledgeStatusHit if collected else KnowledgeStatusEmpty
        kb_name = ""
        kb_id_meta = (doc_meta.get("knowledge_base_id") or "").strip()
        if kb_id_meta != "" and collected:
            kb_name = (await self._cached_kb_names(ctx)).get(kb_id_meta, "")
        title = first_non_empty(
            doc_meta.get("title") or "",
            doc_meta.get("file_name") or "",
            doc_id,
        )
        file_name = (doc_meta.get("file_name") or "").strip()
        payload: dict[str, Any] = {
            "knowledge_id": doc_id,
            "total": total,
            "offset": offset,
            "limit": limit,
            "chunks": collected,
            "title": title,
        }
        if file_name:
            payload["file_name"] = file_name
        if doc_meta.get("knowledge_base_id"):
            payload["knowledge_base_id"] = doc_meta["knowledge_base_id"]
        if kb_name:
            payload["knowledge_base_name"] = kb_name
        evidences: list[domain_models.KnowledgeEvidence] = []
        targets: list[str] = []
        if collected:
            locator = _summarize_chunk_range(collected)
            ev = domain_models.KnowledgeEvidence(
                connection_id=self.spec.id,
                source_id=(doc_meta.get("knowledge_base_id") or "").strip(),
                source_name=clip_catalog_text(kb_name, 120),
                document_id=doc_id,
                title=clip_catalog_text(title, 120),
                file_name=clip_catalog_text(file_name, 120),
                locator=locator,
            )
            evidences.append(ev)
            label = clip_catalog_text(
                first_non_empty(ev.file_name, ev.title, ev.document_id), 120
            )
            if label:
                targets.append(label)
        raw = go_json_marshal(payload, sort_keys=True)
        return CallResult(
            status=status,
            text=raw,
            hits=len(collected),
            targets=targets,
            evidences=evidences,
            citeable=True,
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    async def _cached_kb_names(self, ctx: Any) -> dict[str, str]:
        now = time.monotonic()
        if self._kb_names is not None and now < self._kb_names_expires:
            return self._kb_names
        try:
            kbs = await self._list_knowledge_bases()
        except Exception:
            return {}
        names: dict[str, str] = {}
        for kb in kbs:
            kid = kb["id"].strip()
            if kid:
                names[kid] = kb["name"].strip()
        self._kb_names = names
        self._kb_names_expires = now + WEKNORA_META_TTL
        return names

    async def _get_doc_meta(self, doc_id: str) -> dict[str, Any]:
        now = time.monotonic()
        entry = self._doc_meta.get(doc_id)
        if entry is not None and now < entry[1]:
            return entry[0]
        env = await self._do_json(
            "GET", "/api/v1/knowledge/" + quote(doc_id, safe=""), None
        )
        data = env.get("data") if isinstance(env, dict) else None
        doc = _parse_document(data)
        if len(self._doc_meta) >= 256:
            self._doc_meta = {}
        self._doc_meta[doc_id] = (doc, now + WEKNORA_META_TTL)
        return doc

    async def _list_chunks(
        self, doc_id: str, page: int, page_size: int
    ) -> tuple[list[dict[str, Any]], int]:
        endpoint = (
            f"/api/v1/chunks/{quote(doc_id, safe='')}?page={page}&page_size={page_size}"
        )
        env = await self._do_json("GET", endpoint, None)
        data = env.get("data") if isinstance(env, dict) else None
        chunks: list[dict[str, Any]] = []
        if isinstance(data, list):
            chunks = [_parse_chunk(x) for x in data if isinstance(x, dict)]
        total = _int(env.get("total"), 0) if isinstance(env, dict) else 0
        return chunks, total


def _attach_result(err: Exception, result: CallResult) -> None:
    try:
        err.result = result  # type: ignore[attr-defined]
    except Exception:
        pass


__all__ = [
    "WEKNORA_DEFAULT_TIMEOUT",
    "WEKNORA_MAX_ERROR_BYTES",
    "WEKNORA_MAX_REDIRECTS",
    "WEKNORA_MAX_RESPONSE_BYTES",
    "WEKNORA_META_TTL",
    "WEKNORA_SEARCH_CONC",
    "WEKNORA_TOOL_LIST_DOCUMENTS",
    "WEKNORA_TOOL_LIST_KNOWLEDGE_BASES",
    "WEKNORA_TOOL_READ_DOCUMENT",
    "WEKNORA_TOOL_SEARCH_KNOWLEDGE",
    "WeKnoraConnector",
    "WeKnoraFactory",
    "new_weknora_factory",
    "validate_outbound_weknora_url",
    "weknora_read_only_tool_definitions",
]