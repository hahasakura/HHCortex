"""OAuth helpers: presets, PKCE, signed state, and hardened token requests."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from hhcortex import apperr
from hhcortex.domain import models as domain_models

from . import connector_common
from .connector import clean_list, first_non_empty, truncate_runes
from .connector_common import (
    _parse_ip,
    is_blocked_connector_ip,
)
from .crypto import SecretError, platform_secret_material, redact_secrets

OAuthModeNone = "none"
OAuthModeAuto = "auto"
OAuthModePreset = "preset"
OAuthModeCustom = "custom"

OAuthAuthMethodPost = "client_secret_post"
OAuthAuthMethodBasic = "client_secret_basic"
OAuthAuthMethodNone = "none"
OAuthAuthMethodJSON = "json_body"

OAUTH_HTTP_TIMEOUT = 15.0
OAUTH_MAX_BODY = 64 * 1024
OAUTH_STATE_TTL = 600
OAUTH_REFRESH_SKEW = 60
OAUTH_PENDING_MAX = 1024


@dataclass
class OAuthProviderPreset:
    key: str = ""
    name: str = ""
    authorize_url: str = ""
    token_url: str = ""
    scopes: list[str] = field(default_factory=list)
    auth_method: str = ""
    token_header: str = ""
    token_prefix: str = ""
    supports_dcr: bool = False
    scopes_env: str = ""


def builtin_oauth_presets() -> list[OAuthProviderPreset]:
    return [
        OAuthProviderPreset(
            key="feishu",
            name="飞书 / Lark",
            authorize_url="https://accounts.feishu.cn/open-apis/authen/v1/authorize",
            token_url="https://mcp.feishu.cn/oauth/token",
            auth_method=OAuthAuthMethodJSON,
            token_header="X-Lark-MCP-UAT",
            token_prefix="",
            supports_dcr=True,
            scopes_env="HHCORTEX_OAUTH_FEISHU_SCOPES",
        ),
        OAuthProviderPreset(
            key="tencent_docs",
            name="腾讯文档",
            authorize_url="https://docs.qq.com/oauth/v2/authorize",
            token_url="https://docs.qq.com/oauth/v2/token",
            scopes=["all"],
            auth_method=OAuthAuthMethodPost,
            token_header="Authorization",
            token_prefix="",
            supports_dcr=False,
            scopes_env="HHCORTEX_OAUTH_TENCENT_DOCS_SCOPES",
        ),
        OAuthProviderPreset(
            key="lexiang",
            name="乐享知识库",
            authorize_url="https://lexiang.tencent.com/oauth2/authorize",
            token_url="https://lexiang.tencent.com/oauth2/token",
            scopes=["knowledge:read"],
            auth_method=OAuthAuthMethodPost,
            token_header="Authorization",
            token_prefix="Bearer ",
            supports_dcr=False,
            scopes_env="HHCORTEX_OAUTH_LEXIANG_SCOPES",
        ),
        OAuthProviderPreset(
            key="notion",
            name="Notion",
            authorize_url="https://api.notion.com/v1/oauth/authorize",
            token_url="https://api.notion.com/v1/oauth/token",
            auth_method=OAuthAuthMethodBasic,
            token_header="Authorization",
            token_prefix="Bearer ",
            supports_dcr=False,
            scopes_env="HHCORTEX_OAUTH_NOTION_SCOPES",
        ),
    ]


def find_oauth_preset(key: str) -> tuple[OAuthProviderPreset, bool]:
    key = (key or "").strip().lower()
    for p in builtin_oauth_presets():
        if p.key == key:
            return p, True
    return OAuthProviderPreset(), False


@dataclass
class OAuthAppCredentials:
    client_id: str = ""
    client_secret: str = ""
    scopes: list[str] = field(default_factory=list)


def env_oauth_app(preset: str) -> OAuthAppCredentials:
    key = (preset or "").strip().upper()
    for ch in ("-", ".", " "):
        key = key.replace(ch, "_")
    return OAuthAppCredentials(
        client_id=(os.environ.get("HHCORTEX_OAUTH_" + key + "_CLIENT_ID") or "").strip(),
        client_secret=(os.environ.get("HHCORTEX_OAUTH_" + key + "_CLIENT_SECRET") or "").strip(),
        scopes=split_oauth_scopes(os.environ.get("HHCORTEX_OAUTH_" + key + "_SCOPES") or ""),
    )


def split_oauth_scopes(raw: str) -> list[str]:
    if not raw:
        return []
    parts: list[str] = []
    cur: list[str] = []
    for ch in raw:
        if ch in (",", " ", "\t", "\n"):
            if cur:
                parts.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return clean_list(parts)


oauth_rand_reader: Callable[[int], bytes] = secrets.token_bytes


def _read_full(n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = oauth_rand_reader(n - len(buf))
        if not chunk:
            raise ValueError("EOF")
        buf.extend(chunk)
    return bytes(buf[:n])


def new_pkce() -> tuple[str, str]:
    try:
        buf = _read_full(32)
    except Exception as exc:
        raise RuntimeError(f"生成 PKCE 校验值失败：{exc}") from exc
    verifier = base64.urlsafe_b64encode(buf).decode("ascii").rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("utf-8")).digest()).decode("ascii").rstrip("=")
    return verifier, challenge


@dataclass
class OAuthStatePayload:
    nonce: str = ""
    exp: int = 0


def oauth_state_secret() -> str:
    try:
        material = platform_secret_material()
    except SecretError as exc:
        raise RuntimeError(str(exc)) from exc
    return hashlib.sha256(("hhcortex/knowledge/oauth-state/v1\x00" + material).encode("utf-8")).hexdigest()


def _base36(n: int) -> str:
    if n == 0:
        return "0"
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    sign = ""
    if n < 0:
        sign = "-"
        n = -n
    out: list[str] = []
    while n:
        n, r = divmod(n, 36)
        out.append(digits[r])
    return sign + "".join(reversed(out))


def sign_state(secret: str, payload: OAuthStatePayload) -> str:
    raw = payload.nonce + "." + _base36(payload.exp)
    sig = hmac.new(secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    return raw + "." + sig


def verify_state(secret: str, state: str) -> OAuthStatePayload:
    return verify_state_at(secret, state, dt.datetime.now(dt.UTC))


def verify_state_at(secret: str, state: str, now: dt.datetime) -> OAuthStatePayload:
    parts = (state or "").strip().split(".")
    if len(parts) != 3 or not parts[0] or not parts[1] or not parts[2]:
        raise ValueError("授权状态格式无效")
    raw = parts[0] + "." + parts[1]
    expected = hmac.new(secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode("utf-8"), parts[2].encode("utf-8")):
        raise ValueError("授权状态签名无效")
    try:
        exp = int(parts[1], 36)
    except ValueError as exc:
        raise ValueError("授权状态格式无效") from exc
    if int(now.timestamp()) > exp:
        raise ValueError("授权状态已过期")
    return OAuthStatePayload(nonce=parts[0], exp=exp)


def verify_oauth_state_nonce(state: str) -> str:
    secret = oauth_state_secret()
    return verify_state(secret, state).nonce


def validate_auth_url(raw: str) -> None:
    raw = (raw or "").strip()
    for ch in raw:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise ValueError("OAuth 地址无法解析")
    if ":" not in raw:
        raise ValueError("OAuth 地址仅支持 http/https")
    scheme = raw.split(":", 1)[0]
    if scheme not in ("http", "https"):
        raise ValueError("OAuth 地址仅支持 http/https")
    try:
        u = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("OAuth 地址无法解析") from exc
    if not (u.netloc or "").strip() or not (u.hostname or "").strip():
        raise ValueError("OAuth 地址缺少主机名")


oauth_allow_loopback_for_test = False


def oauth_insecure_allowed() -> bool:
    if oauth_allow_loopback_for_test:
        return True
    return (os.environ.get("HHCORTEX_KNOWLEDGE_OAUTH_INSECURE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def blocked_oauth_ip(ip: Any) -> bool:
    return is_blocked_connector_ip(ip, False)


def _validate_oauth_host(raw_url: str) -> None:
    try:
        u = urlsplit(raw_url)
    except ValueError as exc:
        raise RuntimeError("OAuth 地址无效") from exc
    host = (u.hostname or "").strip("[]")
    if not host:
        raise RuntimeError("OAuth 地址无效")
    ip = _parse_ip(host)
    if ip is not None:
        if blocked_oauth_ip(ip):
            raise RuntimeError("OAuth 地址不允许访问")
        return
    if connector_common.native_http_transport_factory is not None:
        return
    if host.lower() == "localhost":
        if blocked_oauth_ip(_parse_ip("127.0.0.1")):
            raise RuntimeError("OAuth 地址不允许访问")
        return
    import socket

    try:
        infos = socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RuntimeError("OAuth 地址无法解析") from exc
    for info in infos:
        ip = _parse_ip(info[4][0])
        if ip is not None and not blocked_oauth_ip(ip):
            return
    raise RuntimeError("OAuth 地址不允许访问")


async def _oauth_fetch_raw(
    method: str,
    raw_url: str,
    content_type: str,
    payload: bytes,
    basic_user: str,
    basic_pass: str,
) -> tuple[int, httpx.Headers, bytes]:
    validate_auth_url(raw_url)
    headers: dict[str, str] = {}
    if content_type:
        headers["Content-Type"] = content_type
    headers["Accept"] = "application/json"
    headers["User-Agent"] = "hhcortex-knowledge-oauth/1.0"
    if basic_user or basic_pass:
        token = base64.b64encode(f"{basic_user}:{basic_pass}".encode()).decode("ascii")
        headers["Authorization"] = "Basic " + token
    transport = (
        connector_common.native_http_transport_factory()
        if connector_common.native_http_transport_factory is not None
        else None
    )
    origin = urlsplit(raw_url)
    cur_method = method
    cur_url = raw_url
    cur_body = payload if method.upper() not in ("GET", "HEAD") else None
    via = 0
    async with httpx.AsyncClient(
        timeout=OAUTH_HTTP_TIMEOUT,
        verify=True,
        trust_env=False,
        follow_redirects=False,
        transport=transport,
    ) as client:
        while True:
            _validate_oauth_host(cur_url)
            try:
                resp = await client.request(cur_method, cur_url, headers=headers, content=cur_body)
            except Exception as exc:
                raise RuntimeError(str(exc)) from exc
            if resp.status_code not in (301, 302, 303, 307, 308):
                body = resp.content[:OAUTH_MAX_BODY] if resp.content else b""
                return resp.status_code, resp.headers, body
            location = resp.headers.get("location", "")
            if not location:
                body = resp.content[:OAUTH_MAX_BODY] if resp.content else b""
                return resp.status_code, resp.headers, body
            via += 1
            if via >= 5:
                raise RuntimeError("OAuth 请求重定向次数过多")
            next_url = str(httpx.URL(cur_url).join(location))
            nxt = urlsplit(next_url)
            if nxt.scheme.lower() != origin.scheme.lower() or nxt.netloc.lower() != origin.netloc.lower():
                raise RuntimeError("OAuth 请求禁止跨源重定向")
            try:
                validate_auth_url(next_url)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            if resp.status_code in (301, 302, 303) and cur_method.upper() not in ("GET", "HEAD"):
                cur_method = "GET"
                cur_body = None
            cur_url = next_url


async def oauth_fetch(
    method: str,
    raw_url: str,
    content_type: str = "",
    payload: bytes | None = None,
    basic_user: str = "",
    basic_pass: str = "",
) -> tuple[int, dict[str, str], bytes]:
    status, headers, body = await _oauth_fetch_raw(
        method, raw_url, content_type, payload or b"", basic_user, basic_pass
    )
    return status, {k.lower(): v for k, v in headers.items()}, body


@dataclass
class TokenRequest:
    token_url: str = ""
    grant_type: str = ""
    code: str = ""
    redirect_uri: str = ""
    code_verifier: str = ""
    client_id: str = ""
    client_secret: str = ""
    auth_method: str = ""
    refresh_token: str = ""
    resource: str = ""
    scope: str = ""


@dataclass
class TokenResponse:
    access_token: str = ""
    refresh_token: str = ""
    expires_in: int = 0
    scope: str = ""


async def exchange_token(req: TokenRequest) -> TokenResponse:
    token_url = (req.token_url or "").strip()
    if not token_url:
        raise ValueError("缺少 OAuth Token 地址")
    grant = first_non_empty(req.grant_type, "authorization_code")
    method = (req.auth_method or "").strip().lower() or OAuthAuthMethodPost
    values: dict[str, str] = {"grant_type": grant}
    if req.code:
        values["code"] = req.code
    if req.redirect_uri:
        values["redirect_uri"] = req.redirect_uri
    if req.code_verifier:
        values["code_verifier"] = req.code_verifier
    if req.client_id:
        values["client_id"] = req.client_id
    if req.resource:
        values["resource"] = req.resource
    if req.refresh_token:
        values["refresh_token"] = req.refresh_token
    if req.scope:
        values["scope"] = req.scope
    basic_user = basic_pass = ""
    if method == OAuthAuthMethodJSON:
        payload_map = dict(values)
        if req.client_secret:
            payload_map["client_secret"] = req.client_secret
        body = json.dumps(payload_map, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        content_type = "application/json"
    elif method == OAuthAuthMethodBasic:
        basic_user, basic_pass = req.client_id, req.client_secret
        body = encode_oauth_form(values).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    else:
        if req.client_secret:
            values["client_secret"] = req.client_secret
        body = encode_oauth_form(values).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    try:
        status, _, resp_body = await oauth_fetch("POST", token_url, content_type, body, basic_user, basic_pass)
    except Exception as exc:
        raise RuntimeError(f"OAuth 令牌请求失败：{exc}") from exc
    if status < 200 or status >= 300:
        desc = oauth_error_description(resp_body)
        if desc:
            raise RuntimeError(f"OAuth 令牌请求失败（HTTP {status}）：{desc}")
        raise RuntimeError(f"OAuth 令牌请求失败（HTTP {status}）")
    return parse_token_response(resp_body)


def encode_oauth_form(values: dict[str, str]) -> str:
    return urlencode(sorted(values.items()))


def _json_string(raw: Any) -> str:
    return raw if isinstance(raw, str) else ""


def _json_int(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError:
            return 0
    return 0


def parse_token_response(raw: bytes) -> TokenResponse:
    try:
        top = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("OAuth 令牌响应无法解析") from exc
    if not isinstance(top, dict):
        raise RuntimeError("OAuth 令牌响应无法解析")
    if "code" in top:
        code = _json_int(top.get("code"))
        if code != 0:
            desc = first_non_empty(
                _json_string(top.get("msg")),
                _json_string(top.get("message")),
                _json_string(top.get("error_description")),
                _json_string(top.get("error")),
            )
            if not desc:
                desc = f"code={code}"
            raise RuntimeError(f"OAuth 令牌接口返回错误：{truncate_runes(desc, 200)}")
    err_text = _json_string(top.get("error"))
    if err_text:
        desc = first_non_empty(_json_string(top.get("error_description")), err_text)
        raise RuntimeError(f"OAuth 令牌接口返回错误：{truncate_runes(desc, 200)}")
    candidates: list[dict[str, Any]] = [top]
    nested = top.get("data")
    if isinstance(nested, dict):
        candidates.append(nested)
    for m in candidates:
        access = _json_string(m.get("access_token")).strip()
        if not access:
            continue
        expires = _json_int(m.get("expires_in"))
        out = TokenResponse(
            access_token=access,
            refresh_token=_json_string(m.get("refresh_token")).strip(),
            expires_in=expires,
            scope=_json_string(m.get("scope")).strip(),
        )
        if out.expires_in <= 0:
            out.expires_in = _json_int(m.get("expires_in_seconds"))
        return out
    desc = oauth_error_description(raw)
    if desc:
        raise RuntimeError(f"OAuth 令牌接口返回错误：{desc}")
    raise RuntimeError("OAuth 令牌响应缺少 access_token")


def oauth_error_description(raw: bytes) -> str:
    try:
        m = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(m, dict):
        return ""
    code = _json_int(m.get("code"))
    if code != 0:
        return truncate_runes(
            first_non_empty(_json_string(m.get("msg")), _json_string(m.get("message")), f"code={code}"), 200
        )
    return truncate_runes(
        first_non_empty(
            _json_string(m.get("error_description")),
            _json_string(m.get("message")),
            _json_string(m.get("error")),
            _json_string(m.get("msg")),
        ),
        200,
    )


async def refresh_token(req: TokenRequest) -> TokenResponse:
    req.grant_type = "refresh_token"
    return await exchange_token(req)


def token_expiry(resp: TokenResponse, now: dt.datetime) -> dt.datetime | None:
    if resp.expires_in <= 0:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)
    return (now + dt.timedelta(seconds=resp.expires_in)).astimezone(dt.UTC)


def oauth_token_header(cfg: domain_models.KnowledgeConnectorConfig) -> tuple[str, str]:
    header = ((cfg.extra or {}).get("oauthTokenHeader") or "").strip() or "Authorization"
    extra = cfg.extra or {}
    if "oauthTokenPrefix" in extra:
        prefix = extra.get("oauthTokenPrefix", "")
    else:
        prefix = "Bearer "
    return header, prefix


def oauth_mode(cfg: domain_models.KnowledgeConnectorConfig) -> str:
    mode = ((cfg.extra or {}).get("oauthMode") or "").strip().lower()
    return mode or OAuthModeNone


def oauth_mode_active(cfg: domain_models.KnowledgeConnectorConfig) -> bool:
    return oauth_mode(cfg) != OAuthModeNone


def resolve_oauth_preset(cfg: domain_models.KnowledgeConnectorConfig) -> OAuthProviderPreset:
    p, ok = find_oauth_preset((cfg.extra or {}).get("oauthPreset") or "")
    return p if ok else OAuthProviderPreset()


def cimd_enabled() -> bool:
    return (os.environ.get("HHCORTEX_OAUTH_CIMD_ENABLED") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def cimd_client_id(base_url: str) -> str:
    if not cimd_enabled():
        return ""
    base = (base_url or "").strip().rstrip("/")
    if not base.startswith("https://"):
        return ""
    return base + "/oauth-client-metadata.json"


def parse_secret_expiry(raw: str) -> dt.datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    text = raw
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def oauth_upstream_error(
    err: BaseException | None, secret: domain_models.KnowledgeConnectorSecret, *extra: str
) -> Exception | None:
    if err is None:
        return None
    message = redact_secrets(str(err), secret)
    from .service_oauth import redact_oauth_sensitive

    message = redact_oauth_sensitive(message, *extra)
    return apperr.new(apperr.Kind.UPSTREAM, truncate_runes(message, 300))


__all__ = [
    "OAUTH_HTTP_TIMEOUT",
    "OAUTH_MAX_BODY",
    "OAUTH_PENDING_MAX",
    "OAUTH_REFRESH_SKEW",
    "OAUTH_STATE_TTL",
    "OAuthAppCredentials",
    "OAuthAuthMethodBasic",
    "OAuthAuthMethodJSON",
    "OAuthAuthMethodNone",
    "OAuthAuthMethodPost",
    "OAuthModeAuto",
    "OAuthModeCustom",
    "OAuthModeNone",
    "OAuthModePreset",
    "OAuthProviderPreset",
    "OAuthStatePayload",
    "TokenRequest",
    "TokenResponse",
    "blocked_oauth_ip",
    "builtin_oauth_presets",
    "cimd_client_id",
    "cimd_enabled",
    "encode_oauth_form",
    "env_oauth_app",
    "exchange_token",
    "find_oauth_preset",
    "new_pkce",
    "oauth_allow_loopback_for_test",
    "oauth_error_description",
    "oauth_fetch",
    "oauth_insecure_allowed",
    "oauth_mode",
    "oauth_mode_active",
    "oauth_rand_reader",
    "oauth_state_secret",
    "oauth_token_header",
    "oauth_upstream_error",
    "parse_secret_expiry",
    "parse_token_response",
    "refresh_token",
    "resolve_oauth_preset",
    "sign_state",
    "split_oauth_scopes",
    "token_expiry",
    "validate_auth_url",
    "verify_oauth_state_nonce",
    "verify_state",
    "verify_state_at",
]