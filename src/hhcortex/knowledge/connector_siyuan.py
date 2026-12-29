"""SiYuan (思源笔记) knowledge connector."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any

from hhcortex import apperr
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    ConnectorAuthAPIKey,
    ConnectorTypeSiYuan,
    KnowledgeStatusEmpty,
    KnowledgeStatusHit,
    KnowledgeStatusUnavailable,
)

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
    NATIVE_DEFAULT_TIMEOUT,
    NATIVE_MAX_ERROR_BYTES,
    NATIVE_MAX_RESPONSE_BYTES,
    NativeReadDocParams,
    arg_string,
    build_list_kbs_result,
    build_read_document_result,
    extract_read_doc_id,
    extract_search_kb_ids,
    go_json_marshal,
    native_read_only_tool_definitions,
    native_read_only_tool_names,
    new_native_http_client,
    normalize_extra_map,
    paginate_slice,
    strip_token_prefix,
    validate_native_base_url,
)
from .crypto import redact_secrets
from .debug_log import log_knowledge_debug_call
from .evidence import MAX_KNOWLEDGE_READ_TARGETS, arg_int, clip_catalog_text

SIYUAN_META_TTL = 60.0


def _meta() -> domain_models.ConnectorTypeMeta:
    return domain_models.ConnectorTypeMeta(
        type=ConnectorTypeSiYuan,
        name="思源笔记（SiYuan）",
        description="通过思源内置内核 API（:6806）只读检索本地或局域网笔记本、块全文与 Markdown 原文",
        supports_sub_sources=True,
        default_auth_type=ConnectorAuthAPIKey,
        fields=[
            domain_models.ConnectorFieldSpec(
                key="endpoint",
                label="思源服务地址",
                kind="url",
                placeholder="http://127.0.0.1:6806",
                required=True,
                help="思源笔记服务地址；Docker 部署请开启思源「设置 → 关于 → 网络伺服」",
            ),
            domain_models.ConnectorFieldSpec(
                key="token",
                label="API Token",
                kind="secret",
                placeholder="填写思源 API Token（编辑留空则保留原密钥）",
                required=True,
                help="在思源笔记「设置 → 关于 → API token」复制，使用 Authorization: Token 鉴权",
                secret=True,
            ),
        ],
    )


class SiYuanFactory:
    def meta(self) -> domain_models.ConnectorTypeMeta:
        return _meta()

    def validate_and_normalize(
        self,
        endpoint: str,
        cfg: domain_models.KnowledgeConnectorConfig,
        secret: domain_models.KnowledgeConnectorSecret,
        has_existing_secret: bool,
    ) -> tuple[str, domain_models.KnowledgeConnectorConfig, domain_models.KnowledgeConnectorSecret]:
        normalized = validate_native_base_url(endpoint, "", "思源笔记")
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
        if (secret.token or "").strip() == "" and not has_existing_secret:
            raise apperr.new(apperr.Kind.INVALID, "请填写思源笔记 API Token")
        return normalized, cfg, secret

    def new(self, spec: ConnectorSpec) -> SiYuanConnector:
        base = validate_native_base_url(spec.endpoint, "", "思源笔记")
        tok = strip_token_prefix(spec.secret.token)
        if tok == "":
            raise apperr.new(apperr.Kind.INVALID, "思源笔记连接器缺少 API Token 凭据")
        timeout = NATIVE_DEFAULT_TIMEOUT
        if spec.config.timeout_sec > 0:
            timeout = float(spec.config.timeout_sec)
        client = new_native_http_client(timeout, base, False)
        new_secret = replace(spec.secret, token=tok)
        new_spec = replace(spec, endpoint=base, secret=new_secret)
        return SiYuanConnector(spec=new_spec, base_url=base, http=client)


def new_siyuan_factory() -> SiYuanFactory:
    return SiYuanFactory()


def strip_siyuan_highlight_tags(s: str) -> str:
    replacer = (
        ("<mark>", ""),
        ("</mark>", ""),
        ("<MARK>", ""),
        ("</MARK>", ""),
        ("<b>", ""),
        ("</b>", ""),
        ("<B>", ""),
        ("</B>", ""),
    )
    out = s or ""
    for old, new in replacer:
        out = out.replace(old, new)
    return out.strip()


class SiYuanConnector:
    def __init__(self, spec: ConnectorSpec, base_url: str, http: Any) -> None:
        self.spec = spec
        self.base_url = base_url
        self.http = http
        self.nb_names: dict[str, str] | None = None
        self.nb_names_expires = 0.0

    def type(self) -> str:
        return ConnectorTypeSiYuan

    async def tools(self, ctx: Any = None) -> list[Any]:
        return native_read_only_tool_definitions()

    async def _do_post(self, path_str: str, payload: Any) -> Any:
        body = go_json_marshal(payload, sort_keys=True).encode("utf-8")
        headers = {
            "Authorization": "Token " + self.spec.secret.token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            resp = await self.http.request(
                "POST",
                self.base_url + path_str,
                headers=headers,
                content=body,
                follow_redirects=True,
            )
        except Exception as exc:
            raise RuntimeError(
                f"思源笔记请求失败：{redact_secrets(str(exc), self.spec.secret)}"
            ) from exc

        if resp.status_code < 200 or resp.status_code >= 300:
            raw_err = resp.content[:NATIVE_MAX_ERROR_BYTES] if resp.content else b""
            msg = redact_secrets(
                clip_text(raw_err.decode("utf-8", errors="replace").strip(), 240),
                self.spec.secret,
            )
            if resp.status_code in (401, 403):
                raise apperr.new(
                    apperr.Kind.UPSTREAM, "思源笔记鉴权失败，请核对 API Token"
                )
            if msg == "":
                msg = f"{resp.status_code} {resp.reason_phrase}".strip()
            raise RuntimeError(f"思源笔记 HTTP {resp.status_code}: {msg}")

        raw = resp.content[:NATIVE_MAX_RESPONSE_BYTES] if resp.content else b""
        try:
            env = json.loads(raw)
            if not isinstance(env, dict):
                raise ValueError(
                    "json: cannot unmarshal into Go value of type struct"
                )
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                f"思源笔记 {path_str} 返回无法解析："
                f"{redact_secrets(clip_text(raw.decode('utf-8', errors='replace'), 200), self.spec.secret)}"
            ) from exc

        code = env.get("code", 0)
        if isinstance(code, bool) or not isinstance(code, int):
            try:
                code = int(code)
            except (TypeError, ValueError):
                code = 0
        if code != 0:
            msg = redact_secrets(
                str(env.get("msg") or "").strip(), self.spec.secret
            )
            low = msg.lower()
            if code == -1 and (
                "auth" in low
                or "token" in low
                or "鉴权" in msg
                or "权限" in msg
            ):
                raise RuntimeError(f"思源笔记鉴权失败，请检查 API Token（{msg}）")
            if msg == "":
                msg = f"code={code}"
            raise RuntimeError(f"思源笔记接口 {path_str} 返回错误（code={code}）：{msg}")

        data = env.get("data")
        if data is None:
            return None
        return data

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
            tools=native_read_only_tool_names(),
        )

    async def list_sources(self, ctx: Any = None) -> list[Source]:
        data = await self._do_post("/api/notebook/lsNotebooks", {})
        notebooks = data.get("notebooks") if isinstance(data, dict) else None
        if not isinstance(notebooks, list):
            notebooks = []
        out: list[Source] = []
        names: dict[str, str] = {}
        for nb in notebooks:
            if not isinstance(nb, dict):
                continue
            nb_id = str(nb.get("id") or "")
            if bool(nb.get("closed")) or nb_id.strip() == "":
                continue
            nb_name = str(nb.get("name") or "")
            display = first_non_empty(nb_name, nb_id)
            out.append(Source(id=nb_id, name=display, status="ready"))
            names[nb_id] = display
        self.nb_names = names
        self.nb_names_expires = time.monotonic() + SIYUAN_META_TTL
        return out

    async def _cached_notebook_names(self, ctx: Any) -> dict[str, str]:
        now = time.monotonic()
        if self.nb_names is not None and now < self.nb_names_expires:
            return dict(self.nb_names)
        try:
            sources = await self.list_sources(ctx)
        except Exception:
            return {}
        return {s.id: s.name for s in sources}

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
                self.spec, "upstream_siyuan", (tool or "").strip(), scope, args,
                CallResult(latency_ms=int((time.monotonic() - started) * 1000)), exc,
            )
            raise
        if res.latency_ms == 0:
            res.latency_ms = int((time.monotonic() - started) * 1000)
        log_knowledge_debug_call(
            self.spec, "upstream_siyuan", (tool or "").strip(), scope, args, res, None
        )
        return res

    async def _call_tool_inner(
        self, ctx: Any, tool: str, args: dict[str, Any], scope: SourceScope
    ) -> CallResult:
        tool = (tool or "").strip()
        if tool == "list_knowledge_bases":
            started = time.monotonic()
            try:
                sources = await self.list_sources(ctx)
            except Exception as exc:
                _attach_result(exc, CallResult(status=KnowledgeStatusUnavailable,
                                               latency_ms=int((time.monotonic() - started) * 1000)))
                raise
            return build_list_kbs_result(sources, scope, started)
        if tool == "list_documents":
            kb_id = arg_string(args.get("knowledge_base_id")).strip()
            keyword = arg_string(args.get("keyword")).strip()
            page = arg_int(args.get("page"), 1)
            page_size = arg_int(args.get("page_size"), 20)
            return await self._exec_list_docs(ctx, kb_id, keyword, page, page_size, scope)
        if tool == "search_knowledge":
            query = arg_string(args.get("query")).strip()
            if query == "":
                raise apperr.new(apperr.Kind.INVALID, "query 不能为空")
            req_ids = extract_search_kb_ids(args)
            limit = arg_int(args.get("limit"), 10)
            return await self._exec_search(ctx, query, req_ids, limit, scope)
        if tool == "read_document":
            doc_id = extract_read_doc_id(args)
            offset = arg_int(args.get("offset"), 0)
            limit = arg_int(args.get("limit"), 20)
            query = arg_string(args.get("query")).strip()
            return await self._exec_read_doc(ctx, doc_id, offset, limit, query, scope)
        raise apperr.new(
            apperr.Kind.INVALID,
            f"思源笔记连接器不支持只读工具 {go_quote(tool)}",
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
        started = time.monotonic()
        data = await self._do_post(
            "/api/filetree/listDocsByPath",
            {"notebook": kb_id, "path": "/", "maxListCount": 200},
        )
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list):
            files = []
        kw_low = keyword.lower()
        filtered: list[dict[str, Any]] = []
        for f in files:
            if not isinstance(f, dict):
                continue
            f_id = str(f.get("id") or "")
            title = str(f.get("name") or "").strip()
            title = title.removesuffix(".sy")
            if title == "":
                title = f_id
            if kw_low != "" and kw_low not in title.lower():
                continue
            item: dict[str, Any] = {
                "id": f_id,
                "knowledge_id": f_id,
                "knowledge_base_id": kb_id,
                "title": title,
            }
            path = str(f.get("path") or "")
            if path:
                item["path"] = path
            filtered.append(item)
        paged, total, page, page_size = paginate_slice(filtered, page, page_size)
        status = KnowledgeStatusHit if paged else KnowledgeStatusEmpty
        targets: list[str] = []
        for doc in paged:
            if len(targets) >= MAX_KNOWLEDGE_READ_TARGETS:
                break
            lbl = clip_catalog_text(first_non_empty(doc["title"], doc["id"]), 120)
            if lbl:
                targets.append(lbl)
        raw = go_json_marshal(
            {
                "documents": paged,
                "total": total,
                "page": page,
                "pageSize": page_size,
            },
            sort_keys=True,
        )
        return CallResult(
            status=status,
            text=raw,
            hits=len(paged),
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
        nb_names = await self._cached_notebook_names(ctx)
        req_body: dict[str, Any] = {
            "query": query,
            "method": 0,
            "types": {
                "document": True,
                "heading": True,
                "paragraph": True,
                "codeBlock": True,
                "listItem": True,
                "table": True,
                "blockquote": True,
            },
            "page": 1,
            "pageSize": 20,
        }
        if scoped_ids:
            req_body["paths"] = scoped_ids
        data = await self._do_post("/api/search/fullTextSearchBlock", req_body)
        blocks = data.get("blocks") if isinstance(data, dict) else None
        if not isinstance(blocks, list):
            blocks = []

        results: list[dict[str, Any]] = []
        evidences: list[domain_models.KnowledgeEvidence] = []
        targets: list[str] = []
        seen_target: set[str] = set()
        for blk in blocks:
            if len(results) >= limit:
                break
            if not isinstance(blk, dict):
                continue
            box = str(blk.get("box") or "").strip()
            if not scope.allows(box):
                continue
            if scoped_ids and box not in scoped_ids:
                continue
            snippet = str(blk.get("markdown") or "").strip()
            if snippet == "":
                snippet = strip_siyuan_highlight_tags(str(blk.get("content") or ""))
            block_id = str(blk.get("id") or "")
            doc_id = first_non_empty(str(blk.get("rootID") or ""), block_id)
            title = str(blk.get("hPath") or "").strip()
            title = title.removeprefix("/")
            title = first_non_empty(
                title,
                strip_siyuan_highlight_tags(str(blk.get("fContent") or "")),
                doc_id,
            )
            source_name = nb_names.get(box, "")
            item: dict[str, Any] = {"source": box}
            if source_name:
                item["source_name"] = source_name
            item["knowledge_id"] = doc_id
            if block_id:
                item["block_id"] = block_id
            if title:
                item["title"] = title
            item["snippet"] = clip_text(snippet, 500)
            results.append(item)
            locator = ""
            if block_id != "" and block_id != doc_id:
                locator = "block " + block_id
            ev = domain_models.KnowledgeEvidence(
                connection_id=self.spec.id,
                source_id=box,
                source_name=clip_catalog_text(source_name, 120),
                document_id=doc_id,
                title=clip_catalog_text(title, 120),
                locator=locator,
            )
            evidences.append(ev)
            lbl = clip_catalog_text(first_non_empty(ev.title, ev.document_id), 120)
            if lbl and lbl not in seen_target and len(targets) < MAX_KNOWLEDGE_READ_TARGETS:
                seen_target.add(lbl)
                targets.append(lbl)
        status = KnowledgeStatusHit if results else KnowledgeStatusEmpty
        raw = go_json_marshal(
            {
                "query": query,
                "mode": "fulltext",
                "status": status,
                "results": results,
            },
            sort_keys=True,
        )
        return CallResult(
            status=status,
            text=raw,
            hits=len(results),
            targets=targets,
            evidences=evidences,
            citeable=True,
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
        started = time.monotonic()
        block_info = await self._do_post("/api/block/getBlockInfo", {"id": doc_id})
        if not isinstance(block_info, dict):
            block_info = {}
        box = str(block_info.get("box") or "").strip()
        if not scope.allows(box):
            raise apperr.new(
                apperr.Kind.FORBIDDEN,
                f"文档 {go_quote(doc_id)} 所属笔记本 {go_quote(box)} 不在当前授权范围内",
            )
        target_id = first_non_empty(str(block_info.get("rootID") or ""), doc_id)
        exported = await self._do_post("/api/export/exportMdContent", {"id": target_id})
        if not isinstance(exported, dict):
            exported = {}
        nb_names = await self._cached_notebook_names(ctx)
        title = first_non_empty(
            str(exported.get("hPath") or ""), str(block_info.get("hPath") or "")
        ).strip()
        title = title.removeprefix("/")
        return build_read_document_result(
            NativeReadDocParams(
                connection_id=self.spec.id,
                source_id=box,
                source_name=nb_names.get(box, ""),
                document_id=target_id,
                title=first_non_empty(title, target_id),
                content=str(exported.get("content") or ""),
                offset=offset,
                limit=limit,
                query=query,
                started=started,
            )
        )


def _attach_result(err: Exception, result: CallResult) -> None:
    try:
        err.result = result  # type: ignore[attr-defined]
    except Exception:
        pass


__all__ = [
    "SIYUAN_META_TTL",
    "SiYuanConnector",
    "SiYuanFactory",
    "new_siyuan_factory",
    "strip_siyuan_highlight_tags",
]