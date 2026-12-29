"""OAuth protected-resource and authorization-server discovery helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from .connector import clean_list, first_non_empty, truncate_runes
from .oauth import (
    OAuthAuthMethodBasic,
    oauth_error_description,
    oauth_fetch,
    validate_auth_url,
)


@dataclass
class ResourceMeta:
    resource: str = ""
    authorization_servers: list[str] = field(default_factory=list)
    scopes_supported: list[str] = field(default_factory=list)


@dataclass
class AuthServerMeta:
    issuer: str = ""
    authorization_endpoint: str = ""
    token_endpoint: str = ""
    registration_endpoint: str = ""
    scopes_supported: list[str] = field(default_factory=list)
    token_endpoint_auth_methods_supported: list[str] = field(default_factory=list)
    code_challenge_methods_supported: list[str] = field(default_factory=list)
    resource_indicators_supported: bool = False
    client_id_metadata_document_supported: bool = False


@dataclass
class ClientRegistration:
    client_id: str = ""
    client_secret: str = ""
    token_endpoint_auth_method: str = ""


def _is_auth_param_boundary(ch: str) -> bool:
    return ch in (" ", "\t", ",", ";")


def parse_auth_param(header: str, name: str) -> str:
    header = (header or "").strip()
    if not header or not name:
        return ""
    lower = header.lower()
    needle = name.lower()
    offset = 0
    while offset < len(lower):
        idx = lower.find(needle, offset)
        if idx < 0:
            return ""
        if idx > 0:
            prev = header[idx - 1]
            if not _is_auth_param_boundary(prev):
                offset = idx + len(needle)
                continue
        j = idx + len(needle)
        while j < len(header) and header[j] in (" ", "\t"):
            j += 1
        if j >= len(header) or header[j] != "=":
            offset = idx + len(needle)
            continue
        j += 1
        while j < len(header) and header[j] in (" ", "\t"):
            j += 1
        if j >= len(header):
            return ""
        if header[j] == '"':
            out: list[str] = []
            k = j + 1
            while k < len(header):
                if header[k] == "\\" and k + 1 < len(header):
                    out.append(header[k + 1])
                    k += 2
                    continue
                if header[k] == '"':
                    return "".join(out).strip()
                out.append(header[k])
                k += 1
            return "".join(out).strip()
        k = j
        while k < len(header) and header[k] not in (",", " ", "\t"):
            k += 1
        return header[j:k].strip()
    return ""


def canonical_resource(raw: str) -> str:
    text = (raw or "").strip()
    try:
        u = urlsplit(text)
    except ValueError:
        return text
    if not u.scheme or not u.netloc:
        return text
    host = u.hostname or ""
    try:
        port = u.port
    except ValueError:
        port = None
    netloc = host.lower()
    if ":" in netloc and not netloc.startswith("["):
        netloc = "[" + netloc + "]"
    if port is not None:
        netloc += f":{port}"
    path = u.path or "/"
    query = u.query
    return urlunsplit((u.scheme.lower(), netloc, path, query, ""))


def _escaped_path(path: str) -> str:
    return quote(path, safe="/:@!$&'()*+,;=-._~")


def oauth_well_known_candidates(base: Any, suffix: str) -> list[str]:
    scheme = base.scheme
    netloc = base.netloc
    origin = scheme + "://" + netloc
    path = _escaped_path(base.path or "").rstrip("/")
    out: list[str] = []
    if path:
        out.append(origin + "/.well-known/" + suffix + path)
    out.append(origin + "/.well-known/" + suffix)
    if path:
        full = urlunsplit((scheme, netloc, base.path or "", base.query, "")).rstrip("/")
        out.append(full + "/.well-known/" + suffix)
    return clean_list(out)


async def fetch_oauth_json(raw_url: str, target_cls: Any) -> Any:
    status, _, body = await oauth_fetch("GET", raw_url)
    if status < 200 or status >= 300:
        raise RuntimeError(f"HTTP {status}")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("响应不是合法 JSON") from exc
    return _decode_meta(target_cls, parsed)


def _str_list(v: Any) -> list[str]:
    if isinstance(v, list):
        return [x for x in v if isinstance(x, str)]
    return []


def _decode_meta(cls: Any, parsed: Any) -> Any:
    if not isinstance(parsed, dict):
        parsed = {}
    if cls is ResourceMeta:
        return ResourceMeta(
            resource=parsed.get("resource") if isinstance(parsed.get("resource"), str) else "",
            authorization_servers=_str_list(parsed.get("authorization_servers")),
            scopes_supported=_str_list(parsed.get("scopes_supported")),
        )
    if cls is AuthServerMeta:
        return AuthServerMeta(
            issuer=parsed.get("issuer") if isinstance(parsed.get("issuer"), str) else "",
            authorization_endpoint=parsed.get("authorization_endpoint")
            if isinstance(parsed.get("authorization_endpoint"), str)
            else "",
            token_endpoint=parsed.get("token_endpoint") if isinstance(parsed.get("token_endpoint"), str) else "",
            registration_endpoint=parsed.get("registration_endpoint")
            if isinstance(parsed.get("registration_endpoint"), str)
            else "",
            scopes_supported=_str_list(parsed.get("scopes_supported")),
            token_endpoint_auth_methods_supported=_str_list(
                parsed.get("token_endpoint_auth_methods_supported")
            ),
            code_challenge_methods_supported=_str_list(parsed.get("code_challenge_methods_supported")),
            resource_indicators_supported=bool(parsed.get("resource_indicators_supported")),
            client_id_metadata_document_supported=bool(
                parsed.get("client_id_metadata_document_supported")
            ),
        )
    return parsed


async def discover_protected_resource(endpoint: str, www_auth: str) -> ResourceMeta:
    text = (endpoint or "").strip()
    try:
        u = urlsplit(text)
    except ValueError as exc:
        raise RuntimeError("MCP 服务地址无效，无法发现 OAuth 元数据") from exc
    if not u.scheme or not u.netloc:
        raise RuntimeError("MCP 服务地址无效，无法发现 OAuth 元数据")
    raw = parse_auth_param(www_auth, "resource_metadata")
    if raw:
        try:
            meta = await fetch_oauth_json(raw, ResourceMeta)
            if meta.authorization_servers:
                if not meta.resource.strip():
                    meta.resource = canonical_resource(endpoint)
                return meta
        except Exception:
            pass
    for candidate in oauth_well_known_candidates(u, "oauth-protected-resource"):
        try:
            meta = await fetch_oauth_json(candidate, ResourceMeta)
        except Exception:
            continue
        if not meta.authorization_servers:
            continue
        if not meta.resource.strip():
            meta.resource = canonical_resource(endpoint)
        return meta
    return ResourceMeta(
        resource=canonical_resource(endpoint),
        authorization_servers=[u.scheme + "://" + u.netloc],
    )


async def discover_auth_server(issuer: str) -> AuthServerMeta:
    text = (issuer or "").strip()
    try:
        base = urlsplit(text)
    except ValueError as exc:
        raise RuntimeError("OAuth 授权服务器地址无效") from exc
    if not base.scheme or not base.netloc:
        raise RuntimeError("OAuth 授权服务器地址无效")
    candidates = oauth_well_known_candidates(base, "oauth-authorization-server")
    candidates += oauth_well_known_candidates(base, "openid-configuration")
    last_err: Exception | None = None
    for candidate in clean_list(candidates):
        try:
            meta = await fetch_oauth_json(candidate, AuthServerMeta)
        except Exception as exc:
            last_err = exc
            continue
        if not meta.authorization_endpoint.strip() or not meta.token_endpoint.strip():
            last_err = RuntimeError("授权服务器元数据缺少 endpoint")
            continue
        try:
            validate_auth_url(meta.authorization_endpoint)
            validate_auth_url(meta.token_endpoint)
        except ValueError:
            last_err = RuntimeError("授权服务器 endpoint 不是 http/https")
            continue
        if not meta.issuer:
            meta.issuer = issuer.rstrip("/")
        return meta
    if last_err is None:
        last_err = RuntimeError("未找到授权服务器元数据")
    raise last_err


async def probe_www_authenticate(endpoint: str) -> str:
    payload = (
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05",'
        b'"capabilities":{},"clientInfo":{"name":"agentflow","version":"1.0.0"}}}'
    )
    try:
        status, headers, _ = await oauth_fetch("POST", endpoint, "application/json", payload)
    except Exception:
        return ""
    if status >= 200 and status < 300:
        return ""
    return (headers.get("www-authenticate") or headers.get("WWW-Authenticate") or "").strip()


async def register_client(reg_endpoint: str, redirect_uri: str, client_name: str) -> ClientRegistration:
    validate_auth_url(reg_endpoint)
    name = (client_name or "").strip() or "HHCortex Knowledge"
    payload = json.dumps(
        {
            "client_name": name,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": OAuthAuthMethodBasic,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        status, _, body = await oauth_fetch("POST", reg_endpoint, "application/json", payload)
    except Exception as exc:
        raise RuntimeError(f"OAuth 动态客户端注册失败：{exc}") from exc
    if status < 200 or status >= 300:
        desc = oauth_error_description(body)
        if desc:
            raise RuntimeError(f"OAuth 动态客户端注册失败（HTTP {status}）：{desc}")
        raise RuntimeError(f"OAuth 动态客户端注册失败（HTTP {status}）")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("OAuth 动态客户端注册响应无法解析") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("OAuth 动态客户端注册响应无法解析")
    err = parsed.get("error") if isinstance(parsed.get("error"), str) else ""
    err_desc = parsed.get("error_description") if isinstance(parsed.get("error_description"), str) else ""
    if err:
        raise RuntimeError(f"OAuth 动态客户端注册失败：{truncate_runes(first_non_empty(err_desc, err), 200)}")
    client_id = parsed.get("client_id") if isinstance(parsed.get("client_id"), str) else ""
    if not client_id.strip():
        raise RuntimeError("OAuth 动态客户端注册响应缺少 client_id")
    method = parsed.get("token_endpoint_auth_method")
    method = method.strip() if isinstance(method, str) else ""
    if not method:
        method = OAuthAuthMethodBasic
    secret = parsed.get("client_secret") if isinstance(parsed.get("client_secret"), str) else ""
    return ClientRegistration(
        client_id=client_id.strip(),
        client_secret=secret.strip(),
        token_endpoint_auth_method=method,
    )


__all__ = [
    "AuthServerMeta",
    "ClientRegistration",
    "ResourceMeta",
    "canonical_resource",
    "discover_auth_server",
    "discover_protected_resource",
    "fetch_oauth_json",
    "oauth_well_known_candidates",
    "parse_auth_param",
    "probe_www_authenticate",
    "register_client",
]