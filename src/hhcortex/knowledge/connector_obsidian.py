"""Obsidian Local REST API knowledge connector."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

from hhcortex import apperr
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    ConnectorAuthBearer,
    ConnectorTypeObsidian,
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
    is_local_or_private_host,
    native_read_only_tool_definitions,
    native_read_only_tool_names,
    new_native_http_client,
    normalize_extra_map,
    paginate_slice,
    parse_bool_extra,
    strip_token_prefix,
    validate_native_base_url,
)
from .crypto import redact_secrets
from .debug_log import log_knowledge_debug_call
from .evidence import MAX_KNOWLEDGE_READ_TARGETS, arg_int, clip_catalog_text

OBSIDIAN_ROOT_SOURCE_ID = "__root__"
OBSIDIAN_ROOT_SOURCE_NAME = "Vault 根目录文档"
OBSIDIAN_MAX_LIST_DEPTH = 3
OBSIDIAN_MAX_LIST_DOCS = 200


def _meta() -> domain_models.ConnectorTypeMeta:
    return domain_models.ConnectorTypeMeta(
        type=ConnectorTypeObsidian,
        name="Obsidian 本地知识库",
        description="通过 Local REST API 插件只读检索 Obsidian Vault 目录、笔记全文与标签元数据",
        supports_sub_sources=True,
        default_auth_type=ConnectorAuthBearer,
        fields=[
            domain_models.ConnectorFieldSpec(
                key="endpoint",
                label="Local REST API 地址",
                kind="url",
                placeholder="https://127.0.0.1:27124",
                required=True,
                help="Local REST API 地址（HTTPS 默认 27124，HTTP 默认 27123；Docker 部署需在插件设置绑定 0.0.0.0）",
            ),
            domain_models.ConnectorFieldSpec(
                key="token",
                label="API Key",
                kind="secret",
                placeholder="填写 Local REST API Key（编辑留空则保留原密钥）",
                required=True,
                help="在 Obsidian「设置 → Local REST API → Copy API Key」获取",
                secret=True,
            ),
            domain_models.ConnectorFieldSpec(
                key="tlsInsecureSkipVerify",
                label="信任本地自签名证书（true/false）",
                kind="text",
                placeholder="true",
                required=False,
                help="默认 true（仅对本地/内网地址生效），用于直连插件默认的 27124 自签名 HTTPS 端口",
            ),
        ],
    )


def resolve_obsidian_skip_tls(endpoint: str, extra: dict[str, str] | None) -> bool:
    extra = extra or {}
    try:
        u = urlsplit((endpoint or "").strip())
    except ValueError:
        return False
    if (u.scheme or "").lower() != "https":
        return False
    if (extra.get("tlsInsecureSkipVerify") or "").strip() != "":
        return parse_bool_extra(extra, "tlsInsecureSkipVerify", False)
    return is_local_or_private_host(u.hostname or "")


class ObsidianFactory:
    def meta(self) -> domain_models.ConnectorTypeMeta:
        return _meta()

    def validate_and_normalize(
        self,
        endpoint: str,
        cfg: domain_models.KnowledgeConnectorConfig,
        secret: domain_models.KnowledgeConnectorSecret,
        has_existing_secret: bool,
    ) -> tuple[str, domain_models.KnowledgeConnectorConfig, domain_models.KnowledgeConnectorSecret]:
        normalized = validate_native_base_url(endpoint, "", "Obsidian")
        cfg = replace(cfg)
        secret = replace(secret)
        if cfg.timeout_sec < 0 or cfg.timeout_sec > 300:
            raise apperr.new(apperr.Kind.INVALID, "超时时间须在 0~300 秒之间")
        cfg.headers = normalize_header_map(cfg.headers) or {}
        cfg.default_sources = clean_list(cfg.default_sources)
        cfg.extra = normalize_extra_map(cfg.extra) or {}

        skip_tls = resolve_obsidian_skip_tls(normalized, cfg.extra)
        new_native_http_client(NATIVE_DEFAULT_TIMEOUT, normalized, skip_tls)

        secret.auth_type = first_non_empty((secret.auth_type or "").strip(), ConnectorAuthBearer)
        secret.token = strip_token_prefix(secret.token)
        secret.headers = normalize_header_map(secret.headers) or {}
        if (secret.token or "").strip() == "" and not has_existing_secret:
            raise apperr.new(apperr.Kind.INVALID, "请填写 Obsidian Local REST API Key")
        return normalized, cfg, secret

    def new(self, spec: ConnectorSpec) -> ObsidianConnector:
        base = validate_native_base_url(spec.endpoint, "", "Obsidian")
        tok = strip_token_prefix(spec.secret.token)
        if tok == "":
            raise apperr.new(apperr.Kind.INVALID, "Obsidian 连接器缺少 API Key 凭据")
        timeout = NATIVE_DEFAULT_TIMEOUT
        if spec.config.timeout_sec > 0:
            timeout = float(spec.config.timeout_sec)
        skip_tls = resolve_obsidian_skip_tls(base, spec.config.extra or {})
        client = new_native_http_client(timeout, base, skip_tls)
        new_secret = replace(spec.secret, token=tok)
        new_spec = replace(spec, endpoint=base, secret=new_secret)
        return ObsidianConnector(spec=new_spec, base_url=base, http=client)


def new_obsidian_factory() -> ObsidianFactory:
    return ObsidianFactory()


def clean_vault_rel_path(raw: str) -> tuple[str, str]:
    return clean_vault_path(raw, True)


def clean_vault_path(raw: str, require_markdown: bool) -> tuple[str, str]:
    raw = (raw or "").strip()
    if raw == "":
        raise apperr.new(apperr.Kind.INVALID, "文档路径不能为空")
    if "\\" in raw or "\x00" in raw:
        raise apperr.new(apperr.Kind.INVALID, "文档路径包含非法字符")
    trimmed = raw.removeprefix("/")
    cleaned: list[str] = []
    for seg in trimmed.split("/"):
        if seg == "" or seg == ".":
            continue
        if seg == "..":
            raise apperr.new(apperr.Kind.INVALID, "文档路径不允许包含 .. 穿越")
        if seg.startswith("."):
            raise apperr.new(apperr.Kind.INVALID, "文档路径不允许访问隐藏目录或文件")
        cleaned.append(seg)
    if not cleaned:
        raise apperr.new(apperr.Kind.INVALID, "文档路径不能为空")
    rel_path = "/".join(cleaned)
    if require_markdown and not rel_path.lower().endswith(".md"):
        raise apperr.new(apperr.Kind.INVALID, "Obsidian 连接器仅允许读取 .md 文档")
    top_source = OBSIDIAN_ROOT_SOURCE_ID if len(cleaned) == 1 else cleaned[0]
    return rel_path, top_source


def escape_vault_path(rel_path: str) -> str:
    if not rel_path:
        return ""
    return "/".join(quote(seg, safe="") for seg in rel_path.split("/"))


def _base_name(p: str) -> str:
    return p.rsplit("/", 1)[-1]


def _title_of(base: str) -> str:
    if "." in base:
        return base[: base.rfind(".")]
    return base


class ObsidianConnector:
    def __init__(self, spec: ConnectorSpec, base_url: str, http: Any) -> None:
        self.spec = spec
        self.base_url = base_url
        self.http = http

    def type(self) -> str:
        return ConnectorTypeObsidian

    async def tools(self, ctx: Any = None) -> list[Any]:
        return native_read_only_tool_definitions()

    async def _do_raw(
        self, method: str, path_str: str, accept: str
    ) -> tuple[bytes, str]:
        headers = {"Authorization": "Bearer " + self.spec.secret.token}
        headers["Accept"] = accept if accept else "application/json"
        try:
            resp = await self.http.request(
                method,
                self.base_url + path_str,
                headers=headers,
                follow_redirects=True,
            )
        except Exception as exc:
            raise RuntimeError(
                f"Obsidian 请求失败：{redact_secrets(str(exc), self.spec.secret)}"
            ) from exc
        if resp.status_code < 200 or resp.status_code >= 300:
            raw_err = resp.content[:NATIVE_MAX_ERROR_BYTES] if resp.content else b""
            msg = redact_secrets(
                clip_text(raw_err.decode("utf-8", errors="replace").strip(), 240),
                self.spec.secret,
            )
            if resp.status_code in (401, 403):
                raise apperr.new(
                    apperr.Kind.UPSTREAM,
                    "Obsidian API Key 鉴权失败，请核对 Local REST API 插件密钥",
                )
            if msg == "":
                msg = f"{resp.status_code} {resp.reason_phrase}".strip()
            raise RuntimeError(f"Obsidian HTTP {resp.status_code}: {msg}")
        raw = resp.content[:NATIVE_MAX_RESPONSE_BYTES] if resp.content else b""
        return raw, resp.headers.get("content-type", "")

    async def _do_json(
        self, method: str, path_str: str, accept: str, out: Any = None
    ) -> Any:
        raw, _ = await self._do_raw(method, path_str, accept)
        if out is not None and len(raw) > 0:
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeDecodeError) as exc:
                raise RuntimeError(
                    f"Obsidian {path_str} 返回无法解析："
                    f"{redact_secrets(clip_text(raw.decode('utf-8', errors='replace'), 200), self.spec.secret)}"
                ) from exc
            _populate(out, data)
            return out
        return None

    async def check(self, ctx: Any = None) -> CheckResult:
        started = time.monotonic()

        class StatusResp:
            authenticated: bool = False
            status: str = ""

        status_resp = StatusResp()
        try:
            await self._do_json("GET", "/", "", status_resp)
        except Exception as exc:
            return CheckResult(
                connector_id=self.spec.id,
                ok=False,
                error=redact_secrets(str(exc), self.spec.secret),
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        if not status_resp.authenticated:
            return CheckResult(
                connector_id=self.spec.id,
                ok=False,
                error="Obsidian API Key 鉴权未通过，请核对 Local REST API 插件密钥",
                latency_ms=int((time.monotonic() - started) * 1000),
            )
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
        files = await self._list_vault_dir(ctx, "")
        out: list[Source] = []
        has_root_markdown = False
        seen: set[str] = set()
        for entry in files:
            entry = entry.strip()
            if entry == "":
                continue
            if entry.endswith("/"):
                dir_name = entry[:-1]
                if dir_name == "" or dir_name.startswith(".") or dir_name in seen:
                    continue
                seen.add(dir_name)
                out.append(Source(id=dir_name, name=dir_name, status="ready"))
                continue
            if entry.lower().endswith(".md"):
                has_root_markdown = True
        out.sort(key=lambda s: s.name)
        if has_root_markdown:
            out.append(
                Source(
                    id=OBSIDIAN_ROOT_SOURCE_ID,
                    name=OBSIDIAN_ROOT_SOURCE_NAME,
                    status="ready",
                )
            )
        return out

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
                self.spec, "upstream_obsidian", (tool or "").strip(), scope, args,
                CallResult(latency_ms=int((time.monotonic() - started) * 1000)), exc,
            )
            raise
        if res.latency_ms == 0:
            res.latency_ms = int((time.monotonic() - started) * 1000)
        log_knowledge_debug_call(
            self.spec, "upstream_obsidian", (tool or "").strip(), scope, args, res, None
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
            f"Obsidian 连接器不支持只读工具 {go_quote(tool)}",
        )

    async def _list_vault_dir(self, ctx: Any, rel_dir: str) -> list[str]:
        endpoint = "/vault/"
        if rel_dir != "":
            endpoint = "/vault/" + escape_vault_path(rel_dir) + "/"

        class DirResp:
            files: list[str]

            def __init__(self) -> None:
                self.files = []

        resp = DirResp()
        await self._do_json("GET", endpoint, "", resp)
        files: list[str] = []
        for entry in resp.files or []:
            trimmed = (entry or "").strip()
            visible = trimmed != ""
            for segment in trimmed.rstrip("/").split("/"):
                if segment.startswith("."):
                    visible = False
                    break
            if visible:
                files.append(trimmed)
        return files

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

        paths: list[str] = []
        if kb_id == OBSIDIAN_ROOT_SOURCE_ID:
            entries = await self._list_vault_dir(ctx, "")
            for entry in entries:
                if not entry.endswith("/") and entry.lower().endswith(".md"):
                    paths.append(entry)
        else:
            clean_dir, _ = clean_vault_path(kb_id, False)
            await self._collect_vault_markdown(ctx, clean_dir, 1, paths)
        paths.sort()

        kw_low = keyword.lower()
        filtered: list[dict[str, Any]] = []
        for p in paths:
            base = _base_name(p)
            title = _title_of(base)
            if kw_low != "" and kw_low not in p.lower() and kw_low not in title.lower():
                continue
            filtered.append(
                {
                    "id": p,
                    "knowledge_id": p,
                    "knowledge_base_id": kb_id,
                    "title": title,
                    "file_name": base,
                }
            )
        paged, total, page, page_size = paginate_slice(filtered, page, page_size)
        status = KnowledgeStatusHit if paged else KnowledgeStatusEmpty
        targets: list[str] = []
        for doc in paged:
            if len(targets) >= MAX_KNOWLEDGE_READ_TARGETS:
                break
            lbl = clip_catalog_text(
                first_non_empty(doc["file_name"], doc["title"], doc["id"]), 120
            )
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

    async def _collect_vault_markdown(
        self, ctx: Any, dir_path: str, depth: int, out: list[str]
    ) -> None:
        if depth > OBSIDIAN_MAX_LIST_DEPTH or len(out) >= OBSIDIAN_MAX_LIST_DOCS:
            return
        entries = await self._list_vault_dir(ctx, dir_path)
        for entry in entries:
            if len(out) >= OBSIDIAN_MAX_LIST_DOCS:
                return
            entry = entry.strip()
            if entry == "":
                continue
            if entry.endswith("/"):
                sub = entry[:-1]
                if sub == "" or sub.startswith("."):
                    continue
                if depth < OBSIDIAN_MAX_LIST_DEPTH:
                    try:
                        await self._collect_vault_markdown(
                            ctx, dir_path + "/" + sub, depth + 1, out
                        )
                    except Exception:
                        pass
                continue
            if entry.lower().endswith(".md"):
                out.append(dir_path + "/" + entry)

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

        class Hits(list):
            pass

        hits: list[dict[str, Any]] = []
        search_path = (
            "/search/simple/?query=" + quote_plus(query) + "&contextLength=160"
        )

        raw, _ = await self._do_raw("POST", search_path, "")
        if raw:
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeDecodeError) as exc:
                raise RuntimeError(
                    f"Obsidian {search_path} 返回无法解析："
                    f"{redact_secrets(clip_text(raw.decode('utf-8', errors='replace'), 200), self.spec.secret)}"
                ) from exc
            if isinstance(data, list):
                hits = [h if isinstance(h, dict) else {} for h in data]

        results: list[dict[str, Any]] = []
        evidences: list[domain_models.KnowledgeEvidence] = []
        targets: list[str] = []
        seen_target: set[str] = set()
        for h in hits:
            if len(results) >= limit:
                break
            filename = str(h.get("filename") or "")
            try:
                rel_path, top_source = clean_vault_rel_path(filename)
            except Exception:
                continue
            if not scope.allows(top_source):
                continue
            if scoped_ids and top_source not in scoped_ids:
                continue
            contexts: list[str] = []
            for m in h.get("matches") or []:
                if isinstance(m, dict):
                    ctx_text = str(m.get("context") or "").strip()
                    if ctx_text:
                        contexts.append(ctx_text)
            snippet = clip_text("\n...\n".join(contexts), 500)
            file_name = _base_name(rel_path)
            title = _title_of(file_name)
            source_name = (
                OBSIDIAN_ROOT_SOURCE_NAME
                if top_source == OBSIDIAN_ROOT_SOURCE_ID
                else top_source
            )
            score = h.get("score")
            if not isinstance(score, (int, float)) or isinstance(score, bool):
                score = 0.0
            payload: dict[str, Any] = {"source": top_source}
            if source_name:
                payload["source_name"] = source_name
            payload["knowledge_id"] = rel_path
            if title:
                payload["title"] = title
            if file_name:
                payload["file_name"] = file_name
            payload["snippet"] = snippet
            if score != 0:
                payload["score"] = score
            results.append(payload)
            ev = domain_models.KnowledgeEvidence(
                connection_id=self.spec.id,
                source_id=top_source,
                source_name=clip_catalog_text(source_name, 120),
                document_id=rel_path,
                title=clip_catalog_text(title, 120),
                file_name=clip_catalog_text(file_name, 120),
            )
            evidences.append(ev)
            lbl = clip_catalog_text(
                first_non_empty(ev.file_name, ev.title, ev.document_id), 120
            )
            if lbl and lbl not in seen_target and len(targets) < MAX_KNOWLEDGE_READ_TARGETS:
                seen_target.add(lbl)
                targets.append(lbl)

        status = KnowledgeStatusHit if results else KnowledgeStatusEmpty
        raw = go_json_marshal(
            {
                "query": query,
                "mode": "simple",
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
        rel_path, top_source = clean_vault_rel_path(doc_id)
        if not scope.allows(top_source):
            raise apperr.new(
                apperr.Kind.FORBIDDEN,
                f"文档 {go_quote(rel_path)} 所属目录 {go_quote(top_source)} 不在当前授权范围内",
            )
        started = time.monotonic()
        raw, content_type = await self._do_raw(
            "GET",
            "/vault/" + escape_vault_path(rel_path),
            "application/vnd.olrapi.note+json",
        )
        content = raw.decode("utf-8", errors="replace")
        extra_fields: dict[str, Any] | None = None
        if "json" in (content_type or "").lower():
            try:
                note = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                note = None
            if isinstance(note, dict):
                note_content = note.get("content")
                tags = note.get("tags")
                frontmatter = note.get("frontmatter")
                if (
                    (isinstance(note_content, str) and note_content != "")
                    or (isinstance(tags, list) and len(tags) > 0)
                    or (isinstance(frontmatter, dict) and len(frontmatter) > 0)
                ):
                    content = note_content if isinstance(note_content, str) else ""
                    if isinstance(tags, list) and len(tags) > 0:
                        extra_fields = {"tags": tags}
        file_name = _base_name(rel_path)
        title = _title_of(file_name)
        source_name = (
            OBSIDIAN_ROOT_SOURCE_NAME
            if top_source == OBSIDIAN_ROOT_SOURCE_ID
            else top_source
        )
        return build_read_document_result(
            NativeReadDocParams(
                connection_id=self.spec.id,
                source_id=top_source,
                source_name=source_name,
                document_id=rel_path,
                title=title,
                file_name=file_name,
                content=content,
                offset=offset,
                limit=limit,
                query=query,
                extra_fields=extra_fields or {},
                started=started,
            )
        )


def _populate(out: Any, data: Any) -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            if hasattr(out, k):
                setattr(out, k, v)
    # Generic dict target
    if isinstance(out, dict):
        out.update(data if isinstance(data, dict) else {})


def _attach_result(err: Exception, result: CallResult) -> None:
    try:
        err.result = result  # type: ignore[attr-defined]
    except Exception:
        pass


__all__ = [
    "OBSIDIAN_MAX_LIST_DEPTH",
    "OBSIDIAN_MAX_LIST_DOCS",
    "OBSIDIAN_ROOT_SOURCE_ID",
    "OBSIDIAN_ROOT_SOURCE_NAME",
    "ObsidianConnector",
    "ObsidianFactory",
    "clean_vault_path",
    "clean_vault_rel_path",
    "escape_vault_path",
    "new_obsidian_factory",
    "resolve_obsidian_skip_tls",
]