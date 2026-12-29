"""OAuth authorization and callback HTTP endpoints for personal knowledge connectors."""

from __future__ import annotations

import asyncio
import os
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from starlette.requests import Request
from starlette.responses import Response

from hhcortex.httpapi import gin_helpers as gh

OAUTH_BROWSER_COOKIE = "hhcortex_kb_oauth_nonce"
CALLBACK_TIMEOUT = 30.0


def knowledge_oauth_browser_cookie_name(nonce: str) -> str:
    return OAUTH_BROWSER_COOKIE + "_" + nonce


def _is_tls(request: Request) -> bool:
    scope = getattr(request, "scope", {}) or {}
    return str(scope.get("scheme", "")).lower() == "https"


def knowledge_public_base_url(request: Request) -> str:
    env = os.environ.get("HHCORTEX_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if env:
        return env
    scheme = "https" if _is_tls(request) else "http"
    host = (request.headers.get("host", "") or "").strip()
    if not host:
        try:
            host = request.url.netloc
        except Exception:
            host = ""
    return scheme + "://" + host


def knowledge_oauth_redirect_uri(request: Request, connector_type: str = "mcp") -> str:
    typ = (connector_type or "").strip() or "mcp"
    return knowledge_public_base_url(request) + "/api/knowledge/oauth/" + quote(typ, safe="") + "/callback"


def _cookie_header(
    name: str, value: str, *, path: str, max_age: int, http_only: bool, secure: bool
) -> str:
    parts = [f"{name}={value}", f"Path={path}", f"Max-Age={max_age}"]
    if http_only:
        parts.append("HttpOnly")
    if secure:
        parts.append("Secure")
    parts.append("SameSite=Lax")
    return "; ".join(parts)


def _redirect(location: str) -> Response:
    escaped = gh.go_html_escape(location)
    body = f'<a href="{escaped}">See Other</a>.\n\n'
    return Response(
        content=body.encode("utf-8"),
        status_code=303,
        headers={"location": location, "content-type": "text/html; charset=utf-8"},
    )


def _nonce_from_state(state: str) -> str:
    try:
        from hhcortex.knowledge.oauth import verify_oauth_state_nonce

        return verify_oauth_state_nonce(state)
    except Exception:
        return ""


class KnowledgeOAuthMixin:
    async def oauth_presets(self, request: Request) -> Response:
        _uid, denied = await self._require_user(request)  # type: ignore[attr-defined]
        if denied is not None:
            return denied
        svc = self.service()  # type: ignore[attr-defined]
        presets = svc.oauth_presets()
        return gh.json_response(
            {
                "presets": presets,
                "redirectUri": knowledge_oauth_redirect_uri(request, "mcp"),
            }
        )

    async def oauth_authorize(self, request: Request) -> Response:
        uid, denied = await self._require_user(request)  # type: ignore[attr-defined]
        if denied is not None:
            return denied
        try:
            payload = await gh.decode(request)
        except Exception as exc:
            return gh.respond(exc)
        if not isinstance(payload, dict):
            payload = {}
        connector_id = str(payload.get("connectorId") or "").strip()
        if not connector_id:
            connector_id = gh.query(request, "connectorId").strip()
        if not connector_id:
            from hhcortex import apperr

            return gh.respond(apperr.new(apperr.Kind.INVALID, "缺少 connectorId"))
        try:
            authorize_url, redirect_uri = await self.service().start_oauth(  # type: ignore[attr-defined]
                request, uid, connector_id, knowledge_public_base_url(request)
            )
        except Exception as exc:
            return gh.respond(exc)
        headers: dict[str, str] = {}
        try:
            parsed = urlsplit(authorize_url or "")
            state_values = parse_qs(parsed.query).get("state") or [""]
            state = state_values[0] if state_values else ""
            nonce = _nonce_from_state(state)
            if nonce:
                secure = _is_tls(request) or str(redirect_uri or "").lower().startswith("https://")
                headers["set-cookie"] = _cookie_header(
                    knowledge_oauth_browser_cookie_name(nonce),
                    nonce,
                    path="/api/knowledge/oauth",
                    max_age=600,
                    http_only=True,
                    secure=secure,
                )
        except Exception:
            pass
        return gh.json_response({"authorizeUrl": authorize_url, "redirectUri": redirect_uri}, headers=headers)

    async def oauth_callback(self, request: Request) -> Response:
        err_param = gh.query(request, "error").strip()
        desc = gh.query(request, "error_description").strip()
        if desc:
            err_param = (err_param + ": " + desc) if err_param else desc
        state = gh.query(request, "state").strip()
        nonce = _nonce_from_state(state)
        if not nonce:
            try:
                from hhcortex.knowledge.service_oauth import OAuthCallbackCodeStateInvalid
            except Exception:
                OAuthCallbackCodeStateInvalid = "state_invalid"
            return _redirect(
                "/knowledge-oauth-done.html?status=error&code=" + OAuthCallbackCodeStateInvalid
            )
        cookie_name = knowledge_oauth_browser_cookie_name(nonce)
        cookie_nonce = ""
        try:
            cookie_nonce = request.cookies.get(cookie_name, "") or ""
        except Exception:
            cookie_nonce = ""
        secure = _is_tls(request) or str(knowledge_public_base_url(request)).lower().startswith("https://")
        delete_cookie = _cookie_header(
            cookie_name, "", path="/api/knowledge/oauth", max_age=0, http_only=True, secure=secure
        )
        try:
            from hhcortex.knowledge.service_oauth import (
                OAuthCallbackCodeFailed,
                OAuthCallbackCodeStateInvalid,
                OAuthCallbackError,
            )
        except Exception:
            OAuthCallbackCodeFailed = "oauth_failed"
            OAuthCallbackCodeStateInvalid = "state_invalid"

            class OAuthCallbackError(Exception):  # type: ignore[no-redef]
                code = "oauth_failed"

        if not cookie_nonce.strip() or cookie_nonce != nonce:
            response = _redirect(
                "/knowledge-oauth-done.html?status=error&code=" + OAuthCallbackCodeStateInvalid
            )
            response.headers.append("set-cookie", delete_cookie)
            return response
        connector_type = str((request.path_params or {}).get("type") or "")
        the_code = gh.query(request, "code")
        try:
            await asyncio.wait_for(
                self.service().complete_oauth_callback(  # type: ignore[attr-defined]
                    request, connector_type, state, the_code, err_param
                ),
                timeout=CALLBACK_TIMEOUT,
            )
            location = "/knowledge-oauth-done.html?status=ok"
        except Exception as exc:
            code = OAuthCallbackCodeFailed
            if isinstance(exc, OAuthCallbackError) and getattr(exc, "code", ""):
                code = exc.code
            elif isinstance(exc, TimeoutError):
                code = OAuthCallbackCodeFailed
            location = "/knowledge-oauth-done.html?status=error&code=" + code
        response = _redirect(location)
        response.headers.append("set-cookie", delete_cookie)
        return response


def oauth_handler(server: Any) -> Any:
    from .knowledge import knowledge_handler

    return knowledge_handler(server)


def register_routes(server: Any) -> None:
    handler = oauth_handler(server)
    server.get("/api/knowledge/oauth/presets", handler.oauth_presets)
    server.post("/api/knowledge/oauth/:type/authorize", handler.oauth_authorize)
    server.get("/api/knowledge/oauth/callback", handler.oauth_callback)
    server.get("/api/knowledge/oauth/:type/callback", handler.oauth_callback)


knowledgeOAuthBrowserCookieName = knowledge_oauth_browser_cookie_name
knowledgePublicBaseURL = knowledge_public_base_url
knowledgeOAuthRedirectURI = knowledge_oauth_redirect_uri

__all__ = [
    "KnowledgeOAuthMixin",
    "knowledgeOAuthBrowserCookieName",
    "knowledgeOAuthRedirectURI",
    "knowledgePublicBaseURL",
    "knowledge_oauth_browser_cookie_name",
    "knowledge_oauth_redirect_uri",
    "knowledge_public_base_url",
    "register_routes",
]