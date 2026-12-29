"""Employee SSO client with graceful guest fallback.

Configuration defaults, RIO gateway request
signing, SSO code exchange, avatar fetching with caching and the signed-cookie
helpers. Gateway calls are async (httpx.AsyncClient) so HTTP handlers can await
them without blocking the event loop; sync helpers exist for scripts and tests.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from urllib.parse import quote, quote_plus

import httpx

from .photo import (
    DEFAULT_PHOTO_CACHE_TTL,
    CredentialsNotConfiguredError,
    InvalidUsernameError,
    PhotoCache,
    PhotoNotFoundError,
    PhotoRequestError,
    new_photo_cache,
    normalize_photo_spec,
    sanitize_username,
)
from .types import AuthUser, IOAAuthResponse, parse_signed_user, sign_user

DEFAULT_AUTH_HOST = ""
DEFAULT_AUTH_URI = ""
DEFAULT_PHOTO_URI = ""
DEFAULT_APP_DOMAIN = ""
DEFAULT_PAAS_ID = ""
DEFAULT_TIMEOUT = 5.0

# A unique process secret is safe for tests; deployments set a stable secret.
_process_session_secret = secrets.token_hex(32)


def generate_rio_headers(paas_id: str, app_token: str, timestamp: str, nonce: str) -> dict[str, str]:
    """RIO gateway signature headers: SHA256(ts + appToken + nonce + ts).upper()."""
    sign_str = timestamp + app_token + nonce + timestamp
    signature = hashlib.sha256(sign_str.encode("utf-8")).hexdigest().upper()
    return {
        "x-rio-paasid": paas_id,
        "x-rio-nonce": nonce,
        "x-rio-timestamp": timestamp,
        "x-rio-signature": signature,
    }


@dataclass
class Config:
    """Config 包含企业 SSO 认证客户端的全部配置。"""

    paas_id: str = ""
    app_token: str = ""
    auth_host: str = ""
    auth_uri: str = ""
    photo_uri: str = ""
    app_domain: str = ""
    login_url: str = ""
    session_secret: str = ""
    timeout: float = 0.0


class Client:
    """Client 是与企业 SSO 认证网关交互的客户端。"""

    def __init__(self, cfg: Config | None = None, http_client: httpx.AsyncClient | None = None) -> None:
        cfg = cfg or Config()
        if cfg.auth_host == "":
            cfg.auth_host = DEFAULT_AUTH_HOST
        cfg.auth_host = cfg.auth_host.rstrip("/")
        if cfg.auth_uri == "":
            cfg.auth_uri = DEFAULT_AUTH_URI
        if cfg.auth_uri != "" and not cfg.auth_uri.startswith("/"):
            cfg.auth_uri = "/" + cfg.auth_uri
        if cfg.photo_uri == "":
            cfg.photo_uri = DEFAULT_PHOTO_URI
        if cfg.photo_uri != "" and not cfg.photo_uri.startswith("/"):
            cfg.photo_uri = "/" + cfg.photo_uri
        cfg.photo_uri = cfg.photo_uri.rstrip("/")
        if cfg.app_domain == "":
            cfg.app_domain = DEFAULT_APP_DOMAIN
        if cfg.session_secret == "":
            if cfg.app_token != "":
                cfg.session_secret = cfg.app_token
            else:
                cfg.session_secret = _process_session_secret
        if cfg.timeout <= 0:
            cfg.timeout = DEFAULT_TIMEOUT
        self.cfg = cfg
        self._photo_cache = new_photo_cache(DEFAULT_PHOTO_CACHE_TTL, 2000)
        self._http_client = http_client

    # --- configuration -----------------------------------------------------

    def config(self) -> Config:
        return replace(self.cfg)

    @property
    def photo_cache(self) -> PhotoCache:
        return self._photo_cache

    @property
    def process_session_secret(self) -> str:
        return _process_session_secret

    # --- signed cookie helpers --------------------------------------------

    def sign_user(self, user: AuthUser | None) -> str:
        return sign_user(user, self.cfg.session_secret)

    def parse_signed_user(self, token: str) -> AuthUser:
        return parse_signed_user(token, self.cfg.session_secret)

    # --- SSO gateway -------------------------------------------------------

    def login_url(self, return_url: str = "") -> str:
        """Jump to the SSO login page; falls back to the local login page."""
        login_url = self.cfg.login_url.strip()
        if self.cfg.app_token == "" or login_url == "":
            return "/login.html"
        return_url = return_url.strip()
        if return_url == "":
            return_url = f"http://{self.cfg.app_domain}/"
        app_key = self.cfg.paas_id or DEFAULT_PAAS_ID
        sep = "&" if "?" in login_url else "?"
        return f"{login_url}{sep}oauth=true&appkey={quote_plus(app_key)}&url={quote_plus(return_url)}"

    def generate_rio_headers_at(self, timestamp: str, nonce: str) -> dict[str, str]:
        return generate_rio_headers(self.cfg.paas_id, self.cfg.app_token, timestamp, nonce)

    def generate_rio_headers(self) -> dict[str, str]:
        timestamp = str(int(datetime.now(UTC).timestamp()))
        nonce = f"{secrets.randbelow(9000) + 1000:04d}"
        return self.generate_rio_headers_at(timestamp, nonce)

    def build_signed_get_headers(self, req_url: str, accept: str) -> dict[str, str]:
        """Build headers for a signed GET, rejecting malformed URLs."""
        _validate_request_url(req_url)
        headers = self.generate_rio_headers()
        headers["Accept"] = accept
        return headers

    # --- exchange code -----------------------------------------------------

    def _gateway_configured(self) -> bool:
        cfg = self.cfg
        return cfg.paas_id != "" and cfg.app_token != "" and cfg.auth_host != "" and cfg.auth_uri != ""

    async def exchange_code(self, code: str) -> AuthUser:
        """Exchange an SSO code for an employee; degrade to guest on any failure."""
        code = (code or "").strip()
        if code == "":
            return fallback_guest_user()
        if not self._gateway_configured():
            return fallback_guest_user()
        req_url = f"{self.cfg.auth_host}{self.cfg.auth_uri}?code={quote_plus(code)}"
        try:
            headers = self.build_signed_get_headers(req_url, "application/json")
        except ValueError:  # graceful degradation: any build error -> guest
            return fallback_guest_user()
        try:
            resp = await self._request("GET", req_url, headers=headers)
        except (httpx.HTTPError, OSError):
            return fallback_guest_user()
        body = resp.content[: 1 << 20]
        if resp.status_code != 200:
            return fallback_guest_user()
        try:
            payload = json.loads(body.decode("utf-8"))
            auth_resp = IOAAuthResponse.from_wire(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            return fallback_guest_user()
        if auth_resp.ret != 0 or auth_resp.data is None:
            return fallback_guest_user()
        data = auth_resp.data
        chinese_name = data.chinese_name.strip() or data.login_name.strip()
        return AuthUser(
            staff_id=data.staff_id,
            login_name=data.login_name.strip(),
            chinese_name=chinese_name,
            dept_id=data.dept_id,
            dept_name=data.dept_name.strip(),
            is_guest=False,
            auth_time=_format_go_time(datetime.now(UTC)),
        )

    def exchange_code_sync(self, code: str) -> AuthUser:
        """Blocking wrapper for synchronous callers and tests."""
        return asyncio.run(self.exchange_code(code))

    # --- photo fetch -------------------------------------------------------

    def _photo_configured(self) -> bool:
        cfg = self.cfg
        return cfg.paas_id != "" and cfg.app_token != "" and cfg.auth_host != "" and cfg.photo_uri != ""

    async def fetch_photo(self, raw_username: str, raw_spec: int) -> tuple[bytes, str]:
        """Fetch an employee avatar: GET {PhotoURI}/{spec}/{username}.png."""
        username = sanitize_username(raw_username)
        spec = normalize_photo_spec(raw_spec)
        cache_key = f"{spec}:{username}"
        data, content_type, ok = self._photo_cache.get(cache_key)
        if ok:
            return data, content_type
        if not self._photo_configured():
            raise CredentialsNotConfiguredError()
        req_url = f"{self.cfg.auth_host}{self.cfg.photo_uri}/{spec}/{quote(username, safe='')}.png"
        try:
            headers = self.build_signed_get_headers(req_url, "image/png,image/*;q=0.8,*/*;q=0.5")
        except Exception as err:
            raise PhotoRequestError(f"create photo request failed: {err}") from err
        try:
            resp = await self._request("GET", req_url, headers=headers)
        except Exception as err:
            raise PhotoRequestError(f"request SSO photo failed: {err}") from err
        if resp.status_code == 404:
            raise PhotoNotFoundError()
        if resp.status_code != 200:
            body = resp.content[:1024].decode("utf-8", errors="replace")
            raise PhotoRequestError(f"unexpected status {resp.status_code} from SSO photo: {body}")
        data = resp.content[: 5 << 20]
        if len(data) == 0:
            raise PhotoNotFoundError()
        content_type = resp.headers.get("content-type", "")
        if content_type == "" or "text/" in content_type or "application/json" in content_type:
            content_type = detect_content_type(data)
        if not content_type.startswith("image/"):
            content_type = "image/png"
        self._photo_cache.set(cache_key, data, content_type)
        return data, content_type

    def fetch_photo_sync(self, raw_username: str, raw_spec: int) -> tuple[bytes, str]:
        return asyncio.run(self.fetch_photo(raw_username, raw_spec))

    def clear_photo_cache(self) -> None:
        if self._photo_cache is not None:
            self._photo_cache.clear()

    # --- HTTP --------------------------------------------------------------

    def set_http_client(self, client: httpx.AsyncClient | None) -> None:
        if client is not None:
            self._http_client = client

    async def _request(self, method: str, url: str, *, headers: dict[str, str]) -> httpx.Response:
        if self._http_client is not None:
            return await self._http_client.request(method, url, headers=headers, timeout=self.cfg.timeout)
        async with httpx.AsyncClient(timeout=self.cfg.timeout, follow_redirects=False) as client:
            return await client.request(method, url, headers=headers)


def _validate_request_url(url: str) -> None:
    """Reject URLs with control characters or a missing scheme or host."""
    if not url:
        raise ValueError("empty url")
    for ch in url:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise ValueError(f"invalid control character in URL: {url!r}")
    if "://" not in url:
        raise ValueError(f"unsupported protocol scheme: {url!r}")
    scheme, _, rest = url.partition("://")
    if not scheme or not rest or rest.startswith("/"):
        raise ValueError(f"missing host in URL: {url!r}")
    authority = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not authority:
        raise ValueError(f"missing host in URL: {url!r}")
    if any(ch.isspace() for ch in authority):
        raise ValueError(f"invalid character in host name: {url!r}")
    hostport = authority.rsplit("@", 1)[-1]
    if hostport.startswith("["):
        if "]" not in hostport:
            raise ValueError(f"missing ']' in host: {url!r}")
        after = hostport.split("]", 1)[1]
        if after and (not after.startswith(":") or not after[1:].isdigit()):
            raise ValueError(f"invalid port in host: {url!r}")
    elif ":" in hostport:
        _, port = hostport.rsplit(":", 1)
        if port and not port.isdigit():
            raise ValueError(f"invalid port in host: {url!r}")


def detect_content_type(data: bytes) -> str:
    """Detect common image content types from the leading bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    return "application/octet-stream"


def _format_go_time(value: datetime) -> str:
    """RFC3339Nano-style JSON encoding for timestamps, with a fraction only when nonzero."""
    utc = value.astimezone(UTC)
    text = utc.strftime("%Y-%m-%dT%H:%M:%S")
    frac = f"{utc.microsecond:06d}".rstrip("0")
    if frac:
        text += "." + frac
    return text + "Z"


def fallback_guest_user() -> AuthUser:
    """FallbackGuestUser 返回优雅降级后的访客身份。"""
    return AuthUser(
        id=0,
        staff_id=0,
        login_name="guest",
        chinese_name="访客",
        dept_id=0,
        dept_name="访客",
        is_guest=True,
        auth_time=_format_go_time(datetime.now(UTC)),
    )


def _env_any(*keys: str) -> str:
    for key in keys:
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return ""


def new_client_from_env() -> Client:
    """NewClientFromEnv 从环境变量中读取配置并创建 Client。"""
    return Client(
        Config(
            paas_id=_env_any("AGENTFLOW_SSO_PAAS_ID") or DEFAULT_PAAS_ID,
            app_token=_env_any("AGENTFLOW_SSO_APP_TOKEN"),
            auth_host=_env_any("AGENTFLOW_SSO_AUTH_HOST"),
            auth_uri=_env_any("AGENTFLOW_SSO_AUTH_URI"),
            photo_uri=_env_any("AGENTFLOW_SSO_PHOTO_URI"),
            login_url=_env_any("AGENTFLOW_SSO_LOGIN_URL"),
            app_domain=_env_any("AGENTFLOW_APP_DOMAIN", "APP_DOMAIN"),
            session_secret=_env_any("AGENTFLOW_SESSION_SECRET", "SESSION_SECRET"),
        )
    )


__all__ = [
    "DEFAULT_APP_DOMAIN",
    "DEFAULT_AUTH_HOST",
    "DEFAULT_AUTH_URI",
    "DEFAULT_PAAS_ID",
    "DEFAULT_PHOTO_URI",
    "DEFAULT_TIMEOUT",
    "AuthUser",
    "Client",
    "Config",
    "CredentialsNotConfiguredError",
    "InvalidUsernameError",
    "PhotoCache",
    "PhotoNotFoundError",
    "PhotoRequestError",
    "detect_content_type",
    "fallback_guest_user",
    "generate_rio_headers",
    "new_client_from_env",
    "new_photo_cache",
    "normalize_photo_spec",
    "parse_signed_user",
    "sanitize_username",
    "sign_user",
]