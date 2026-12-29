"""API token persistence.

Tokens are stored as SHA-256 hashes; the
plaintext is sealed with the credential keyring (or the session-secret fallback
AEAD) so the owner can reveal it later.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import os
import secrets
from collections.abc import Callable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex import credcrypt
from hhcortex.domain import models

from ._db import as_datetime, time_ptr, utc_now

SESSION_SEAL_PREFIX = "s1:"
SESSION_SECRET_ENVS = ("AGENTFLOW_SESSION_SECRET", "SESSION_SECRET")
FALLBACK_INFO = b"hhcortex/api-token/session-fallback/v1\x00"
LAST_USED_WRITE_INTERVAL_SECONDS = 5 * 60


class APITokenNotFoundError(Exception):
    def __init__(self, message: str = "api_token_not_found") -> None:
        super().__init__(message)


class APITokenNotRetrievableError(Exception):
    def __init__(self, message: str = "api_token_not_retrievable") -> None:
        super().__init__(message)


class APITokenDecryptError(Exception):
    def __init__(self, message: str = "api_token_decrypt_failed") -> None:
        super().__init__(message)


def api_token_aad(user_id: int, token_id: str) -> str:
    return f"api-token|{user_id}|{(token_id or '').strip()}"


def _session_secret() -> str:
    for name in SESSION_SECRET_ENVS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def api_token_fallback_aead() -> AESGCM | None:
    """AES-GCM keyed by the session secret, used before a keyring is installed."""
    secret = _session_secret()
    if not secret:
        return None
    digest = hashlib.sha256(FALLBACK_INFO + secret.encode()).digest()
    return AESGCM(digest)


def _row_to_token(row) -> models.APIToken:
    value = row._mapping
    token = models.APIToken(
        id=value["id"],
        user_id=int(value["user_id"] or 0),
        name=value["name"] or "",
        prefix=value["prefix"] or "",
        token_hash=value["token_hash"] or "",
        retrievable=bool((value["sealed_token"] or "").strip()),
        created_at=as_datetime(value["created_at"]),
        last_used_at=as_datetime(value["last_used_at"]),
        expires_at=as_datetime(value["expires_at"]),
        revoked_at=as_datetime(value["revoked_at"]),
    )
    return token


class TokensRepo:
    """TokensRepo owns API tokens and their owner-only sealed plaintexts."""

    def __init__(
        self,
        engine: AsyncEngine,
        keyring: Callable[[], credcrypt.Keyring | None] | None = None,
    ) -> None:
        self.engine = engine
        self._keyring = keyring

    def _credential_keyring(self) -> credcrypt.Keyring | None:
        return self._keyring() if self._keyring is not None else None

    async def seal_api_token(self, user_id: int, token_id: str, plain: str) -> str:
        """Encrypt a new token; empty means hash-only verification."""
        if user_id <= 0 or not (token_id or "").strip() or plain == "":
            raise ValueError("api token seal requires userId, id, and plaintext")
        aad = api_token_aad(user_id, token_id)
        keyring = self._credential_keyring()
        if keyring is not None:
            return keyring.seal(plain.encode(), aad)
        aead = api_token_fallback_aead()
        if aead is None:
            return ""
        nonce = secrets.token_bytes(12)
        sealed = aead.encrypt(nonce, plain.encode(), aad.encode())
        return SESSION_SEAL_PREFIX + base64.b64encode(nonce + sealed).decode("ascii")

    async def _open_api_token(self, user_id: int, token_id: str, stored: str) -> str:
        stored = (stored or "").strip()
        if not stored:
            raise APITokenNotRetrievableError()
        aad = api_token_aad(user_id, token_id)
        if credcrypt.is_sealed(stored):
            keyring = self._credential_keyring()
            if keyring is None:
                raise APITokenDecryptError()
            try:
                return keyring.open(stored, aad).decode()
            except Exception as err:
                raise APITokenDecryptError() from err
        if stored.startswith(SESSION_SEAL_PREFIX):
            aead = api_token_fallback_aead()
            if aead is None:
                raise APITokenDecryptError()
            try:
                raw = base64.b64decode(stored[len(SESSION_SEAL_PREFIX) :], validate=True)
            except ValueError as err:
                raise APITokenDecryptError() from err
            if len(raw) < 13:
                raise APITokenDecryptError()
            try:
                return aead.decrypt(raw[:12], raw[12:], aad.encode()).decode()
            except Exception as err:
                raise APITokenDecryptError() from err
        raise APITokenDecryptError()

    async def api_tokens(self, user_id: int) -> list[models.APIToken]:
        """Every token owned by a user, revoked ones included; never None."""
        if user_id <= 0:
            return []
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, name, prefix, token_hash, sealed_token, "
                        "last_used_at, expires_at, created_at, revoked_at "
                        "FROM api_tokens WHERE user_id = :uid ORDER BY created_at DESC"
                    ),
                    {"uid": user_id},
                )
            ).fetchall()
        return [_row_to_token(row) for row in rows]

    async def put_api_token(self, token: models.APIToken) -> None:
        if (
            not (token.id or "").strip()
            or token.user_id <= 0
            or not (token.token_hash or "").strip()
        ):
            raise ValueError("api token id, userId, and tokenHash are required")
        if token.created_at is None or token.created_at.year <= 1:
            token.created_at = utc_now()
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO api_tokens (id, user_id, name, prefix, token_hash, sealed_token, "
                    "last_used_at, expires_at, created_at, revoked_at) VALUES (:id, :user_id, :name, "
                    ":prefix, :token_hash, :sealed_token, :last_used_at, :expires_at, :created_at, "
                    ":revoked_at)"
                ),
                {
                    "id": token.id,
                    "user_id": token.user_id,
                    "name": token.name,
                    "prefix": token.prefix,
                    "token_hash": token.token_hash,
                    "sealed_token": token.sealed_token,
                    "last_used_at": time_ptr(token.last_used_at),
                    "expires_at": time_ptr(token.expires_at),
                    "created_at": time_ptr(token.created_at),
                    "revoked_at": time_ptr(token.revoked_at),
                },
            )

    async def reveal_api_token(self, token_id: str, user_id: int, now) -> str:
        """Decrypt an active token belonging to the owner."""
        token_id = (token_id or "").strip()
        if token_id == "" or user_id <= 0:
            raise APITokenNotFoundError()
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT sealed_token FROM api_tokens WHERE id = :id AND user_id = :uid "
                        "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > :now)"
                    ),
                    {"id": token_id, "uid": user_id, "now": time_ptr(now)},
                )
            ).first()
        if row is None:
            raise APITokenNotFoundError()
        return await self._open_api_token(user_id, token_id, row._mapping["sealed_token"] or "")

    async def active_api_token_by_hash(self, token_hash: str, now) -> models.APIToken | None:
        """Validate a hash and touch last_used_at at most every five minutes."""
        token_hash = (token_hash or "").strip()
        if not token_hash:
            return None
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, name, prefix, token_hash, sealed_token, "
                        "last_used_at, expires_at, created_at, revoked_at "
                        "FROM api_tokens WHERE token_hash = :hash AND revoked_at IS NULL "
                        "AND (expires_at IS NULL OR expires_at > :now)"
                    ),
                    {"hash": token_hash, "now": time_ptr(now)},
                )
            ).first()
        if row is None:
            return None
        token = _row_to_token(row)
        last_used = token.last_used_at
        if last_used is not None and last_used.tzinfo is not None:
            last_used = last_used.astimezone(dt.UTC).replace(tzinfo=None)
        compare_now = (
            now.astimezone(dt.UTC).replace(tzinfo=None)
            if now.tzinfo is not None
            else now
        )
        if last_used is None or (compare_now - last_used).total_seconds() >= LAST_USED_WRITE_INTERVAL_SECONDS:
            async with self.engine.begin() as conn:
                result = await conn.execute(
                    text(
                        "UPDATE api_tokens SET last_used_at = :now WHERE id = :id "
                        "AND (last_used_at IS NULL OR last_used_at < :threshold)"
                    ),
                    {
                        "now": time_ptr(now),
                        "id": token.id,
                        "threshold": time_ptr(now - dt.timedelta(minutes=5)),
                    },
                )
                if result.rowcount:
                    token.last_used_at = now
        return token

    async def revoke_api_token(self, token_id: str, user_id: int, now) -> bool:
        if not (token_id or "").strip() or user_id <= 0:
            return False
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE api_tokens SET revoked_at = :now, sealed_token = '' "
                    "WHERE id = :id AND user_id = :uid AND revoked_at IS NULL"
                ),
                {"now": time_ptr(now), "id": token_id, "uid": user_id},
            )
        return bool(result.rowcount)


__all__ = [
    "LAST_USED_WRITE_INTERVAL_SECONDS",
    "SESSION_SEAL_PREFIX",
    "APITokenDecryptError",
    "APITokenNotFoundError",
    "APITokenNotRetrievableError",
    "TokensRepo",
    "api_token_aad",
    "api_token_fallback_aead",
]