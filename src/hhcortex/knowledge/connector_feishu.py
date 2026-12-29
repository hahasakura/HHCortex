"""Feishu Wiki / Docs knowledge connector."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from typing import Any
from urllib.parse import quote, quote_plus, urlencode

from hhcortex import apperr
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    ConnectorAuthHeaders,
    ConnectorTypeFeishu,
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

FEISHU_DEFAULT_BASE_URL = "https://open.feishu.cn"
FEISHU_TAT_REFRESH_LEAD = 300.0
FEISHU_DEFAULT_TAT_EXPIRE = 7200
FEISHU_NODE_CACHE_TTL = 300.0
FEISHU_MAX_TREE_DEPTH = 4
FEISHU_MAX_SPACE_NODES = 500
FEISHU_SEARCH_FETCH_LIMIT = 8
FEISHU_SEARCH_FETCH_CONC = 4


def _meta() -> domain_models.ConnectorTypeMeta:
    return domain_models.ConnectorTypeMeta(
        type=ConnectorTypeFeishu,
        name="飞书知识库 / 云文档",
        description="通过飞书企业自建应用（App ID + App Secret）自动续期读取已授权知识空间与新版云文档",
        supports_sub_sources=True,
        default_auth_type=ConnectorAuthHeaders,
        fields=[
            domain_models.ConnectorFieldSpec(
                key="endpoint",
                label="飞书开放平台地址（可选）",
                kind="url",
                placeholder=FEISHU_DEFAULT_BASE_URL,
                required=False,
                help="默认 https://open.feishu.cn（国际版 Lark 请填 https://open.larksuite.com）",
            ),
            domain_models.ConnectorFieldSpec(
                key="appId",
                label="App ID",
                kind="text",
                placeholder="cli_a58291...",
                required=True,
                help="飞书开放平台企业自建应用的 App ID",
            ),
            domain_models.ConnectorFieldSpec(
                key="token",
                label="App Secret",
                kind="secret",
                placeholder="填写自建应用 App Secret（加密存储，自动换取并续期访问令牌）",
                required=True,
                help="开启应用机器人能力并开通 wiki:wiki:readonly、docx:document:readonly 后，将机器人添加为目标知识空间成员",
                secret=True,
            ),
        ],
    )


class FeishuFactory:
    def meta(self) -> domain_models.ConnectorTypeMeta:
        return _meta()

    def validate_and_normalize(
        self,
        endpoint: str,
        cfg: domain_models.KnowledgeConnectorConfig,
        secret: domain_models.KnowledgeConnectorSecret,
        has_existing_secret: bool,
    ) -> tuple[str, domain_models.KnowledgeConnectorConfig, domain_models.KnowledgeConnectorSecret]:
        normalized = validate_native_base_url(endpoint, FEISHU_DEFAULT_BASE_URL, "飞书")
        cfg = replace(cfg)
        secret = replace(secret)
        if cfg.timeout_sec < 0 or cfg.timeout_sec > 300:
            raise apperr.new(apperr.Kind.INVALID, "超时时间须在 0~300 秒之间")
        cfg.headers = normalize_header_map(cfg.headers) or {}
        cfg.default_sources = clean_list(cfg.default_sources)
        cfg.extra = normalize_extra_map(cfg.extra) or {}

        app_id = (cfg.extra.get("appId") or "").strip()
        if app_id == "":
            raise apperr.new(apperr.Kind.INVALID, "请填写飞书自建应用 App ID")

        secret.auth_type = first_non_empty((secret.auth_type or "").strip(), ConnectorAuthHeaders)
        secret.token = strip_token_prefix(secret.token)
        secret.headers = normalize_header_map(secret.headers) or {}
        app_secret = first_non_empty(secret.token, (secret.headers or {}).get("appSecret", ""))
        if app_secret == "" and not has_existing_secret:
            raise apperr.new(apperr.Kind.INVALID, "请填写飞书自建应用 App Secret")
        return normalized, cfg, secret

    def new(self, spec: ConnectorSpec) -> FeishuConnector:
        base = validate_native_base_url(spec.endpoint, FEISHU_DEFAULT_BASE_URL, "飞书")
        app_id = ((spec.config.extra or {}).get("appId") or "").strip()
        if app_id == "":
            raise apperr.new(apperr.Kind.INVALID, "飞书连接器缺少 App ID")
        app_secret = first_non_empty(
            strip_token_prefix(spec.secret.token),
            (spec.secret.headers or {}).get("appSecret", ""),
        )
        if app_secret == "":
            raise apperr.new(apperr.Kind.INVALID, "飞书连接器缺少 App Secret 凭据")
        timeout = NATIVE_DEFAULT_TIMEOUT
        if spec.config.timeout_sec > 0:
            timeout = float(spec.config.timeout_sec)
        client = new_native_http_client(timeout, base, False)
        new_spec = replace(spec, endpoint=base)
        return FeishuConnector(
            spec=new_spec,
            base_url=base,
            app_id=app_id,
            app_secret=app_secret,
            http=client,
        )


def new_feishu_factory() -> FeishuFactory:
    return FeishuFactory()


class FeishuConnector:
    def __init__(
        self,
        spec: ConnectorSpec,
        base_url: str,
        app_id: str,
        app_secret: str,
        http: Any,
    ) -> None:
        self.spec = spec
        self.base_url = base_url
        self.app_id = app_id
        self.app_secret = app_secret
        self.http = http
        self._tat = ""
        self._tat_expires_at = 0.0
        self._space_nodes: dict[str, tuple[list[dict[str, Any]], float]] = {}
        self._tat_lock = asyncio.Lock()

    def type(self) -> str:
        return ConnectorTypeFeishu

    async def tools(self, ctx: Any = None) -> list[Any]:
        return native_read_only_tool_definitions()

    def _redact_with_tat(self, text: str, tat: str) -> str:
        text = redact_secrets(text, self.spec.secret)
        if self.app_secret:
            text = text.replace(self.app_secret, "***")
        if tat:
            text = text.replace(tat, "***")
        return text

    def _redact(self, text: str) -> str:
        return self._redact_with_tat(text, self._tat)

    async def _get_tat(self, force_refresh: bool) -> str:
        async with self._tat_lock:
            if (
                not force_refresh
                and self._tat != ""
                and self._tat_expires_at - time.time() > FEISHU_TAT_REFRESH_LEAD
            ):
                return self._tat
            prev_tat = self._tat
            body = go_json_marshal(
                {"app_id": self.app_id, "app_secret": self.app_secret},
                sort_keys=True,
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            }
            try:
                resp = await self.http.request(
                    "POST",
                    self.base_url + "/open-apis/auth/v3/tenant_access_token/internal",
                    headers=headers,
                    content=body,
                    follow_redirects=True,
                )
            except Exception as exc:
                raise RuntimeError(
                    "飞书换取 tenant_access_token 失败："
                    + self._redact_with_tat(str(exc), prev_tat)
                ) from exc
            try:
                raw = resp.content[:NATIVE_MAX_ERROR_BYTES] if resp.content else b""
            except Exception as exc:
                raise RuntimeError(
                    "飞书令牌响应读取失败："
                    + self._redact_with_tat(str(exc), prev_tat)
                ) from exc
            if resp.status_code < 200 or resp.status_code >= 300:
                raise RuntimeError(
                    f"飞书换取令牌 HTTP {resp.status_code}: "
                    + self._redact_with_tat(
                        clip_text(
                            raw.decode("utf-8", errors="replace").strip(), 240
                        ),
                        prev_tat,
                    )
                )
            try:
                env = json.loads(raw)
                if not isinstance(env, dict):
                    raise ValueError("not object")
            except (ValueError, UnicodeDecodeError) as exc:
                raise RuntimeError(
                    "飞书令牌响应无法解析："
                    + self._redact_with_tat(
                        clip_text(raw.decode("utf-8", errors="replace"), 200),
                        prev_tat,
                    )
                ) from exc
            code = env.get("code", 0)
            if isinstance(code, bool) or not isinstance(code, int):
                try:
                    code = int(code)
                except (TypeError, ValueError):
                    code = 0
            token = str(env.get("tenant_access_token") or "")
            msg = str(env.get("msg") or "")
            if code != 0 or token.strip() == "":
                raise RuntimeError(
                    f"飞书自建应用鉴权失败（code={code}）："
                    + self._redact_with_tat(
                        first_non_empty(msg, "请核对 App ID 与 App Secret"),
                        prev_tat,
                    )
                )
            expire = env.get("expire", 0)
            if isinstance(expire, bool) or not isinstance(expire, int):
                try:
                    expire = int(expire)
                except (TypeError, ValueError):
                    expire = 0
            if expire <= 0:
                expire = FEISHU_DEFAULT_TAT_EXPIRE
            new_tat = token.strip()
            self._tat = new_tat
            self._tat_expires_at = time.time() + float(expire)
            return new_tat

    async def _do_api(self, method: str, path_str: str) -> dict[str, Any]:
        for attempt in range(2):
            tok = await self._get_tat(attempt > 0)
            headers = {
                "Authorization": "Bearer " + tok,
                "Accept": "application/json",
            }
            try:
                resp = await self.http.request(
                    method,
                    self.base_url + path_str,
                    headers=headers,
                    follow_redirects=True,
                )
            except Exception as exc:
                raise RuntimeError("飞书请求失败：" + self._redact(str(exc))) from exc
            try:
                raw = resp.content[:NATIVE_MAX_RESPONSE_BYTES] if resp.content else b""
            except Exception as exc:
                raise RuntimeError(
                    f"飞书 {path_str} 响应读取失败：" + self._redact(str(exc))
                ) from exc
            env: dict[str, Any] = {}
            unmarshal_err: Exception | None = None
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        env = parsed
                    else:
                        unmarshal_err = ValueError("json: cannot unmarshal")
                except (ValueError, UnicodeDecodeError) as exc:
                    unmarshal_err = exc
            code = env.get("code", 0)
            if isinstance(code, bool) or not isinstance(code, int):
                try:
                    code = int(code)
                except (TypeError, ValueError):
                    code = 0
            msg = str(env.get("msg") or "")
            if unmarshal_err is None and code in (99991663, 99991661) and attempt == 0:
                continue
            if unmarshal_err is None and code in (1770032, 131006):
                raise apperr.new(
                    apperr.Kind.FORBIDDEN,
                    f"飞书应用无权访问该知识库或文档（code={code}），"
                    "请在飞书知识库「设置 → 成员设置」中添加该自建应用机器人为可阅读成员",
                )
            if resp.status_code < 200 or resp.status_code >= 300:
                fallback = f"{resp.status_code} {resp.reason_phrase}".strip()
                display = self._redact(
                    first_non_empty(
                        msg,
                        clip_text(raw.decode("utf-8", errors="replace").strip(), 240),
                        fallback,
                    )
                )
                raise RuntimeError(f"飞书 HTTP {resp.status_code}: {display}")
            if unmarshal_err is not None:
                raise RuntimeError(
                    f"飞书 {path_str} 返回无法解析："
                    + self._redact(
                        clip_text(raw.decode("utf-8", errors="replace"), 200)
                    )
                )
            if code != 0:
                raise RuntimeError(
                    f"飞书接口返回错误（code={code}）："
                    + self._redact(first_non_empty(msg, "未知错误"))
                )
            data = env.get("data")
            if data is None:
                return {}
            if not isinstance(data, dict):
                raise RuntimeError(
                    f"飞书 {path_str} 数据解析失败：json: cannot unmarshal into object"
                )
            return data
        raise apperr.new(apperr.Kind.UPSTREAM, "飞书访问令牌失效且刷新重试失败")

    async def check(self, ctx: Any = None) -> CheckResult:
        started = time.monotonic()
        try:
            sources = await self.list_sources(ctx)
        except Exception as exc:
            return CheckResult(
                connector_id=self.spec.id,
                ok=False,
                error=self._redact(str(exc)),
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
        out: list[Source] = []
        page_token = ""
        for _ in range(5):
            q: dict[str, str] = {"page_size": "50"}
            if page_token:
                q["page_token"] = page_token
            data = await self._do_api(
                "GET", "/open-apis/wiki/v2/spaces?" + urlencode(sorted(q.items()))
            )
            items = data.get("items")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    space_id = str(item.get("space_id") or "")
                    if space_id.strip() == "":
                        continue
                    out.append(
                        Source(
                            id=space_id,
                            name=first_non_empty(str(item.get("name") or ""), space_id),
                            description=str(item.get("description") or "").strip(),
                            status="ready",
                        )
                    )
            has_more = bool(data.get("has_more"))
            next_token = str(data.get("page_token") or "")
            if not has_more or next_token.strip() == "":
                break
            page_token = next_token
        return out

    async def _list_space_nodes_cached(
        self, ctx: Any, space_id: str, space_name: str
    ) -> list[dict[str, Any]]:
        now = time.time()
        entry = self._space_nodes.get(space_id)
        if entry is not None and now < entry[1]:
            return [dict(n) for n in entry[0]]
        queue: list[tuple[str, str, int]] = [("", "", 1)]
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        while queue and len(collected) < FEISHU_MAX_SPACE_NODES:
            parent_token, prefix_title, depth = queue.pop(0)
            page_token = ""
            for _ in range(10):
                if len(collected) >= FEISHU_MAX_SPACE_NODES:
                    break
                q: dict[str, str] = {"page_size": "50"}
                if parent_token:
                    q["parent_node_token"] = parent_token
                if page_token:
                    q["page_token"] = page_token
                endpoint = (
                    "/open-apis/wiki/v2/spaces/"
                    + quote(space_id, safe="")
                    + "/nodes?"
                    + urlencode(sorted(q.items()))
                )
                try:
                    data = await self._do_api("GET", endpoint)
                except Exception:
                    if len(collected) == 0 and depth == 1:
                        raise
                    break
                items = data.get("items")
                if isinstance(items, list):
                    for raw in items:
                        if len(collected) >= FEISHU_MAX_SPACE_NODES:
                            break
                        if not isinstance(raw, dict):
                            continue
                        node = _parse_node(raw)
                        nt = node["node_token"]
                        if nt == "" or nt in seen:
                            continue
                        seen.add(nt)
                        node["space_id"] = first_non_empty(node["space_id"], space_id)
                        node["space_name"] = space_name
                        node["title"] = first_non_empty(node["title"], nt)
                        if prefix_title:
                            node["path_title"] = prefix_title + " / " + node["title"]
                        else:
                            node["path_title"] = node["title"]
                        collected.append(node)
                        if node["has_child"] and depth < FEISHU_MAX_TREE_DEPTH:
                            queue.append((nt, node["path_title"], depth + 1))
                has_more = bool(data.get("has_more"))
                next_token = str(data.get("page_token") or "")
                if not has_more or next_token.strip() == "":
                    break
                page_token = next_token
        self._space_nodes[space_id] = (collected, time.time() + FEISHU_NODE_CACHE_TTL)
        return [dict(n) for n in collected]

    def _lookup_cached_node(self, node_id: str) -> dict[str, Any] | None:
        now = time.time()
        for nodes, expires_at in self._space_nodes.values():
            if now >= expires_at:
                continue
            for n in nodes:
                if n["node_token"] == node_id or n["obj_token"] == node_id:
                    return dict(n)
        return None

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
                self.spec, "upstream_feishu", (tool or "").strip(), scope, args,
                CallResult(latency_ms=int((time.monotonic() - started) * 1000)), exc,
            )
            raise
        if res.latency_ms == 0:
            res.latency_ms = int((time.monotonic() - started) * 1000)
        log_knowledge_debug_call(
            self.spec, "upstream_feishu", (tool or "").strip(), scope, args, res, None
        )
        return res

    async def _call_tool_inner(
        self, ctx: Any, tool: str, args: dict[str, Any], scope: SourceScope
    ) -> CallResult:
        name = (tool or "").strip()
        if name == "list_knowledge_bases":
            started = time.monotonic()
            try:
                sources = await self.list_sources(ctx)
            except Exception as exc:
                _attach_result(
                    exc,
                    CallResult(
                        status=KnowledgeStatusUnavailable,
                        latency_ms=int((time.monotonic() - started) * 1000),
                    ),
                )
                raise
            return build_list_kbs_result(sources, scope, started)
        if name == "list_documents":
            kb_id = arg_string(args.get("knowledge_base_id")).strip()
            keyword = arg_string(args.get("keyword")).strip()
            page = arg_int(args.get("page"), 1)
            page_size = arg_int(args.get("page_size"), 20)
            return await self._exec_list_docs(ctx, kb_id, keyword, page, page_size, scope)
        if name == "search_knowledge":
            query = arg_string(args.get("query")).strip()
            if query == "":
                raise apperr.new(apperr.Kind.INVALID, "query 不能为空")
            req_ids = extract_search_kb_ids(args)
            limit = arg_int(args.get("limit"), 10)
            return await self._exec_search(ctx, query, req_ids, limit, scope)
        if name == "read_document":
            doc_id = extract_read_doc_id(args)
            offset = arg_int(args.get("offset"), 0)
            limit = arg_int(args.get("limit"), 20)
            query = arg_string(args.get("query")).strip()
            return await self._exec_read_doc(ctx, doc_id, offset, limit, query, scope)
        raise apperr.new(
            apperr.Kind.INVALID,
            f"飞书连接器不支持只读工具 {go_quote(tool)}",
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
        try:
            nodes = await self._list_space_nodes_cached(ctx, kb_id, "")
        except Exception as exc:
            _attach_result(
                exc,
                CallResult(
                    status=KnowledgeStatusUnavailable,
                    latency_ms=int((time.monotonic() - started) * 1000),
                ),
            )
            raise
        kw_low = keyword.lower()
        filtered: list[dict[str, Any]] = []
        for n in nodes:
            if (
                kw_low != ""
                and kw_low not in n["title"].lower()
                and kw_low not in n["path_title"].lower()
            ):
                continue
            item: dict[str, Any] = {
                "id": n["node_token"],
                "knowledge_id": n["node_token"],
                "knowledge_base_id": kb_id,
            }
            if n["obj_token"]:
                item["obj_token"] = n["obj_token"]
            if n["obj_type"]:
                item["obj_type"] = n["obj_type"]
            item["title"] = n["title"]
            if n["path_title"]:
                item["path_title"] = n["path_title"]
            filtered.append(item)
        paged, total, page, page_size = paginate_slice(filtered, page, page_size)
        status = KnowledgeStatusHit if paged else KnowledgeStatusEmpty
        targets: list[str] = []
        for doc in paged:
            if len(targets) >= MAX_KNOWLEDGE_READ_TARGETS:
                break
            label = clip_catalog_text(
                first_non_empty(doc["title"], doc["id"]), 120
            )
            if label:
                targets.append(label)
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
        try:
            sources = await self.list_sources(ctx)
        except Exception as exc:
            _attach_result(
                exc,
                CallResult(
                    status=KnowledgeStatusUnavailable,
                    latency_ms=int((time.monotonic() - started) * 1000),
                ),
            )
            raise
        space_names = {s.id: s.name for s in sources}
        target_spaces: list[str] = []
        for s in sources:
            if not scope.allows(s.id):
                continue
            if scoped_ids and s.id not in scoped_ids:
                continue
            target_spaces.append(s.id)
        if not target_spaces:
            raw = go_json_marshal(
                {
                    "query": query,
                    "mode": "wiki_scan",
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
        all_nodes: list[dict[str, Any]] = []
        for sid in target_spaces:
            try:
                nodes = await self._list_space_nodes_cached(
                    ctx, sid, space_names.get(sid, "")
                )
            except Exception:
                continue
            all_nodes.extend(nodes)
        words = query.lower().split()
        scored: list[tuple[dict[str, Any], int]] = []
        for n in all_nodes:
            if n["obj_token"] == "":
                continue
            score = 0
            title_low = n["title"].lower()
            path_low = n["path_title"].lower()
            for w in words:
                if w in title_low:
                    score += 3
                elif w in path_low:
                    score += 1
            scored.append((n, score))
        # stable sort by score desc then obj_edit_time desc
        scored = sorted(scored, key=lambda p: p[0]["obj_edit_time"], reverse=True)
        scored = sorted(scored, key=lambda p: p[1], reverse=True)
        fetch_n = min(len(scored), FEISHU_SEARCH_FETCH_LIMIT)
        sem = asyncio.Semaphore(FEISHU_SEARCH_FETCH_CONC)

        async def fetch_one(item: tuple[dict[str, Any], int]) -> dict[str, Any] | None:
            node, score = item
            if score == 0 and node["obj_type"] != "" and node["obj_type"] != "docx":
                return None
            async with sem:
                try:
                    content = await self._fetch_docx_raw_content(node["obj_token"])
                except Exception:
                    if score > 0:
                        return {
                            "node": node,
                            "score": score,
                            "snippet": node["path_title"],
                        }
                    return None
            body_low = content.lower()
            body_matches = sum(1 for w in words if w in body_low)
            total_score = score + body_matches * 2
            if total_score == 0:
                return None
            return {
                "node": node,
                "score": total_score,
                "snippet": extract_keyword_snippet(content, query, 280),
            }

        raw_hits = await asyncio.gather(*(fetch_one(scored[i]) for i in range(fetch_n)))
        matched = [h for h in raw_hits if h is not None]
        matched.sort(key=lambda h: h["score"], reverse=True)
        if len(matched) > limit:
            matched = matched[:limit]

        results: list[dict[str, Any]] = []
        evidences: list[domain_models.KnowledgeEvidence] = []
        targets: list[str] = []
        seen_target: set[str] = set()
        for m in matched:
            node = m["node"]
            title = first_non_empty(
                node["path_title"], node["title"], node["node_token"]
            )
            space_name = first_non_empty(
                node["space_name"], space_names.get(node["space_id"], "")
            )
            item: dict[str, Any] = {"source": node["space_id"]}
            if space_name:
                item["source_name"] = space_name
            item["knowledge_id"] = node["node_token"]
            if node["obj_token"]:
                item["obj_token"] = node["obj_token"]
            if title:
                item["title"] = title
            item["snippet"] = m["snippet"]
            results.append(item)
            ev = domain_models.KnowledgeEvidence(
                connection_id=self.spec.id,
                source_id=node["space_id"],
                source_name=clip_catalog_text(space_name, 120),
                document_id=node["node_token"],
                title=clip_catalog_text(title, 120),
            )
            evidences.append(ev)
            label = clip_catalog_text(first_non_empty(ev.title, ev.document_id), 120)
            if label and label not in seen_target and len(targets) < MAX_KNOWLEDGE_READ_TARGETS:
                seen_target.add(label)
                targets.append(label)
        status = KnowledgeStatusHit if results else KnowledgeStatusEmpty
        raw = go_json_marshal(
            {
                "query": query,
                "mode": "wiki_scan",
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
        space_id = ""
        space_name = ""
        obj_token = ""
        title = ""
        resolved_doc_id = doc_id
        if "/" in doc_id:
            s, t = doc_id.split("/", 1)
            if s.strip() != "" and t.strip() != "":
                space_id = s.strip()
                obj_token = t.strip()
                if (scope.mode or "").strip() == "allowlist":
                    if not scope.allows(space_id):
                        raise apperr.new(
                            apperr.Kind.FORBIDDEN,
                            f"文档 {go_quote(doc_id)} 所属飞书知识空间 {go_quote(space_id)} 不在当前授权范围内",
                        )
                    try:
                        nodes = await self._list_space_nodes_cached(ctx, space_id, "")
                    except Exception as exc:
                        _attach_result(
                            exc,
                            CallResult(
                                status=KnowledgeStatusUnavailable,
                                latency_ms=int((time.monotonic() - started) * 1000),
                            ),
                        )
                        raise
                    matched = False
                    for n in nodes:
                        if n["obj_token"] == obj_token or n["node_token"] == obj_token:
                            matched = True
                            space_name = first_non_empty(n["space_name"], space_name)
                            obj_token = first_non_empty(n["obj_token"], obj_token)
                            title = first_non_empty(n["path_title"], n["title"])
                            resolved_doc_id = first_non_empty(n["node_token"], doc_id)
                            break
                    if not matched:
                        raise apperr.new(
                            apperr.Kind.FORBIDDEN,
                            f"文档 {go_quote(obj_token)} 不属于已授权的飞书知识空间 {go_quote(space_id)}",
                        )
        else:
            cached = self._lookup_cached_node(doc_id)
            if cached is not None:
                space_id = cached["space_id"]
                space_name = cached["space_name"]
                obj_token = cached["obj_token"]
                title = first_non_empty(cached["path_title"], cached["title"])
                resolved_doc_id = first_non_empty(cached["node_token"], doc_id)
            else:
                node_resp: dict[str, Any] | None = None
                err: Exception | None = None
                try:
                    node_resp = await self._do_api(
                        "GET",
                        "/open-apis/wiki/v2/spaces/get_node?token="
                        + quote_plus(doc_id),
                    )
                except Exception as exc:
                    err = exc
                node = None
                if isinstance(node_resp, dict):
                    raw_node = node_resp.get("node")
                    if isinstance(raw_node, dict):
                        node = raw_node
                if (
                    err is None
                    and node is not None
                    and str(node.get("obj_token") or "").strip() != ""
                ):
                    space_id = str(node.get("space_id") or "").strip()
                    obj_token = str(node.get("obj_token") or "").strip()
                    title = str(node.get("title") or "").strip()
                    resolved_doc_id = first_non_empty(
                        str(node.get("node_token") or ""), doc_id
                    )
                elif (scope.mode or "").strip() != "allowlist":
                    obj_token = doc_id
                elif err is not None:
                    _attach_result(
                        err,
                        CallResult(
                            status=KnowledgeStatusUnavailable,
                            latency_ms=int((time.monotonic() - started) * 1000),
                        ),
                    )
                    raise err
        if (scope.mode or "").strip() == "allowlist" and (
            space_id == "" or not scope.allows(space_id)
        ):
                raise apperr.new(
                    apperr.Kind.FORBIDDEN,
                    f"文档 {go_quote(doc_id)} 所属飞书知识空间 {go_quote(space_id)} 不在当前授权范围内",
                )
        if obj_token == "":
            raise apperr.new(apperr.Kind.NOT_FOUND, "无法解析飞书文档标识")
        try:
            content = await self._fetch_docx_raw_content(obj_token)
        except Exception as exc:
            _attach_result(
                exc,
                CallResult(
                    status=KnowledgeStatusUnavailable,
                    latency_ms=int((time.monotonic() - started) * 1000),
                ),
            )
            raise
        return build_read_document_result(
            NativeReadDocParams(
                connection_id=self.spec.id,
                source_id=space_id,
                source_name=space_name,
                document_id=resolved_doc_id,
                title=first_non_empty(title, resolved_doc_id),
                content=content,
                offset=offset,
                limit=limit,
                query=query,
                started=started,
            )
        )

    async def _fetch_docx_raw_content(self, obj_token: str) -> str:
        data = await self._do_api(
            "GET",
            "/open-apis/docx/v1/documents/"
            + quote(obj_token, safe="")
            + "/raw_content?lang=0",
        )
        return str(data.get("content") or "")


def _parse_node(value: dict[str, Any]) -> dict[str, Any]:
    has_child = value.get("has_child")
    return {
        "space_id": str(value.get("space_id") or ""),
        "space_name": str(value.get("space_name") or ""),
        "node_token": str(value.get("node_token") or ""),
        "obj_token": str(value.get("obj_token") or ""),
        "obj_type": str(value.get("obj_type") or ""),
        "title": str(value.get("title") or ""),
        "path_title": str(value.get("path_title") or ""),
        "obj_edit_time": str(value.get("obj_edit_time") or ""),
        "has_child": bool(has_child),
    }


def _attach_result(err: Exception, result: CallResult) -> None:
    try:
        err.result = result  # type: ignore[attr-defined]
    except Exception:
        pass


__all__ = [
    "FEISHU_DEFAULT_BASE_URL",
    "FEISHU_DEFAULT_TAT_EXPIRE",
    "FEISHU_MAX_SPACE_NODES",
    "FEISHU_MAX_TREE_DEPTH",
    "FEISHU_NODE_CACHE_TTL",
    "FEISHU_SEARCH_FETCH_CONC",
    "FEISHU_SEARCH_FETCH_LIMIT",
    "FEISHU_TAT_REFRESH_LEAD",
    "FeishuConnector",
    "FeishuFactory",
    "new_feishu_factory",
]