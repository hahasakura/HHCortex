"""Shared helpers for native REST knowledge connectors."""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from hhcortex import apperr
from hhcortex.domain import models as domain_models
from hhcortex.domain.constants import (
    KnowledgeStatusEmpty,
    KnowledgeStatusHit,
)
from hhcortex.mcpclient import Tool, split_host_port

from .connector import CallResult, Source, SourceScope, clip_text, first_non_empty

NATIVE_DEFAULT_TIMEOUT = 60.0
NATIVE_MAX_ERROR_BYTES = 1 << 20
NATIVE_MAX_RESPONSE_BYTES = 8 << 20
NATIVE_MAX_REDIRECTS = 5
NATIVE_DEFAULT_CHUNK_RUNES = 1200

# Tests may replace this callable to inject an httpx transport (e.g. MockTransport).
native_http_transport_factory: Callable[[], Any] | None = None


def docker_env_check_hook() -> bool:
    return os.path.exists("/.dockerenv")


def _oauth_insecure_allowed() -> bool:
    from .oauth import oauth_insecure_allowed

    return oauth_insecure_allowed()


def native_read_only_tool_definitions() -> list[Tool]:
    read_only_ann = b'{"readOnlyHint":true,"destructiveHint":false,"idempotentHint":true,"openWorldHint":false}'
    return [
        Tool(
            name="list_knowledge_bases",
            description="List accessible knowledge bases, notebooks, spaces or root folders with id and name.",
            input_schema=b'{"type":"object","properties":{}}',
            annotations=read_only_ann,
        ),
        Tool(
            name="search_knowledge",
            description=(
                "Search across authorized knowledge bases and return matching passages with document ids and titles."
            ),
            input_schema=(
                b'{"type":"object","properties":{"query":{"type":"string","description":"Search question or'
                b' keywords"},"knowledge_base_ids":{"type":"array","items":{"type":"string"},'
                b'"description":"Optional knowledge base IDs to restrict search"},"limit":{"type":"integer",'
                b'"description":"Maximum passages to return (default 10, max 30)"}},"required":["query"]}'
            ),
            annotations=read_only_ann,
        ),
        Tool(
            name="list_documents",
            description="List documents inside one authorized knowledge base.",
            input_schema=(
                b'{"type":"object","properties":{"knowledge_base_id":{"type":"string","description":'
                b'"Knowledge base ID"},"keyword":{"type":"string","description":"Optional title filter"},'
                b'"page":{"type":"integer"},"page_size":{"type":"integer"}},"required":["knowledge_base_id"]}'
            ),
            annotations=read_only_ann,
        ),
        Tool(
            name="read_document",
            description=(
                "Read a document's text chunks in order by knowledge_id (also accepts path or document_id)."
            ),
            input_schema=(
                b'{"type":"object","properties":{"knowledge_id":{"type":"string","description":'
                b'"Document ID or relative path"},"path":{"type":"string","description":"Alias for knowledge_id"},'
                b'"document_id":{"type":"string","description":"Alias for knowledge_id"},"offset":'
                b'{"type":"integer","description":"0-based chunk offset"},"limit":{"type":"integer",'
                b'"description":"Chunks per page (default 20, max 50)"},"query":{"type":"string",'
                b'"description":"Optional case-insensitive keywords to filter chunks"}},'
                b'"required":["knowledge_id"]}'
            ),
            annotations=read_only_ann,
        ),
    ]


def native_read_only_tool_names() -> list[str]:
    return [t.name for t in native_read_only_tool_definitions()]


def _go_urlsplit(raw: str) -> Any:
    return urlsplit(raw)


def validate_native_base_url(raw: str, default_url: str, label: str) -> str:
    raw = (raw or "").strip()
    if raw == "" and (default_url or "").strip() != "":
        raw = default_url.strip()
    if raw == "":
        raise apperr.new(apperr.Kind.INVALID, label + "服务地址不能为空")
    for ch in raw:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise apperr.new(apperr.Kind.INVALID, label + "地址包含非法控制字符")
    try:
        u = urlsplit(raw)
    except ValueError as exc:
        raise apperr.new(apperr.Kind.INVALID, label + "地址无法解析，请检查格式") from exc
    if u.scheme not in ("http", "https"):
        raise apperr.new(apperr.Kind.INVALID, label + "地址必须是 http(s)://host 形式")
    if not (u.netloc or "").strip():
        raise apperr.new(apperr.Kind.INVALID, label + "地址缺少主机名")
    if u.username is not None or "@" in u.netloc:
        raise apperr.new(apperr.Kind.INVALID, label + "地址不能内嵌账号密码")
    if u.query or "?" in raw:
        raise apperr.new(apperr.Kind.INVALID, label + "地址不能包含查询参数")
    # Drop fragment and trailing slashes.
    out = urlunsplit((u.scheme, u.netloc, u.path, "", ""))
    out = out.strip().rstrip("/")
    if not out:
        raise apperr.new(apperr.Kind.INVALID, label + "服务地址不能为空")
    validate_connector_endpoint_ip(out, True, label)
    return out


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = (value or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_BENCHMARK = ipaddress.ip_network("198.18.0.0/15")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_CURRENT_NET = ipaddress.ip_network("0.0.0.0/8")


def _is_go_link_local(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_link_local


def _is_multicast(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_multicast


def _is_unspecified(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_unspecified


def _contains(net: ipaddress.IPv4Network | ipaddress.IPv6Network, ip: Any) -> bool:
    if net.version != ip.version:
        return False
    return ip in net


def is_always_blocked_ip(ip: Any) -> bool:
    if ip is None:
        return True
    if isinstance(ip, str):
        ip = _parse_ip(ip)
        if ip is None:
            return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if _is_go_link_local(ip) or _is_unspecified(ip) or _is_multicast(ip):
        return True
    # Link-local multicast is covered by is_multicast for most implementations;
    # IPv6 ff02::/16 is multicast and link-local; check the common literal ranges.
    if ip.version == 4 and ip in ipaddress.ip_network("224.0.0.0/4"):
        return True
    if ip.version == 6 and ip in ipaddress.ip_network("ff00::/8"):
        return True
    return _contains(_CGNAT, ip) or _contains(_BENCHMARK, ip) or _contains(_NAT64, ip) or _contains(_CURRENT_NET, ip)


def is_blocked_connector_ip(ip: Any, allow_local_or_private: bool) -> bool:
    if isinstance(ip, str):
        ip = _parse_ip(ip)
    if ip is None:
        return True
    if is_always_blocked_ip(ip):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if allow_local_or_private:
        return False
    if ip.is_loopback:
        return not _oauth_insecure_allowed()
    return ip.is_private


def validate_connector_endpoint_ip(raw_url: str, allow_local_or_private: bool, label: str) -> None:
    try:
        u = urlsplit((raw_url or "").strip())
    except ValueError as exc:
        raise apperr.new(apperr.Kind.INVALID, label + "地址格式无效") from exc
    if not u.netloc:
        raise apperr.new(apperr.Kind.INVALID, label + "地址格式无效")
    host = (u.hostname or "").strip("[]")
    ip = _parse_ip(host)
    if ip is not None and is_blocked_connector_ip(ip, allow_local_or_private):
        raise apperr.new(apperr.Kind.INVALID, label + "地址不允许访问受保护的网络网段")


def is_local_or_private_host(host: str) -> bool:
    h = (host or "").strip()
    if not h:
        return False
    split = None
    try:
        split = split_host_port(h)
    except ValueError:
        split = None
    if split is not None:
        h = split[0]
    h = h.strip("[]")
    low = h.lower()
    if low in ("localhost", "host.docker.internal"):
        return True
    ip = _parse_ip(h)
    if ip is None or is_always_blocked_ip(ip):
        return False
    return ip.is_loopback or ip.is_private


def is_connection_refused_err(err: BaseException | None) -> bool:
    if err is None:
        return False
    cause = getattr(err, "__cause__", None)
    if isinstance(cause, OSError) and cause.errno in (
        errno.ECONNREFUSED,
        getattr(errno, "WSAECONNREFUSED", 10061),
    ):
        return True
    if isinstance(err, OSError) and err.errno in (
        errno.ECONNREFUSED,
        getattr(errno, "WSAECONNREFUSED", 10061),
    ):
        return True
    return "connection refused" in str(err).lower()


def is_loopback_hostname(host: str) -> bool:
    low = (host or "").strip().strip("[]").lower()
    return low in ("127.0.0.1", "localhost", "::1")


class NativeHTTPClient:
    """Hardened async HTTP client."""

    def __init__(
        self,
        timeout: float,
        allow_local_insecure_tls: bool = False,
        allow_local_or_private: bool = True,
        label: str = "连接器",
    ) -> None:
        self.timeout = float(timeout)
        self.allow_local_insecure_tls = allow_local_insecure_tls
        self.allow_local_or_private = allow_local_or_private
        self.label = label
        self._client: httpx.AsyncClient | None = None
        self._closed = False

    def _build_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            transport = None
            if native_http_transport_factory is not None:
                transport = native_http_transport_factory()
            verify: bool = not self.allow_local_insecure_tls
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                verify=verify,
                trust_env=False,
                follow_redirects=False,
                transport=transport,
            )
        return self._client

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._closed = True
        if client is not None and not client.is_closed:
            await client.aclose()

    def _validate_host(self, url: str) -> None:
        u = urlsplit(url)
        host = (u.hostname or "").strip("[]")
        if not host:
            raise apperr.new(apperr.Kind.INVALID, self.label + "地址格式无效")
        ip = _parse_ip(host)
        if ip is not None:
            if is_blocked_connector_ip(ip, self.allow_local_or_private):
                raise apperr.new(apperr.Kind.INVALID, self.label + "地址不允许访问")
            return
        if native_http_transport_factory is not None:
            return
        if host.lower() in ("localhost",):
            if is_blocked_connector_ip(_parse_ip("127.0.0.1"), self.allow_local_or_private):
                raise apperr.new(apperr.Kind.INVALID, self.label + "地址不允许访问")
            return
        if host.lower() == "host.docker.internal":
            return
        try:
            infos = socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except OSError as exc:
            raise RuntimeError(self.label + "地址无法解析") from exc
        candidates = [info[4][0] for info in infos]
        for candidate in candidates:
            ip = _parse_ip(candidate)
            if ip is not None and not is_blocked_connector_ip(ip, self.allow_local_or_private):
                return
        raise apperr.new(apperr.Kind.INVALID, self.label + "地址不允许访问")

    async def _send_once(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | str | None = None,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        client = self._build_client()
        kwargs: dict[str, Any] = {"headers": headers}
        if json_body is not None:
            kwargs["json"] = json_body
        elif content is not None:
            kwargs["content"] = content
        if params:
            kwargs["params"] = params
        if timeout is not None and timeout > 0:
            kwargs["timeout"] = timeout
        return await client.request(method, url, **kwargs)

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | str | None = None,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        follow_redirects: bool = True,
    ) -> httpx.Response:
        self._validate_host(url)
        try:
            return await self._request_with_redirects(
                method,
                url,
                headers=headers,
                content=content,
                json_body=json_body,
                params=params,
                timeout=timeout,
                follow_redirects=follow_redirects,
            )
        except Exception as exc:
            if (
                not docker_env_check_hook()
                or not is_connection_refused_err(exc)
            ):
                raise
            u = urlsplit(url)
            if not is_loopback_hostname(u.hostname or ""):
                raise
            retry_url = _swap_host_to_docker(u)
            return await self._request_with_redirects(
                method,
                retry_url,
                headers=headers,
                content=content,
                json_body=json_body,
                params=params,
                timeout=timeout,
                follow_redirects=follow_redirects,
            )

    async def _request_with_redirects(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | str | None = None,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        follow_redirects: bool = True,
    ) -> httpx.Response:
        origin = urlsplit(url)
        origin_scheme, origin_host = origin.scheme.lower(), origin.netloc.lower()
        cur_method = method
        cur_url = url
        cur_content = content
        cur_json = json_body
        cur_params = params
        via = 0
        while True:
            resp = await self._send_once(
                cur_method,
                cur_url,
                headers=headers,
                content=cur_content,
                json_body=cur_json,
                params=cur_params,
                timeout=timeout,
            )
            if not follow_redirects or resp.status_code not in (301, 302, 303, 307, 308):
                return resp
            location = resp.headers.get("location", "")
            if not location:
                return resp
            via += 1
            if via > NATIVE_MAX_REDIRECTS:
                raise RuntimeError(f"上游重定向次数超过 {NATIVE_MAX_REDIRECTS} 次")
            next_url = urljoin(cur_url, location)
            nxt = urlsplit(next_url)
            if nxt.scheme.lower() != origin_scheme or nxt.netloc.lower() != origin_host:
                raise RuntimeError("拒绝跨源重定向，避免凭据泄露")
            if resp.status_code in (301, 302, 303) and cur_method.upper() not in ("GET", "HEAD"):
                cur_method = "GET"
                cur_content = None
                cur_json = None
            cur_url = next_url
            cur_params = None
            self._validate_host(cur_url)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)


def _swap_host_to_docker(u: Any) -> str:
    host = "host.docker.internal"
    port = u.port
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))


def new_native_http_client(
    timeout: float, endpoint: str, allow_local_insecure_tls: bool
) -> NativeHTTPClient:
    return new_native_http_client_with_policy(timeout, endpoint, allow_local_insecure_tls, True)


def new_native_http_client_with_policy(
    timeout: float,
    endpoint: str,
    allow_local_insecure_tls: bool,
    allow_local_or_private: bool,
) -> NativeHTTPClient:
    if timeout <= 0:
        timeout = NATIVE_DEFAULT_TIMEOUT
    try:
        u = urlsplit((endpoint or "").strip())
    except ValueError as exc:
        raise apperr.new(apperr.Kind.INVALID, "连接器服务地址格式无效") from exc
    if not u.netloc:
        raise apperr.new(apperr.Kind.INVALID, "连接器服务地址格式无效")
    validate_connector_endpoint_ip(endpoint, allow_local_or_private, "连接器")
    if allow_local_insecure_tls and not is_local_or_private_host(u.hostname or ""):
        raise apperr.new(apperr.Kind.INVALID, "仅允许对本地或内网地址跳过自签名证书校验")
    return NativeHTTPClient(
        timeout=timeout,
        allow_local_insecure_tls=allow_local_insecure_tls,
        allow_local_or_private=allow_local_or_private,
        label="连接器",
    )


new_guarded_http_transport = lambda allow_local, label: NativeHTTPClient(
    timeout=15.0, allow_local_or_private=allow_local, label=label
)


def strip_token_prefix(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 7 and s[:7].lower() == "bearer ":
        return s[7:].strip()
    if len(s) >= 6 and s[:6].lower() == "token ":
        return s[6:].strip()
    return s


def parse_bool_extra(extra: dict[str, str] | None, key: str, default_val: bool) -> bool:
    if not extra:
        return default_val
    raw = (extra.get(key) or "").strip().lower()
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    return default_val


def normalize_extra_map(inp: dict[str, str] | None) -> dict[str, str] | None:
    if not inp:
        return None
    out: dict[str, str] = {}
    for k, v in inp.items():
        k = (k or "").strip()
        v = (v or "").strip()
        if not k or not v:
            continue
        out[k] = v
    return out or None


def arg_string(value: Any) -> str:
    from .evidence import arg_string as _arg_string

    return _arg_string(value)


def arg_string_list(value: Any) -> list[str]:
    from .evidence import arg_string_list as _arg_string_list

    return _arg_string_list(value)


def extract_search_kb_ids(args: dict[str, Any] | None) -> list[str]:
    args = args or {}
    req_ids = arg_string_list(args.get("knowledge_base_ids"))
    if not req_ids:
        req_ids = arg_string_list(args.get("sources"))
    if not req_ids:
        single = arg_string(args.get("knowledge_base_id")).strip()
        if single:
            req_ids = [single]
    return req_ids


def extract_read_doc_id(args: dict[str, Any] | None) -> str:
    args = args or {}
    for key in ("knowledge_id", "document_id", "doc_id", "path", "id"):
        s = arg_string(args.get(key)).strip()
        if s:
            return s
    return ""


def split_document_chunks(text: str, max_chunk_runes: int) -> list[str]:
    if max_chunk_runes <= 0:
        max_chunk_runes = NATIVE_DEFAULT_CHUNK_RUNES
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    paragraphs = text.split("\n\n")
    chunks: list[str] = []
    cur_parts: list[str] = []
    cur_runes = 0

    def cur_string() -> str:
        return "".join(cur_parts)

    def flush() -> None:
        nonlocal cur_parts, cur_runes
        s = cur_string().strip()
        if s:
            chunks.append(s)
        cur_parts = []
        cur_runes = 0

    def append_segment(seg: str) -> None:
        nonlocal cur_parts, cur_runes
        seg = seg.strip()
        if not seg:
            return
        r = list(seg)
        if len(r) <= max_chunk_runes:
            sep_len = 2 if cur_runes > 0 else 0
            if cur_runes > 0 and cur_runes + sep_len + len(r) > max_chunk_runes:
                flush()
            if cur_runes > 0:
                cur_parts.append("\n\n")
                cur_runes += 2
            cur_parts.append(seg)
            cur_runes += len(r)
            return
        flush()
        for line in seg.split("\n"):
            line = line.strip()
            if not line:
                continue
            lr = list(line)
            if len(lr) > max_chunk_runes:
                flush()
                start = 0
                while start < len(lr):
                    end = min(start + max_chunk_runes, len(lr))
                    part = "".join(lr[start:end]).strip()
                    if part:
                        chunks.append(part)
                    start += max_chunk_runes
                continue
            sep_len = 1 if cur_runes > 0 else 0
            if cur_runes > 0 and cur_runes + sep_len + len(lr) > max_chunk_runes:
                flush()
            if cur_runes > 0:
                cur_parts.append("\n")
                cur_runes += 1
            cur_parts.append(line)
            cur_runes += len(lr)
        flush()

    for p in paragraphs:
        append_segment(p)
    flush()
    return chunks


@dataclass
class NativeReadDocChunk:
    chunk_index: int = 0
    content: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {"chunk_index": self.chunk_index, "content": self.content}


@dataclass
class NativeReadDocParams:
    connection_id: str = ""
    source_id: str = ""
    source_name: str = ""
    document_id: str = ""
    title: str = ""
    file_name: str = ""
    content: str = ""
    offset: int = 0
    limit: int = 0
    query: str = ""
    extra_fields: dict[str, Any] = field(default_factory=dict)
    started: float = field(default_factory=time.monotonic)


def go_json_marshal(value: Any, *, sort_keys: bool = False) -> str:
    text = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=sort_keys,
        allow_nan=False,
    )
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_read_document_result(p: NativeReadDocParams) -> CallResult:
    from .evidence import clip_catalog_text

    offset = p.offset
    offset = max(offset, 0)
    limit = p.limit
    if limit <= 0 or limit > 50:
        limit = 20
    all_chunks = split_document_chunks(p.content, NATIVE_DEFAULT_CHUNK_RUNES)
    total = len(all_chunks)

    collected: list[NativeReadDocChunk] = []
    if offset < total:
        end = min(offset + limit, total)
        for i in range(offset, end):
            collected.append(NativeReadDocChunk(chunk_index=i, content=all_chunks[i]))

    q = (p.query or "").strip().lower()
    if q and collected:
        words = q.split()
        filtered = []
        for ch in collected:
            low = ch.content.lower()
            matched = all((w in low) for w in words)
            if matched:
                filtered.append(ch)
        collected = filtered

    status = KnowledgeStatusHit if collected else KnowledgeStatusEmpty
    title = first_non_empty(p.title, p.file_name, p.document_id)
    file_name = (p.file_name or "").strip()

    payload: dict[str, Any] = {
        "knowledge_id": p.document_id,
        "total": total,
        "offset": offset,
        "limit": limit,
        "chunks": [c.to_wire() for c in collected],
        "title": title,
    }
    if file_name:
        payload["file_name"] = file_name
    if (p.source_id or "").strip():
        payload["knowledge_base_id"] = p.source_id.strip()
    if (p.source_name or "").strip():
        payload["knowledge_base_name"] = p.source_name.strip()
    for k, v in p.extra_fields.items():
        if k and v is not None:
            payload[k] = v

    evidences: list[domain_models.KnowledgeEvidence] = []
    targets: list[str] = []
    if collected:
        for ch in collected:
            evidences.append(
                domain_models.KnowledgeEvidence(
                    connection_id=p.connection_id,
                    source_id=(p.source_id or "").strip(),
                    source_name=clip_catalog_text(p.source_name, 120),
                    document_id=p.document_id,
                    title=clip_catalog_text(title, 120),
                    file_name=clip_catalog_text(file_name, 120),
                    locator=f"chunk #{ch.chunk_index}",
                )
            )
        lbl = clip_catalog_text(first_non_empty(p.file_name, title, p.document_id), 120)
        if lbl:
            targets.append(lbl)

    raw = go_json_marshal(payload, sort_keys=True)
    latency_ms = int((time.monotonic() - p.started) * 1000)
    return CallResult(
        status=status,
        text=raw,
        hits=len(collected),
        targets=targets,
        evidences=evidences,
        citeable=True,
        latency_ms=latency_ms,
    )


def build_list_kbs_result(sources: list[Source], scope: SourceScope, started: float) -> CallResult:
    from .evidence import clip_catalog_text  # noqa: F401  # keep parity with error path imports

    kept: list[Source] = []
    targets: list[str] = []
    for src in sources:
        if not scope.allows(src.id):
            continue
        kept.append(src)
        if len(targets) < 5:
            name = first_non_empty(src.name, src.id)
            if name:
                targets.append(name)
    status = KnowledgeStatusHit if kept else KnowledgeStatusEmpty
    payload = {
        "knowledge_bases": [s.to_wire() for s in kept],
        "status": status,
    }
    raw = go_json_marshal(payload, sort_keys=True)
    return CallResult(
        status=status,
        text=raw,
        hits=len(kept),
        targets=targets,
        citeable=False,
        latency_ms=int((time.monotonic() - started) * 1000),
    )


def paginate_slice(items: list[Any], page: int, page_size: int) -> tuple[list[Any], int, int, int]:
    if page <= 0:
        page = 1
    if page_size <= 0 or page_size > 100:
        page_size = 20
    total = len(items)
    start = (page - 1) * page_size
    if start >= total:
        return [], total, page, page_size
    end = min(start + page_size, total)
    return items[start:end], total, page, page_size


def index_runes_fold(haystack: list[str] | str, needle: list[str] | str) -> int:
    hay = list(haystack)
    ned = list(needle)
    n = len(ned)
    if n == 0 or len(hay) < n:
        return -1
    limit = len(hay) - n
    ned_low = "".join(ned).lower()
    for i in range(limit + 1):
        if "".join(hay[i : i + n]).lower() == ned_low:
            return i
    return -1


def extract_keyword_snippet(content: str, query: str, max_runes: int) -> str:
    if max_runes <= 0:
        max_runes = 240
    content = (content or "").strip()
    if not content:
        return ""
    q = (query or "").strip()
    if not q:
        return clip_text(content, max_runes)
    words = q.split()
    all_chars = list(content)
    best_idx = -1
    for w in words:
        wr = list(w)
        if not wr:
            continue
        idx = index_runes_fold(all_chars, wr)
        if idx >= 0 and (best_idx < 0 or idx < best_idx):
            best_idx = idx
    if best_idx < 0:
        return clip_text(content, max_runes)
    start = best_idx - max_runes // 4
    start = max(start, 0)
    end = min(start + max_runes, len(all_chars))
    snippet = "".join(all_chars[start:end]).strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(all_chars):
        snippet += "…"
    return snippet


__all__ = [
    "NATIVE_DEFAULT_CHUNK_RUNES",
    "NATIVE_DEFAULT_TIMEOUT",
    "NATIVE_MAX_ERROR_BYTES",
    "NATIVE_MAX_REDIRECTS",
    "NATIVE_MAX_RESPONSE_BYTES",
    "NativeHTTPClient",
    "NativeReadDocChunk",
    "NativeReadDocParams",
    "arg_string",
    "arg_string_list",
    "build_list_kbs_result",
    "build_read_document_result",
    "docker_env_check_hook",
    "extract_keyword_snippet",
    "extract_read_doc_id",
    "extract_search_kb_ids",
    "go_json_marshal",
    "index_runes_fold",
    "is_always_blocked_ip",
    "is_blocked_connector_ip",
    "is_connection_refused_err",
    "is_local_or_private_host",
    "is_loopback_hostname",
    "native_read_only_tool_definitions",
    "native_read_only_tool_names",
    "new_guarded_http_transport",
    "new_native_http_client",
    "new_native_http_client_with_policy",
    "normalize_extra_map",
    "paginate_slice",
    "parse_bool_extra",
    "split_document_chunks",
    "strip_token_prefix",
    "validate_connector_endpoint_ip",
    "validate_native_base_url",
]