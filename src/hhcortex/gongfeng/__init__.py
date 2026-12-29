"""Gongfeng (工蜂) OAuth endpoints.

The OAuth access token is used as the
user-scoped Git credential, so the repository scopes are always requested.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .. import config

REPOSITORY_SCOPE = "read_repository write_repository"
DEFAULT_TTL_SECONDS = 2 * 60 * 60
MAX_RESPONSE_BYTES = 64 << 10
HTTP_TIMEOUT_SECONDS = 15.0
_INVALID_PERCENT_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")

ENV_CLIENT_ID = "AGENTFLOW_GONGFENG_OAUTH_CLIENT_ID"
ENV_CLIENT_SECRET = "AGENTFLOW_GONGFENG_OAUTH_CLIENT_SECRET"
ENV_REDIRECT_URI = "AGENTFLOW_GONGFENG_OAUTH_REDIRECT_URI"
ENV_AUTHORIZE_URL = "AGENTFLOW_GONGFENG_OAUTH_AUTHORIZE_URL"
ENV_TOKEN_URL = "AGENTFLOW_GONGFENG_OAUTH_TOKEN_URL"
ENV_API_BASE = "AGENTFLOW_GONGFENG_OAUTH_API_BASE"

ERR_NOT_CONFIGURED = "工蜂 OAuth 未配置"


class GongfengError(RuntimeError):
    """A Gongfeng endpoint could not produce the expected payload."""


@dataclass
class Config:
    """The OAuth application registered on the deployment's host."""

    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    authorize_url: str = ""
    token_url: str = ""
    api_base: str = ""

    def client_configured(self) -> bool:
        return bool(
            self.client_id.strip() and self.client_secret.strip() and self.redirect_uri.strip()
        )

    def refresh_enabled(self) -> bool:
        return self.client_configured() and self.token_url != ""

    def enabled(self) -> bool:
        return self.refresh_enabled() and self.authorize_url != "" and self.api_base != ""


@dataclass
class Token:
    """An OAuth access grant; ``expires_in`` is in seconds."""

    access_token: str = ""
    refresh_token: str = ""
    expires_in: int = 0

    def expiry(self, now: dt.datetime) -> dt.datetime:
        ttl = dt.timedelta(seconds=self.expires_in)
        if ttl <= dt.timedelta(0):
            ttl = dt.timedelta(seconds=DEFAULT_TTL_SECONDS)
        return now + ttl


def _env(key: str) -> str:
    return os.environ.get(key, "").strip()


def _env_or(key: str, fallback: str) -> str:
    value = _env(key)
    return value if value else fallback


def config_from_env() -> Config:
    """Derive the OAuth endpoints from the configured host."""
    host = config.gongfeng_host()

    def endpoint(path: str) -> str:
        return "" if not host else "https://" + host + path

    return Config(
        client_id=_env(ENV_CLIENT_ID),
        client_secret=_env(ENV_CLIENT_SECRET),
        redirect_uri=_env(ENV_REDIRECT_URI),
        authorize_url=_env_or(ENV_AUTHORIZE_URL, endpoint("/oauth/authorize")),
        token_url=_env_or(ENV_TOKEN_URL, endpoint("/oauth/token")),
        api_base=_env_or(ENV_API_BASE, endpoint("/api/v3")).rstrip("/"),
    )


def authorize_url(cfg: Config, state: str) -> str:
    """Browser location that asks the user to approve the application."""
    if not cfg.client_configured() or not cfg.authorize_url:
        raise GongfengError(ERR_NOT_CONFIGURED)
    raw_url = cfg.authorize_url
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url) or _INVALID_PERCENT_ESCAPE.search(raw_url):
        raise GongfengError("工蜂 OAuth 授权地址无效")
    try:
        parts = urlsplit(raw_url)
        _ = parts.port
    except ValueError as err:
        raise GongfengError(f"工蜂 OAuth 授权地址无效：{err}") from None
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(
        {
            "client_id": cfg.client_id,
            "redirect_uri": cfg.redirect_uri,
            "response_type": "code",
            "state": state,
            "scope": REPOSITORY_SCOPE,
        }
    )
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(sorted(query.items())), parts.fragment)
    )


async def exchange(cfg: Config, code: str) -> Token:
    """Trade an authorization code for an access token."""
    return await _request_token(
        cfg,
        {
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
            "code": code.strip(),
            "grant_type": "authorization_code",
            "redirect_uri": cfg.redirect_uri,
        },
    )


async def refresh(cfg: Config, refresh_token: str) -> Token:
    """Exchange a refresh token for a new access token."""
    token = await _request_token(
        cfg,
        {
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
            "refresh_token": refresh_token.strip(),
            "grant_type": "refresh_token",
            "redirect_uri": cfg.redirect_uri,
        },
    )
    if not token.refresh_token:
        token.refresh_token = refresh_token.strip()
    return token


async def username(cfg: Config, access_token: str) -> str:
    """Return the Gongfeng login bound to an access token."""
    status, body = await _request("GET", cfg.api_base + "/user", token=access_token)
    if status != 200:
        raise GongfengError(f"工蜂用户信息返回 HTTP {status}")
    payload = _decode_json(body)
    if not isinstance(payload, dict):
        raise GongfengError("工蜂用户信息无法解析")
    value = payload.get("username")
    if not isinstance(value, str) or not value.strip():
        raise GongfengError("工蜂用户信息无法解析")
    return value


async def _request_token(cfg: Config, form: dict[str, str]) -> Token:
    if not cfg.refresh_enabled():
        raise GongfengError(ERR_NOT_CONFIGURED)
    status, body = await _request(
        "POST",
        cfg.token_url,
        content=urlencode(form),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    if status != 200:
        detail = _truncate(body.decode("utf-8", "replace"), 180)
        raise GongfengError(f"工蜂令牌接口返回 HTTP {status}：{_redact(cfg, detail)}")
    raw = _decode_json(body)
    if not isinstance(raw, dict):
        raise GongfengError("工蜂令牌响应无法解析")
    access_token = str(raw.get("access_token") or "")
    if not access_token:
        message = str(raw.get("error_description") or raw.get("error") or "响应里没有 access_token")
        raise GongfengError(f"工蜂没有返回访问令牌：{_redact(cfg, message)}")
    try:
        expires_in = int(raw.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0
    return Token(
        access_token=access_token,
        refresh_token=str(raw.get("refresh_token") or ""),
        expires_in=expires_in,
    )


async def _request(
    method: str,
    url: str,
    *,
    content: str | None = None,
    headers: dict[str, str] | None = None,
    token: str = "",
) -> tuple[int, bytes]:
    request_headers = dict(headers or {})
    if token.strip():
        request_headers["Authorization"] = "Bearer " + token.strip()
    try:
        async with (
            httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client,
            client.stream(method, url, content=content, headers=request_headers) as response,
        ):
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) >= MAX_RESPONSE_BYTES:
                    body = body[:MAX_RESPONSE_BYTES]
                    break
            return response.status_code, body
    except httpx.HTTPError as err:
        raise GongfengError(f"无法连接工蜂：{err}") from None


def _decode_json(body: bytes) -> object:
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None


def _redact(cfg: Config, message: str) -> str:
    if cfg.client_secret:
        return message.replace(cfg.client_secret, "***")
    return message


def _truncate(value: str, limit: int) -> str:
    value = value.strip()
    return value if len(value) <= limit else value[:limit]


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "REPOSITORY_SCOPE",
    "Config",
    "GongfengError",
    "Token",
    "authorize_url",
    "config_from_env",
    "exchange",
    "refresh",
    "username",
]