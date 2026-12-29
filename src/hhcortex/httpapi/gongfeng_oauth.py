"""Gongfeng OAuth authorization endpoints."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from . import auth_context as ac
from . import gin_helpers as gh
from .auth import AuthHandlers, _cfg_get, _client_config, get_auth_handlers

GONGFENG_OAUTH_STATE_TTL_SECONDS = 10 * 60
ERR_NO_OAUTH_STATE_SECRET = "session secret is not configured"


class GongfengOAuthState:
    __slots__ = ("exp", "nonce", "return_to", "user_id")

    def __init__(
        self,
        user_id: int = 0,
        exp: int = 0,
        nonce: str = "",
        return_to: str = "",
    ) -> None:
        self.user_id = user_id
        self.exp = exp
        self.nonce = nonce
        self.return_to = return_to

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "uid": self.user_id,
            "exp": self.exp,
            "n": self.nonce,
        }
        if self.return_to != "":
            out["ret"] = self.return_to
        return out


def _wire_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid uid")
    return int(value)


def _wire_str(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("invalid string field")
    return value


def _b64url_raw_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_raw_decode(encoded: str) -> bytes:
    if "=" in encoded:
        raise ValueError("illegal base64 data")
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def sign_gongfeng_oauth_state(state: GongfengOAuthState, secret: str) -> str:
    if (secret or "").strip() == "":
        raise ValueError(ERR_NO_OAUTH_STATE_SECRET)
    payload = json.dumps(state.to_wire(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = _b64url_raw_encode(payload)
    mac = hmac.new(secret.encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256)
    return encoded + "." + mac.hexdigest()


def parse_gongfeng_oauth_state(raw: str, secret: str) -> GongfengOAuthState:
    if (secret or "").strip() == "":
        raise ValueError(ERR_NO_OAUTH_STATE_SECRET)
    encoded, sep, sig = (raw or "").partition(".")
    if not sep or encoded == "" or sig == "":
        raise ValueError("invalid state")
    expected = hmac.new(
        secret.encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig.encode("utf-8"), expected.encode("utf-8")):
        raise ValueError("invalid state")
    body = _b64url_raw_decode(encoded)
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise ValueError(str(exc)) from None
    if not isinstance(data, dict):
        raise ValueError("invalid state")
    reordered = {str(k).lower(): v for k, v in data.items()}
    return GongfengOAuthState(
        user_id=_wire_int(reordered.get("uid")),
        exp=_wire_int(reordered.get("exp")),
        nonce=_wire_str(reordered.get("n")),
        return_to=_wire_str(reordered.get("ret")),
    )


def gongfeng_login_matches(platform_login: str, gongfeng_login: str) -> bool:
    if (os.environ.get("AGENTFLOW_PREVIEW_LOCAL_LOGIN", "") or "").strip() == "1":
        return True
    local = (os.environ.get("AGENTFLOW_LOCAL_LOGIN_USER", "") or "").strip()
    if local != "" and (platform_login or "").strip().lower() == local.lower():
        return True
    return (platform_login or "").strip().lower() == (gongfeng_login or "").strip().lower()


def gongfeng_oauth_return_url(cfg: Any) -> str:
    suffix = "/gongfeng-oauth-done.html"
    redirect_uri = str(getattr(cfg, "redirect_uri", "") or "")
    try:
        parsed = urlsplit(redirect_uri)
    except ValueError:
        return suffix
    if not parsed.scheme or not parsed.netloc:
        return suffix
    host = parsed.netloc.rsplit("@", 1)[-1]
    if not host:
        return suffix
    return f"{parsed.scheme}://{host}{suffix}"


def gongfeng_oauth_page(status: int, title: str, message: str) -> Response:
    escaped_title = gh.go_html_escape(title)
    body = (
        "<!doctype html><meta charset=utf-8><title>"
        + escaped_title
        + "</title><h1>"
        + escaped_title
        + "</h1><p>"
        + message
        + "</p><p><a href='/#/settings'>返回个人配置</a></p>"
    )
    return Response(
        content=body.encode("utf-8"),
        status_code=int(status),
        headers={"content-type": "text/html; charset=utf-8"},
    )


def _session_secret(handlers: Any) -> str:
    cfg = _client_config(handlers.auth_client())
    return _cfg_get(cfg, "session_secret", "SessionSecret")


def _gongfeng_module() -> Any:
    from hhcortex import gongfeng

    return gongfeng


def _gongfeng_host() -> str:
    try:
        from hhcortex import config

        return config.gongfeng_host()
    except Exception:
        return ""


async def gongfeng_oauth_status(self: Any, request: Request) -> Response:
    cfg = _gongfeng_module().config_from_env()
    return gh.json_response({"enabled": cfg.enabled(), "host": _gongfeng_host()})


async def gongfeng_oauth_start(self: Any, request: Request) -> Response:
    gongfeng = _gongfeng_module()
    cfg = gongfeng.config_from_env()
    if not cfg.enabled():
        return gongfeng_oauth_page(
            503,
            "工蜂授权还没配好",
            "请由管理员配置工蜂主机、OAuth 应用和回调地址。",
        )
    user = await ac.request_user(request, False, self.server)
    if (
        user is None
        or getattr(user, "is_guest", False)
        or int(getattr(user, "id", 0) or 0) <= 0
    ):
        return gongfeng_oauth_page(401, "请先登录", "登录平台后再授权工蜂仓库访问。")
    try:
        nonce = secrets.token_bytes(16)
    except Exception:
        return gongfeng_oauth_page(500, "无法开始授权", "生成校验值失败，请重试。")
    ret = ""
    if request.query_params.get("return", "").strip() == "quick-access":
        ret = "quick-access"
    state_obj = GongfengOAuthState(
        user_id=int(getattr(user, "id", 0) or 0),
        exp=int(time.time()) + GONGFENG_OAUTH_STATE_TTL_SECONDS,
        nonce=nonce.hex(),
        return_to=ret,
    )
    try:
        state = sign_gongfeng_oauth_state(state_obj, _session_secret(self))
    except Exception:
        return gongfeng_oauth_page(500, "无法开始授权", "签名失败，请重试。")
    try:
        location = gongfeng.authorize_url(cfg, state)
    except Exception as exc:
        return gongfeng_oauth_page(500, "无法开始授权", str(exc))
    return RedirectResponse(location, status_code=302)


async def gongfeng_oauth_callback(self: Any, request: Request) -> Response:
    gongfeng = _gongfeng_module()
    cfg = gongfeng.config_from_env()
    if not cfg.enabled():
        return gongfeng_oauth_page(503, "工蜂授权还没配好", "服务没有配置工蜂应用。")
    reason = request.query_params.get("error", "").strip()
    if reason != "":
        return gongfeng_oauth_page(400, "工蜂没有完成授权", gh.go_html_escape(reason))
    try:
        state = parse_gongfeng_oauth_state(
            request.query_params.get("state", "") or "",
            _session_secret(self),
        )
    except Exception:
        state = None
    if state is None or state.user_id <= 0 or int(time.time()) > state.exp:
        return gongfeng_oauth_page(
            400, "授权已失效", "请回到个人配置，重新点击「用工蜂授权」。"
        )
    code = request.query_params.get("code", "").strip()
    if code == "":
        return gongfeng_oauth_page(
            400, "授权没有返回码", "请回到个人配置，重新点击「用工蜂授权」。"
        )
    try:
        tok = await asyncio.wait_for(gongfeng.exchange(cfg, code), timeout=15)
    except Exception as exc:
        return gongfeng_oauth_page(502, "换取工蜂令牌失败", gh.go_html_escape(str(exc)))
    try:
        login = await asyncio.wait_for(
            gongfeng.username(cfg, getattr(tok, "access_token", "") or ""),
            timeout=15,
        )
    except Exception as exc:
        return gongfeng_oauth_page(502, "读取工蜂账号失败", gh.go_html_escape(str(exc)))
    store = self.store
    users = getattr(store, "users", None) if store is not None else None
    lookup = getattr(users, "user", None) if users is not None else None
    stored = await gh.await_maybe(lookup(state.user_id)) if callable(lookup) else None
    if stored is None:
        return gongfeng_oauth_page(400, "找不到当前用户", "请重新登录后再授权。")
    platform_login = str(getattr(stored, "login_name", "") or "")
    if not gongfeng_login_matches(platform_login, login):
        return gongfeng_oauth_page(
            403,
            "工蜂账号和当前登录人不一致",
            "工蜂账号是 "
            + gh.go_html_escape(login)
            + "，当前登录是 "
            + gh.go_html_escape(platform_login)
            + "。请换用同一个账号授权。",
        )
    save = getattr(users, "save_gongfeng_oauth", None) if users is not None else None
    try:
        if not callable(save):
            raise RuntimeError("user store is unavailable")
        expiry_fn = getattr(tok, "expiry", None)
        expires_at = expiry_fn(datetime.now(UTC)) if callable(expiry_fn) else datetime.now(UTC)
        await gh.await_maybe(
            save(
                int(getattr(stored, "id", 0) or 0),
                getattr(tok, "access_token", "") or "",
                getattr(tok, "refresh_token", "") or "",
                expires_at,
            )
        )
    except Exception:
        return gongfeng_oauth_page(500, "保存授权失败", "请稍后重试。")
    return RedirectResponse(gongfeng_oauth_return_url(cfg), status_code=302)


# Attach the Gongfeng OAuth endpoints to the shared AuthHandlers instance class.
AuthHandlers.gongfeng_oauth_status = gongfeng_oauth_status  # type: ignore[attr-defined]
AuthHandlers.gongfeng_oauth_start = gongfeng_oauth_start  # type: ignore[attr-defined]
AuthHandlers.gongfeng_oauth_callback = gongfeng_oauth_callback  # type: ignore[attr-defined]


def register_routes(server: Any) -> None:
    AuthHandlers.gongfeng_oauth_status = gongfeng_oauth_status  # type: ignore[attr-defined]
    AuthHandlers.gongfeng_oauth_start = gongfeng_oauth_start  # type: ignore[attr-defined]
    AuthHandlers.gongfeng_oauth_callback = gongfeng_oauth_callback  # type: ignore[attr-defined]
    h = get_auth_handlers(server)
    server.get("/api/auth/gongfeng", h.gongfeng_oauth_status)
    server.get("/api/auth/gongfeng/start", h.gongfeng_oauth_start)
    server.get("/api/auth/gongfeng/callback", h.gongfeng_oauth_callback)


__all__ = [
    "ERR_NO_OAUTH_STATE_SECRET",
    "GONGFENG_OAUTH_STATE_TTL_SECONDS",
    "GongfengOAuthState",
    "gongfeng_login_matches",
    "gongfeng_oauth_page",
    "gongfeng_oauth_return_url",
    "parse_gongfeng_oauth_state",
    "register_routes",
    "sign_gongfeng_oauth_state",
]