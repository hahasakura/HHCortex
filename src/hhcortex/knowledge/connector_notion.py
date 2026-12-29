"""Notion knowledge connector."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from typing import Any
from urllib.parse import quote, urlencode

from hhcortex import apperr
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    ConnectorAuthBearer,
    ConnectorTypeNotion,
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
    build_read_document_result,
    extract_keyword_snippet,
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

NOTION_DEFAULT_BASE_URL = "https://api.notion.com"
NOTION_API_VERSION = "2026-03-11"
NOTION_CACHE_TTL = 60.0
NOTION_MAX_429_RETRIES = 2
NOTION_MAX_RETRY_AFTER = 5.0
NOTION_MAX_BLOCK_PAGES = 3
NOTION_MAX_BLOCK_CHILD_REQS = 12
NOTION_SEARCH_PREVIEW_MAX = 5
NOTION_SEARCH_PREVIEW_CONC = 3


def _meta() -> domain_models.ConnectorTypeMeta:
    return domain_models.ConnectorTypeMeta(
        type=ConnectorTypeNotion,
        name="Notion 知识库",
        description="通过 Notion Internal Integration Token 只读检索已授权的页面、数据库与结构化块正文",
        supports_sub_sources=True,
        default_auth_type=ConnectorAuthBearer,
        fields=[
            domain_models.ConnectorFieldSpec(
                key="endpoint",
                label="Notion API 地址（可选）",
                kind="url",
                placeholder=NOTION_DEFAULT_BASE_URL,
                required=False,
                help="默认 https://api.notion.com，留空自动使用官方地址",
            ),
            domain_models.ConnectorFieldSpec(
                key="token",
                label="Integration Token",
                kind="secret",
                placeholder="ntn_...",
                required=True,
                help="填入 Notion Internal Integration Secret，并在目标页面右上角 ••• → Connections 添加该集成",
                secret=True,
            ),
        ],
    )


class NotionFactory:
    def meta(self) -> domain_models.ConnectorTypeMeta:
        return _meta()

    def validate_and_normalize(
        self,
        endpoint: str,
        cfg: domain_models.KnowledgeConnectorConfig,
        secret: domain_models.KnowledgeConnectorSecret,
        has_existing_secret: bool,
    ) -> tuple[str, domain_models.KnowledgeConnectorConfig, domain_models.KnowledgeConnectorSecret]:
        normalized = validate_native_base_url(endpoint, NOTION_DEFAULT_BASE_URL, "Notion")
        cfg = replace(cfg)
        secret = replace(secret)
        if cfg.timeout_sec < 0 or cfg.timeout_sec > 300:
            raise apperr.new(apperr.Kind.INVALID, "超时时间须在 0~300 秒之间")
        cfg.headers = normalize_header_map(cfg.headers) or {}
        cfg.default_sources = clean_list(cfg.default_sources)
        cfg.extra = normalize_extra_map(cfg.extra) or {}

        secret.auth_type = first_non_empty((secret.auth_type or "").strip(), ConnectorAuthBearer)
        secret.token = strip_token_prefix(secret.token)
        secret.headers = normalize_header_map(secret.headers) or {}
        if (secret.token or "").strip() == "" and not has_existing_secret:
            raise apperr.new(apperr.Kind.INVALID, "请填写 Notion Integration Token")
        return normalized, cfg, secret

    def new(self, spec: ConnectorSpec) -> NotionConnector:
        base = validate_native_base_url(spec.endpoint, NOTION_DEFAULT_BASE_URL, "Notion")
        tok = strip_token_prefix(spec.secret.token)
        if tok == "":
            raise apperr.new(apperr.Kind.INVALID, "Notion 连接器缺少 Integration Token 凭据")
        timeout = NATIVE_DEFAULT_TIMEOUT
        if spec.config.timeout_sec > 0:
            timeout = float(spec.config.timeout_sec)
        client = new_native_http_client(timeout, base, False)
        new_secret = replace(spec.secret, token=tok)
        new_spec = replace(spec, endpoint=base, secret=new_secret)
        return NotionConnector(spec=new_spec, base_url=base, http=client)


def new_notion_factory() -> NotionFactory:
    return NotionFactory()


def normalize_notion_id(raw: str) -> str:
    return (raw or "").strip().replace("-", "").lower()


def notion_scope_allows(scope: SourceScope, obj_id: str) -> bool:
    if (scope.mode or "").strip() != "allowlist":
        return True
    norm = normalize_notion_id(obj_id)
    if norm == "":
        return False
    for allowed in scope.allowlist():
        if normalize_notion_id(allowed) == norm:
            return True
    return False


def notion_filter_scope_ids(scope: SourceScope, requested: list[str]) -> list[str]:
    req = clean_list(requested)
    allowed = scope.allowlist()
    if not allowed:
        if (scope.mode or "").strip() == "allowlist":
            raise apperr.new(apperr.Kind.FORBIDDEN, "知识库范围为空")
        return [normalize_notion_id(i) for i in req]
    norm_allowed = [normalize_notion_id(i) for i in allowed]
    if not req:
        return norm_allowed
    out: list[str] = []
    for item in req:
        nid = normalize_notion_id(item)
        if nid not in norm_allowed:
            raise apperr.new(
                apperr.Kind.FORBIDDEN,
                f"知识库来源 {go_quote(item)} 不在当前授权范围内",
            )
        out.append(nid)
    return out


def _parent_id(obj: dict[str, Any]) -> str:
    parent = obj.get("parent")
    if not isinstance(parent, dict):
        return ""
    ptype = str(parent.get("type") or "")
    key = {
        "page_id": "page_id",
        "database_id": "database_id",
        "data_source_id": "data_source_id",
        "block_id": "block_id",
    }.get(ptype)
    if key is None:
        return ""
    return normalize_notion_id(str(parent.get(key) or ""))


def extract_notion_rich_text(items: Any) -> str:
    if not isinstance(items, list) or len(items) == 0:
        return ""
    parts: list[str] = []
    for rt in items:
        if isinstance(rt, dict):
            parts.append(str(rt.get("plain_text") or ""))
    return "".join(parts).strip()


def extract_notion_title(obj: dict[str, Any]) -> str:
    s = extract_notion_rich_text(obj.get("title"))
    if s:
        return s
    props = obj.get("properties")
    if isinstance(props, dict):
        for prop in props.values():
            if not isinstance(prop, dict):
                continue
            if prop.get("type") == "title":
                s = extract_notion_rich_text(prop.get("title"))
                if s:
                    return s
    return first_non_empty(str(obj.get("id") or ""), "Untitled")


def _parse_notion_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return value


def _parse_notion_block(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "id": str(value.get("id") or ""),
        "type": str(value.get("type") or ""),
        "has_children": bool(value.get("has_children")),
        "raw": value,
        "children": [],
    }


def _parse_retry_after(raw: str) -> float:
    raw = (raw or "").strip()
    try:
        sec = int(raw)
    except ValueError:
        return 1.0
    if sec > 0:
        d = float(sec)
        if d > NOTION_MAX_RETRY_AFTER:
            return NOTION_MAX_RETRY_AFTER
        return d
    return 1.0


def _parse_notion_error(raw: bytes, fallback: str) -> str:
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        body = None
    if isinstance(body, dict):
        msg = str(body.get("message") or "").strip()
        if msg:
            return msg
    s = raw.decode("utf-8", errors="replace").strip()
    if s:
        return clip_text(s, 240)
    return fallback


def _extract_block_rich_text(raw_payload: Any) -> str:
    if not raw_payload:
        return ""
    if not isinstance(raw_payload, dict):
        return ""
    return extract_notion_rich_text(raw_payload.get("rich_text"))


def render_single_notion_block(blk: dict[str, Any], indent: str) -> str:
    raw = blk.get("raw") or {}
    btype = blk.get("type") or ""
    raw_payload = raw.get(btype)
    if btype in ("heading_1", "heading_2", "heading_3"):
        txt = _extract_block_rich_text(raw_payload)
        if txt == "":
            return ""
        prefix = "# "
        if btype == "heading_2":
            prefix = "## "
        elif btype == "heading_3":
            prefix = "### "
        return indent + prefix + txt
    if btype == "paragraph":
        txt = _extract_block_rich_text(raw_payload)
        if txt == "":
            return ""
        return indent + txt
    if btype == "bulleted_list_item":
        txt = _extract_block_rich_text(raw_payload)
        if txt == "":
            return ""
        return indent + "- " + txt
    if btype == "numbered_list_item":
        txt = _extract_block_rich_text(raw_payload)
        if txt == "":
            return ""
        return indent + "1. " + txt
    if btype == "to_do":
        if not isinstance(raw_payload, dict):
            return ""
        txt = extract_notion_rich_text(raw_payload.get("rich_text"))
        if txt == "":
            return ""
        box = "[x] " if bool(raw_payload.get("checked")) else "[ ] "
        return indent + "- " + box + txt
    if btype in ("quote", "callout"):
        txt = _extract_block_rich_text(raw_payload)
        if txt == "":
            return ""
        return indent + "> " + txt
    if btype == "code":
        if not isinstance(raw_payload, dict):
            return ""
        code = extract_notion_rich_text(raw_payload.get("rich_text"))
        lang = str(raw_payload.get("language") or "").strip()
        if lang == "plain text":
            lang = ""
        return indent + "```" + lang + "\n" + code + "\n" + indent + "```"
    if btype == "table_row":
        if not isinstance(raw_payload, dict):
            return ""
        cells = raw_payload.get("cells")
        if not isinstance(cells, list) or len(cells) == 0:
            return ""
        cols = [extract_notion_rich_text(cell).replace("|", "\\|") for cell in cells]
        return indent + "| " + " | ".join(cols) + " |"
    if btype == "divider":
        return indent + "---"
    if btype == "toggle":
        txt = _extract_block_rich_text(raw_payload)
        if txt == "":
            return ""
        return indent + "- " + txt
    if btype in ("child_page", "child_database"):
        if isinstance(raw_payload, dict):
            title = str(raw_payload.get("title") or "").strip()
            if title:
                return indent + "- " + title
        return ""
    txt = _extract_block_rich_text(raw_payload)
    if txt == "":
        return ""
    return indent + txt


def notion_blocks_to_markdown(blocks: list[dict[str, Any]], depth: int) -> str:
    lines: list[str] = []
    indent = "  " * depth
    for blk in blocks:
        line = render_single_notion_block(blk, indent)
        if line != "":
            lines.append(line)
        children = blk.get("children") or []
        if children:
            sub = notion_blocks_to_markdown(children, depth + 1)
            if sub != "":
                lines.append(sub)
    return "\n".join(lines).strip()


class NotionConnector:
    def __init__(self, spec: ConnectorSpec, base_url: str, http: Any) -> None:
        self.spec = spec
        self.base_url = base_url
        self.http = http
        self._cache: dict[str, Any] | None = None

    def type(self) -> str:
        return ConnectorTypeNotion

    async def tools(self, ctx: Any = None) -> list[Any]:
        return native_read_only_tool_definitions()

    async def _do_json(
        self, method: str, path_str: str, payload: Any = None
    ) -> Any:
        body_bytes: bytes | None = None
        if payload is not None:
            body_bytes = go_json_marshal(payload, sort_keys=True).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + self.spec.secret.token,
            "Notion-Version": NOTION_API_VERSION,
            "Accept": "application/json",
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"

        for attempt in range(NOTION_MAX_429_RETRIES + 1):
            try:
                resp = await self.http.request(
                    method,
                    self.base_url + path_str,
                    headers=headers,
                    content=body_bytes,
                    follow_redirects=True,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"Notion 请求失败：{redact_secrets(str(exc), self.spec.secret)}"
                ) from exc

            if resp.status_code == 429 and attempt < NOTION_MAX_429_RETRIES:
                wait = _parse_retry_after(resp.headers.get("retry-after", ""))
                await asyncio.sleep(wait)
                continue

            if resp.status_code < 200 or resp.status_code >= 300:
                raw_err = resp.content[:NATIVE_MAX_ERROR_BYTES] if resp.content else b""
                msg = _parse_notion_error(
                    raw_err, f"{resp.status_code} {resp.reason_phrase}".strip()
                )
                msg = redact_secrets(msg, self.spec.secret)
                if resp.status_code == 401:
                    raise apperr.new(
                        apperr.Kind.UPSTREAM, "Notion Integration Token 无效，请核对密钥"
                    )
                if resp.status_code == 403:
                    raise apperr.new(
                        apperr.Kind.UPSTREAM,
                        "Notion 集成无权访问目标页面，请在页面右上角 ••• → Connections 关联该集成",
                    )
                raise RuntimeError(f"Notion HTTP {resp.status_code}: {msg}")

            try:
                raw = resp.content[:NATIVE_MAX_RESPONSE_BYTES] if resp.content else b""
            except Exception as exc:
                raise RuntimeError(
                    f"Notion {path_str} 响应读取失败：{redact_secrets(str(exc), self.spec.secret)}"
                ) from exc
            if len(raw) > 0:
                try:
                    return json.loads(raw)
                except (ValueError, UnicodeDecodeError) as exc:
                    raise RuntimeError(
                        f"Notion {path_str} 返回无法解析："
                        f"{redact_secrets(clip_text(raw.decode('utf-8', errors='replace'), 200), self.spec.secret)}"
                    ) from exc
            return None
        raise apperr.new(
            apperr.Kind.UPSTREAM, "Notion API 触发频控（429），请稍后重试"
        )

    async def check(self, ctx: Any = None) -> CheckResult:
        started = time.monotonic()
        try:
            me = await self._do_json("GET", "/v1/users/me", None)
            if me is not None and not isinstance(me, dict):
                raise RuntimeError(
                    f"Notion /v1/users/me 返回无法解析：{clip_text(json.dumps(me), 200)}"
                )
        except Exception as exc:
            return CheckResult(
                connector_id=self.spec.id,
                ok=False,
                error=redact_secrets(str(exc), self.spec.secret),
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

    async def _load_hierarchy(self, ctx: Any, force_refresh: bool) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._cache is not None
            and len(self._cache.get("root_by_id") or {}) > 0
            and now < self._cache.get("expires_at", 0.0)
        ):
            return self._cache
        resp = await self._do_json("POST", "/v1/search", {"page_size": 100})
        results = resp.get("results") if isinstance(resp, dict) else None
        if not isinstance(results, list):
            results = []
        visible: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for raw_obj in results:
            obj = _parse_notion_object(raw_obj)
            if not obj:
                continue
            if bool(obj.get("in_trash")) or bool(obj.get("archived")):
                continue
            nid = normalize_notion_id(str(obj.get("id") or ""))
            if nid == "":
                continue
            visible.append(obj)
            by_id[nid] = obj

        root_by_id: dict[str, str] = {}

        def resolve_root(nid: str, depth: int) -> str:
            if nid in root_by_id:
                return root_by_id[nid]
            obj = by_id.get(nid)
            if obj is None or depth > 12:
                return nid
            parent = obj.get("parent")
            if isinstance(parent, dict) and parent.get("type") == "workspace":
                root_by_id[nid] = nid
                return nid
            pid = _parent_id(obj)
            if pid == "":
                root_by_id[nid] = nid
                return nid
            if pid not in by_id:
                root_by_id[nid] = nid
                return nid
            r = resolve_root(pid, depth + 1)
            root_by_id[nid] = r
            return r

        root_set: set[str] = set()
        sources: list[Source] = []
        root_names: dict[str, str] = {}
        for obj in visible:
            nid = normalize_notion_id(str(obj.get("id") or ""))
            root = resolve_root(nid, 0)
            if root == nid and nid not in root_set:
                root_set.add(nid)
                title = extract_notion_title(obj)
                root_names[nid] = title
                sources.append(Source(id=nid, name=title, status="ready"))
        sources.sort(key=lambda s: s.name)
        snap = {
            "sources": sources,
            "root_by_id": root_by_id,
            "root_names": root_names,
            "objects": visible,
            "expires_at": time.monotonic() + NOTION_CACHE_TTL,
        }
        self._cache = snap
        return snap

    async def list_sources(self, ctx: Any = None) -> list[Source]:
        snap = await self._load_hierarchy(ctx, True)
        return list(snap["sources"])

    def _resolve_root_for_object(
        self, obj: dict[str, Any], snap: dict[str, Any]
    ) -> str:
        nid = normalize_notion_id(str(obj.get("id") or ""))
        root_by_id = snap.get("root_by_id") or {}
        r = root_by_id.get(nid)
        if r:
            return r
        pid = _parent_id(obj)
        if pid:
            r = root_by_id.get(pid)
            if r:
                return r
        return nid

    async def _fetch_block_children_page(
        self, ctx: Any, block_id: str, cursor: str, page_size: int
    ) -> dict[str, Any]:
        if page_size <= 0 or page_size > 100:
            page_size = 100
        q: list[tuple[str, str]] = [("page_size", str(page_size))]
        if cursor:
            q.append(("start_cursor", cursor))
        path = (
            "/v1/blocks/"
            + quote(block_id, safe="")
            + "/children?"
            + urlencode(sorted(q))
        )
        out = await self._do_json("GET", path, None)
        if not isinstance(out, dict):
            out = {}
        results: list[dict[str, Any]] = []
        raw_results = out.get("results")
        if isinstance(raw_results, list):
            for raw in raw_results:
                blk = _parse_notion_block(raw)
                if blk is not None:
                    results.append(blk)
        return {
            "results": results,
            "has_more": bool(out.get("has_more")),
            "next_cursor": str(out.get("next_cursor") or ""),
        }

    async def _render_block_tree_markdown(
        self, ctx: Any, block_id: str, depth: int, budget: list[int]
    ) -> str:
        all_blocks: list[dict[str, Any]] = []
        cursor = ""
        for page in range(NOTION_MAX_BLOCK_PAGES):
            try:
                res = await self._fetch_block_children_page(ctx, block_id, cursor, 100)
            except Exception:
                if page == 0:
                    raise
                break
            all_blocks.extend(res["results"])
            if not res["has_more"] or not str(res["next_cursor"]).strip():
                break
            cursor = res["next_cursor"]

        if depth < 2:
            for blk in all_blocks:
                if (
                    not blk.get("has_children")
                    or budget[0] <= 0
                ):
                    continue
                if blk.get("type") in ("child_page", "child_database"):
                    continue
                budget[0] -= 1
                try:
                    sub = await self._fetch_block_children_page(
                        ctx, blk["id"], "", 100
                    )
                except Exception:
                    continue
                if sub["results"]:
                    blk["children"] = sub["results"]
        return notion_blocks_to_markdown(all_blocks, depth)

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
                self.spec, "upstream_notion", (tool or "").strip(), scope, args,
                CallResult(latency_ms=int((time.monotonic() - started) * 1000)), exc,
            )
            raise
        if res.latency_ms == 0:
            res.latency_ms = int((time.monotonic() - started) * 1000)
        log_knowledge_debug_call(
            self.spec, "upstream_notion", (tool or "").strip(), scope, args, res, None
        )
        return res

    async def _call_tool_inner(
        self, ctx: Any, tool: str, args: dict[str, Any], scope: SourceScope
    ) -> CallResult:
        tool = (tool or "").strip()
        if tool == "list_knowledge_bases":
            started = time.monotonic()
            try:
                snap = await self._load_hierarchy(ctx, False)
            except Exception as exc:
                _attach_result(exc, CallResult(status=KnowledgeStatusUnavailable,
                                               latency_ms=int((time.monotonic() - started) * 1000)))
                raise
            kept: list[Source] = []
            targets: list[str] = []
            for src in snap["sources"]:
                if not notion_scope_allows(scope, src.id):
                    continue
                kept.append(src)
                if len(targets) < MAX_KNOWLEDGE_READ_TARGETS:
                    name = first_non_empty(src.name, src.id)
                    if name:
                        targets.append(name)
            status = KnowledgeStatusHit if kept else KnowledgeStatusEmpty
            raw = go_json_marshal(
                {
                    "knowledge_bases": [s.to_wire() for s in kept],
                    "status": status,
                },
                sort_keys=True,
            )
            return CallResult(
                status=status,
                text=raw,
                hits=len(kept),
                targets=targets,
                citeable=False,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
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
            f"Notion 连接器不支持只读工具 {go_quote(tool)}",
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
        if not notion_scope_allows(scope, kb_id):
            raise apperr.new(
                apperr.Kind.FORBIDDEN,
                f"知识库来源 {go_quote(kb_id)} 不在当前授权范围内",
            )
        started = time.monotonic()
        snap = await self._load_hierarchy(ctx, False)
        norm_kb = normalize_notion_id(kb_id)
        kw_low = keyword.lower()
        docs: list[dict[str, Any]] = []
        for obj in snap["objects"]:
            nid = normalize_notion_id(str(obj.get("id") or ""))
            root = (snap["root_by_id"] or {}).get(nid, "")
            if root != norm_kb and nid != norm_kb:
                continue
            obj_type = str(obj.get("object") or "")
            if obj_type != "page" and nid != norm_kb:
                continue
            title = extract_notion_title(obj)
            if kw_low != "" and kw_low not in title.lower():
                continue
            item: dict[str, Any] = {
                "id": nid,
                "knowledge_id": nid,
                "knowledge_base_id": norm_kb,
                "title": title,
            }
            if obj_type:
                item["object"] = obj_type
            url = str(obj.get("url") or "")
            if url:
                item["url"] = url
            docs.append(item)
        paged, total, page, page_size = paginate_slice(docs, page, page_size)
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
        scoped_ids = notion_filter_scope_ids(scope, req_ids)
        started = time.monotonic()
        try:
            snap = await self._load_hierarchy(ctx, False)
        except Exception:
            snap = {
                "sources": [],
                "root_by_id": {},
                "root_names": {},
                "objects": [],
                "expires_at": 0.0,
            }
        resp = await self._do_json(
            "POST", "/v1/search", {"query": query, "page_size": 20}
        )
        raw_results = resp.get("results") if isinstance(resp, dict) else None
        if not isinstance(raw_results, list):
            raw_results = []

        candidates: list[dict[str, Any]] = []
        for raw_obj in raw_results:
            if len(candidates) >= limit:
                break
            obj = _parse_notion_object(raw_obj)
            if not obj:
                continue
            if bool(obj.get("in_trash")) or bool(obj.get("archived")):
                continue
            nid = normalize_notion_id(str(obj.get("id") or ""))
            root_id = self._resolve_root_for_object(obj, snap)
            if not notion_scope_allows(scope, root_id) and not notion_scope_allows(scope, nid):
                continue
            if scoped_ids and root_id not in scoped_ids and nid not in scoped_ids:
                continue
            candidates.append(
                {
                    "obj": obj,
                    "norm_id": nid,
                    "root_id": root_id,
                    "root_name": (snap["root_names"] or {}).get(root_id, ""),
                    "title": extract_notion_title(obj),
                    "preview_txt": "",
                }
            )

        preview_n = min(len(candidates), NOTION_SEARCH_PREVIEW_MAX)
        for i in range(preview_n):
            cand = candidates[i]
            obj = cand["obj"]
            if str(obj.get("object") or "") != "page":
                continue
            try:
                blocks = await self._fetch_block_children_page(
                    ctx, str(obj.get("id") or ""), "", 30
                )
            except Exception:
                continue
            if not blocks["results"]:
                continue
            md = notion_blocks_to_markdown(blocks["results"], 0)
            cand["preview_txt"] = extract_keyword_snippet(md, query, 280)

        results: list[dict[str, Any]] = []
        evidences: list[domain_models.KnowledgeEvidence] = []
        targets: list[str] = []
        seen_target: set[str] = set()
        for item in candidates:
            snippet = first_non_empty(item["preview_txt"], item["title"])
            payload: dict[str, Any] = {"source": item["root_id"]}
            if item["root_name"]:
                payload["source_name"] = item["root_name"]
            payload["knowledge_id"] = item["norm_id"]
            if item["title"]:
                payload["title"] = item["title"]
            url = str(item["obj"].get("url") or "")
            if url:
                payload["url"] = url
            payload["snippet"] = snippet
            results.append(payload)
            ev = domain_models.KnowledgeEvidence(
                connection_id=self.spec.id,
                source_id=item["root_id"],
                source_name=clip_catalog_text(item["root_name"], 120),
                document_id=item["norm_id"],
                title=clip_catalog_text(item["title"], 120),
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
                "mode": "search",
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
        page_obj = await self._do_json(
            "GET", "/v1/pages/" + quote(doc_id, safe=""), None
        )
        if not isinstance(page_obj, dict):
            page_obj = {}
        if bool(page_obj.get("in_trash")) or bool(page_obj.get("archived")):
            raise apperr.new(
                apperr.Kind.NOT_FOUND, "目标 Notion 页面已归档或已删除"
            )
        try:
            snap = await self._load_hierarchy(ctx, False)
        except Exception:
            snap = {
                "sources": [],
                "root_by_id": {},
                "root_names": {},
                "objects": [],
                "expires_at": 0.0,
            }
        nid = normalize_notion_id(first_non_empty(str(page_obj.get("id") or ""), doc_id))
        root_id = self._resolve_root_for_object(page_obj, snap)
        if not notion_scope_allows(scope, root_id) and not notion_scope_allows(scope, nid):
            raise apperr.new(
                apperr.Kind.FORBIDDEN,
                f"页面 {go_quote(doc_id)} 不在当前授权知识库范围内",
            )
        budget = [NOTION_MAX_BLOCK_CHILD_REQS]
        page_id = first_non_empty(str(page_obj.get("id") or ""), doc_id)
        md = await self._render_block_tree_markdown(ctx, page_id, 0, budget)
        extra: dict[str, Any] = {}
        url = str(page_obj.get("url") or "")
        if url:
            extra["url"] = url
        return build_read_document_result(
            NativeReadDocParams(
                connection_id=self.spec.id,
                source_id=root_id,
                source_name=(snap["root_names"] or {}).get(root_id, ""),
                document_id=nid,
                title=extract_notion_title(page_obj),
                content=md,
                offset=offset,
                limit=limit,
                query=query,
                extra_fields=extra,
                started=started,
            )
        )


def _attach_result(err: Exception, result: CallResult) -> None:
    try:
        err.result = result  # type: ignore[attr-defined]
    except Exception:
        pass


__all__ = [
    "NOTION_API_VERSION",
    "NOTION_CACHE_TTL",
    "NOTION_DEFAULT_BASE_URL",
    "NOTION_MAX_429_RETRIES",
    "NOTION_MAX_BLOCK_CHILD_REQS",
    "NOTION_MAX_BLOCK_PAGES",
    "NOTION_MAX_RETRY_AFTER",
    "NOTION_SEARCH_PREVIEW_CONC",
    "NOTION_SEARCH_PREVIEW_MAX",
    "NotionConnector",
    "NotionFactory",
    "extract_notion_rich_text",
    "extract_notion_title",
    "new_notion_factory",
    "normalize_notion_id",
    "notion_blocks_to_markdown",
    "notion_filter_scope_ids",
    "notion_scope_allows",
    "render_single_notion_block",
]