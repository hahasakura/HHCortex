"""Personal API token administration."""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import auth_interactive
from . import gin_helpers as gh
from .server import HandlerBase


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    out: list[str] = []
    while value > 0:
        value, rem = divmod(value, 36)
        out.append(digits[rem])
    return "".join(reversed(out))


def new_api_token() -> str:
    return "afp_" + _b64url(secrets.token_bytes(32))


def random_id() -> str:
    try:
        return _b64url(secrets.token_bytes(12))
    except Exception:
        return _base36(time.time_ns())


def token_prefix(token: str) -> str:
    if len(token) <= 12:
        return token
    return token[:12]


def _int_field(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expiresInDays must be an integer")
    return value


class TokenHandlers(HandlerBase):
    """Personal API token handler group."""

    def __init__(self, server: Any) -> None:
        super().__init__(server)

    async def _owner(self, request: Request) -> Any:
        return await auth_interactive.interactive_token_owner(request, self.server)

    def _unauthorized(self, request: Request) -> Response:
        message = ac.lang_text(request, "请先登录后管理个人 Token", "Sign in to manage personal API tokens.")
        return gh.json_response({"error": message}, 401)

    async def _ensure_owner_id(self, request: Request, user: Any) -> tuple[Response | None, Any]:
        if int(getattr(user, "id", 0) or 0) > 0:
            return None, user
        store = self.store
        users = getattr(store, "users", None) if store is not None else None
        if users is None:
            message = ac.lang_text(request, "保存登录用户失败", "Could not save signed-in user.")
            return gh.json_response({"error": message}, 500), user
        from .auth import _auth_user_to_domain

        put = getattr(users, "put_user", None) or getattr(users, "PutUser", None)
        try:
            if callable(put):
                await gh.await_maybe(put(_auth_user_to_domain(user)))
        except Exception:
            message = ac.lang_text(request, "保存登录用户失败", "Could not save signed-in user.")
            return gh.json_response({"error": message}, 500), user
        lookup = getattr(users, "user_by_login_name", None) or getattr(users, "UserByLoginName", None)
        if callable(lookup):
            try:
                stored = await gh.await_maybe(lookup(getattr(user, "login_name", "")))
            except Exception:
                stored = None
            if stored is not None:
                user.id = int(getattr(stored, "id", 0) or 0)
        return None, user

    async def auth_tokens(self, request: Request) -> Response:
        user = await self._owner(request)
        if user is None:
            return self._unauthorized(request)
        failed, user = await self._ensure_owner_id(request, user)
        if failed is not None:
            return failed

        tokens_repo = getattr(self.store, "tokens", None) if self.store is not None else None
        method = request.method.upper()
        if method == "GET":
            list_tokens = getattr(tokens_repo, "api_tokens", None) or getattr(tokens_repo, "APITokens", None)
            tokens = await gh.await_maybe(list_tokens(int(user.id))) if callable(list_tokens) else []
            return gh.json_response(tokens)
        if method != "POST":
            return gh.json_response({"error": "method not allowed"}, 405)
        try:
            data = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return gh.json_response({"error": "invalid token request"}, 400)
        raw_name = data.get("name")
        raw_name = "" if raw_name is None else raw_name
        if not isinstance(raw_name, str):
            return gh.json_response({"error": "invalid token request"}, 400)
        try:
            days = _int_field(data.get("expiresInDays"))
        except ValueError:
            return gh.json_response({"error": "invalid token request"}, 400)
        name = raw_name.strip()
        if name == "":
            message = ac.lang_text(request, "Token 名称不能为空", "Token name is required.")
            return gh.json_response({"error": message}, 400)
        if len(name) > 128:
            message = ac.lang_text(
                request, "Token 名称不能超过 128 个字符", "Token name cannot exceed 128 characters."
            )
            return gh.json_response({"error": message}, 400)
        if days == 0:
            days = 90
        if days < 1 or days > 365:
            message = ac.lang_text(
                request, "有效期必须在 1 到 365 天之间", "Expiration must be between 1 and 365 days."
            )
            return gh.json_response({"error": message}, 400)
        try:
            plain = new_api_token()
        except Exception:
            message = ac.lang_text(request, "生成 Token 失败", "Could not generate token.")
            return gh.json_response({"error": message}, 500)
        now = datetime.now(UTC)
        expires = now + timedelta(days=days)
        token_hash = hashlib.sha256(plain.encode("utf-8")).hexdigest()
        token_id = "tok-" + random_id()
        seal = getattr(tokens_repo, "seal_api_token", None) or getattr(tokens_repo, "SealAPIToken", None)
        try:
            sealed = await gh.await_maybe(seal(int(user.id), token_id, plain)) if callable(seal) else ""
        except Exception:
            message = ac.lang_text(request, "加密 Token 失败", "Could not encrypt token.")
            return gh.json_response({"error": message}, 500)
        sealed = sealed or ""
        from hhcortex.domain import models

        token = models.APIToken(
            id=token_id,
            user_id=int(user.id),
            name=name,
            prefix=token_prefix(plain),
            token_hash=token_hash,
            sealed_token=sealed,
            retrievable=sealed != "",
            expires_at=expires,
            created_at=now,
        )
        put = getattr(tokens_repo, "put_api_token", None) or getattr(tokens_repo, "PutAPIToken", None)
        try:
            if callable(put):
                await gh.await_maybe(put(token))
        except Exception:
            message = ac.lang_text(request, "保存 Token 失败", "Could not save token.")
            return gh.json_response({"error": message}, 500)
        return gh.json_response({"metadata": token, "token": plain}, 201)

    async def auth_token_reveal(self, request: Request) -> Response:
        user = await self._owner(request)
        if user is None:
            return self._unauthorized(request)
        token_id = str((request.path_params or {}).get("id", "") or "").strip()
        if token_id == "":
            message = ac.lang_text(request, "Token ID 不能为空", "Token ID is required.")
            return gh.json_response({"error": message}, 400)
        tokens_repo = getattr(self.store, "tokens", None) if self.store is not None else None
        reveal = getattr(tokens_repo, "reveal_api_token", None) or getattr(tokens_repo, "RevealAPIToken", None)
        try:
            if not callable(reveal):
                raise RuntimeError("token store is unavailable")
            plain = await gh.await_maybe(reveal(token_id, int(user.id), datetime.now(UTC)))
        except Exception as exc:
            _root, response = self._reveal_error(request, exc)
            return response
        return gh.json_response({"token": plain})

    def _reveal_error(self, request: Request, exc: BaseException) -> tuple[Any, Response]:
        name = type(exc).__name__
        if name in ("APITokenNotFoundError", "ErrAPITokenNotFound"):
            message = ac.lang_text(request, "访问密钥不存在或已失效", "Access key not found or expired.")
            return exc, gh.json_response({"error": message}, 404)
        if name in ("APITokenNotRetrievableError", "ErrAPITokenNotRetrievable"):
            message = ac.lang_text(
                request,
                "该访问密钥未保存可取回密文，请重新创建",
                "This access key cannot be revealed because no encrypted copy was stored. Create a new key.",
            )
            return exc, gh.json_response({"error": message}, 409)
        if name in ("APITokenDecryptError", "ErrAPITokenDecrypt"):
            message = ac.lang_text(
                request,
                "无法解密访问密钥，请检查平台加密密钥或重新创建",
                "Could not decrypt the access key. Check the platform encryption key or create a new key.",
            )
            return exc, gh.json_response({"error": message}, 503)
        message = ac.lang_text(request, "读取访问密钥失败", "Could not read the access key.")
        return exc, gh.json_response({"error": message}, 500)

    async def auth_token(self, request: Request) -> Response:
        user = await self._owner(request)
        if user is None:
            return self._unauthorized(request)
        token_id = str((request.path_params or {}).get("id", "") or "").strip()
        if token_id == "":
            message = ac.lang_text(request, "Token ID 不能为空", "Token ID is required.")
            return gh.json_response({"error": message}, 400)
        tokens_repo = getattr(self.store, "tokens", None) if self.store is not None else None
        revoke = getattr(tokens_repo, "revoke_api_token", None) or getattr(tokens_repo, "RevokeAPIToken", None)
        revoked = False
        if callable(revoke):
            revoked = bool(await gh.await_maybe(revoke(token_id, int(user.id), datetime.now(UTC))))
        if not revoked:
            message = ac.lang_text(request, "Token 不存在或已撤销", "Token not found or already revoked.")
            return gh.json_response({"error": message}, 404)
        return gh.json_response({"ok": True})


def get_token_handlers(server: Any) -> TokenHandlers:
    handlers = getattr(server, "handlers", None)
    if handlers is None:
        handlers = {}
        server.handlers = handlers
    existing = handlers.get("tokens")
    if existing is None:
        existing = TokenHandlers(server)
        handlers["tokens"] = existing
    return existing


def register_routes(server: Any) -> None:
    h = get_token_handlers(server)
    server.get("/api/auth/tokens", h.auth_tokens)
    server.post("/api/auth/tokens", h.auth_tokens)
    server.post("/api/auth/tokens/:id/reveal", h.auth_token_reveal)
    server.delete("/api/auth/tokens/:id", h.auth_token)


__all__ = [
    "TokenHandlers",
    "get_token_handlers",
    "new_api_token",
    "random_id",
    "register_routes",
    "token_prefix",
]