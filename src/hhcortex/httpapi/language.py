"""Request language negotiation and English error rewriting."""

from __future__ import annotations

import copy
import dataclasses
import json
import re
from typing import Any

from starlette.requests import Request

from . import gin_helpers as gh

_MISSING_CREDENTIAL_RE = re.compile(r"^请先在个人配置中配置 (.+?) API Key 后再使用 .+ 模型$")

ASSISTANT_FAILURE_ENGLISH_MESSAGES: dict[str, str] = {
    "CLI_EXIT_NONZERO": "The CLI exited before completing this reply.",
    "CLI_NOT_INSTALLED": "The selected CLI is not installed on the execution machine.",
    "EXECUTION_TIMEOUT": "The assistant timed out.",
    "EXECUTION_CANCELLED": "The assistant was stopped.",
    "EXECUTION_LIMIT": "The assistant reached its execution limit before completing this reply.",
    "AUTHENTICATION_FAILED": "The provider rejected the configured credentials.",
    "PERMISSION_DENIED": "The provider denied permission for this operation.",
    "QUOTA_EXCEEDED": "The provider quota or balance was exceeded.",
    "CONTEXT_LIMIT_EXCEEDED": "The conversation is too long for the selected model.",
    "SHARED_SESSION_BUSY": "Another request is running in this shared conversation.",
    "CONVERSATION_STATE_ERROR": "The assistant could not load the native conversation state.",
    "WORKSPACE_BOUND_ELSEWHERE": "The workspace is still bound to another platform instance.",
    "WORKSPACE_REBOUND": "The workspace was reassigned. Resend your last message.",
    "EXECUTION_MACHINE_UNAVAILABLE": "The execution machine for this conversation is unavailable.",
    "EXECUTION_MACHINE_ACCESS_REVOKED": "The execution machine is no longer available to this account.",
}


def request_language(request: Any) -> str:
    """Negotiate the request language using hhcortex.locale (lazily imported)."""
    try:
        from hhcortex import locale as _locale
    except Exception:
        return "zh"
    return _locale.request_language(request)


def contains_han(message: str) -> bool:
    try:
        from hhcortex import locale as _locale
    except Exception:
        return any("\u4e00" <= ch <= "\u9fff" for ch in message)
    return _locale.contains_han(message)


def _english_message(message: str) -> tuple[str, bool]:
    try:
        from hhcortex import locale as _locale
    except Exception:
        return "", False
    return _locale.english_message(message)


def english_error_message(message: str, status: int) -> str:
    if message != "" and not contains_han(message):
        return message
    match = _MISSING_CREDENTIAL_RE.match(message)
    if match is not None:
        return "Configure your " + match.group(1) + " API Key in personal settings to use this model."
    translated, found = _english_message(message)
    if found:
        return translated
    if status in (400, 422):
        return "The request could not be accepted. Check the form and try again."
    if status == 401:
        return "Sign in to continue."
    if status == 403:
        return "You do not have permission to perform this action."
    if status == 404:
        return "The requested item could not be found."
    if status == 409:
        return "The item or its dependencies have changed. Refresh and try again."
    if status == 429:
        return "Too many requests. Try again in a moment."
    if status in (502, 503, 504):
        return "The required service is unavailable. Try again in a moment."
    return "The operation could not be completed. Try again or contact your administrator."


def localize_assistant_failure(lang: str, failure: Any) -> Any:
    if lang != "en":
        return failure
    try:
        out = dataclasses.replace(failure)
    except Exception:
        try:
            out = copy.copy(failure)
        except Exception:
            return failure
    message = getattr(out, "message", "")
    if contains_han(message):
        translated, found = _english_message(message)
        if found:
            out.message = translated
        else:
            text = ASSISTANT_FAILURE_ENGLISH_MESSAGES.get(getattr(out, "code", ""), "")
            if text:
                out.message = text
            else:
                out.message = "The assistant could not complete this reply. See the diagnostic report for details."
    suggestion = getattr(out, "suggestion", "")
    if contains_han(suggestion):
        translated, found = _english_message(suggestion)
        if found:
            out.suggestion = translated
        else:
            out.suggestion = "Check any operations already completed before retrying. Download the diagnostics if the problem persists."
    return out


class RequestLanguageMiddleware:
    def __init__(self, app: Any, server: Any = None) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        lang = request_language(request)
        path = scope.get("path", "")
        is_api = path.startswith("/api/")
        english = is_api and lang == "en"
        context_token = None
        reset_context = None
        try:
            from hhcortex import locale as _locale

            if hasattr(_locale, "language_context") and hasattr(_locale, "reset_context"):
                context_token = _locale.language_context(lang)
                reset_context = _locale.reset_context
            elif hasattr(_locale, "with_context"):
                _locale.with_context(lang)
        except Exception:
            context_token = None
            reset_context = None

        try:
            if not is_api:
                await self.app(scope, receive, send)
                return

            def _apply_api_headers(message: dict[str, Any]) -> dict[str, Any]:
                headers = list(message.get("headers", []))
                if not gh._header_exists(headers, "content-language"):
                    gh._header_add(headers, "content-language", "zh-CN" if lang != "en" else "en")
                for name in ("Accept-Language", "Cookie", "X-HHCortex-Language"):
                    gh._header_add(headers, "vary", name)
                out = dict(message)
                out["headers"] = headers
                return out

            rewriting = False
            buffered_start: dict[str, Any] | None = None
            buffered_body: list[bytes] = []

            async def _send(message: dict[str, Any]) -> None:
                nonlocal rewriting, buffered_start
                msg_type = message.get("type")
                if msg_type == "http.response.start":
                    modified = _apply_api_headers(message)
                    status = int(modified.get("status", 200))
                    if english and status >= 400:
                        content_type = gh._header_get(list(modified.get("headers", [])), "content-type")
                        if content_type.startswith("application/json"):
                            rewriting = True
                            buffered_start = modified
                            return
                    await send(modified)
                    return
                if msg_type == "http.response.body":
                    if rewriting:
                        buffered_body.append(message.get("body", b"") or b"")
                        if message.get("more_body", False):
                            return
                        raw = b"".join(buffered_body)
                        assert buffered_start is not None
                        status = int(buffered_start.get("status", 200))
                        headers = list(buffered_start.get("headers", []))
                        rewritten = _rewrite_english_body(raw, status)
                        if rewritten is not None:
                            raw = rewritten
                            gh._header_del(headers, "content-length")
                        start = dict(buffered_start)
                        start["headers"] = headers
                        await send(start)
                        await send({"type": "http.response.body", "body": raw, "more_body": False})
                        return
                    await send(message)
                    return
                await send(message)

            await self.app(scope, receive, _send)
        finally:
            if context_token is not None and reset_context is not None:
                reset_context(context_token)


def _rewrite_english_body(raw: bytes, status: int) -> bytes | None:
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    message = body.get("error")
    if not isinstance(message, str) or not contains_han(message):
        return None
    rewritten = dict(body)
    rewritten["error"] = english_error_message(message, status)
    ordered = {key: rewritten[key] for key in sorted(rewritten)}
    return gh.go_json_marshal(ordered).encode("utf-8")
