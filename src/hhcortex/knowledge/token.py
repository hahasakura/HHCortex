"""Stateless HMAC-SHA256 bearer tokens for the knowledge proxy endpoint."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
from dataclasses import dataclass

from hhcortex.domain.models import KnowledgeRef

from .crypto import SecretError, platform_secret_material

PROXY_TOKEN_PREFIX = "afkb1."
PROXY_TOKEN_TTL = 48 * 3600

ERR_INVALID_PROXY_TOKEN = "invalid knowledge proxy token"
ERR_PROXY_TOKEN_EXPIRED = "knowledge proxy token expired"
ERR_MISSING_CONNECTOR_REF = "missing knowledge connector reference"


class ProxyTokenError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


@dataclass
class ProxyClaims:
    ref: KnowledgeRef | None = None
    attempt: int = 0
    run_id: str = ""
    node_id: str = ""
    project_id: str = ""
    user_id: int = 0
    agent_id: str = ""
    expires_at: int = 0

    def to_wire(self) -> dict:
        out: dict = {}
        if self.ref is not None:
            out["ref"] = self.ref.to_wire()
        if self.attempt:
            out["attempt"] = self.attempt
        if self.run_id:
            out["run"] = self.run_id
        if self.node_id:
            out["node"] = self.node_id
        if self.project_id:
            out["p"] = self.project_id
        if self.user_id:
            out["u"] = self.user_id
        if self.agent_id:
            out["a"] = self.agent_id
        out["e"] = self.expires_at
        return out


def _now_unix(now: dt.datetime | float | None) -> int:
    if now is None:
        return int(dt.datetime.now(dt.UTC).timestamp())
    if isinstance(now, dt.datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=dt.UTC)
        return int(now.timestamp())
    return int(now)


def _proxy_signing_key() -> bytes:
    material = platform_secret_material()
    return hashlib.sha256(("hhcortex/knowledge/proxy-token/v1\x00" + material).encode("utf-8")).digest()


def _sign_proxy_body(key: bytes, body: str) -> str:
    return hmac.new(key, body.encode("utf-8"), hashlib.sha256).hexdigest()


def sign_proxy_token(claims: ProxyClaims, now: dt.datetime | float | None = None) -> str:
    if claims.ref is None or not (claims.ref.connector_id or "").strip():
        raise ProxyTokenError(ERR_MISSING_CONNECTOR_REF)
    key = _proxy_signing_key()
    if claims.expires_at == 0:
        claims.expires_at = _now_unix(now) + PROXY_TOKEN_TTL
    raw = json.dumps(claims.to_wire(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = PROXY_TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return body + "." + _sign_proxy_body(key, body)


def verify_proxy_token(token: str, now: dt.datetime | float | None = None) -> ProxyClaims:
    key = _proxy_signing_key()
    token = (token or "").strip()
    if not token.startswith(PROXY_TOKEN_PREFIX):
        raise ProxyTokenError(ERR_INVALID_PROXY_TOKEN)
    dot = token.rfind(".")
    if dot <= len(PROXY_TOKEN_PREFIX):
        raise ProxyTokenError(ERR_INVALID_PROXY_TOKEN)
    body, sig = token[:dot], token[dot + 1 :]
    if not hmac.compare_digest(sig.encode("utf-8"), _sign_proxy_body(key, body).encode("utf-8")):
        raise ProxyTokenError(ERR_INVALID_PROXY_TOKEN)
    encoded = body[len(PROXY_TOKEN_PREFIX) :]
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ProxyTokenError(ERR_INVALID_PROXY_TOKEN) from exc
    if not isinstance(parsed, dict):
        raise ProxyTokenError(ERR_INVALID_PROXY_TOKEN)
    try:
        ref_raw = parsed.get("ref")
        ref = KnowledgeRef.from_wire(ref_raw) if isinstance(ref_raw, dict) else None
        claims = ProxyClaims(
            ref=ref,
            attempt=int(parsed.get("attempt", 0) or 0),
            run_id=str(parsed.get("run") or ""),
            node_id=str(parsed.get("node") or ""),
            project_id=str(parsed.get("p") or ""),
            user_id=int(parsed.get("u", 0) or 0),
            agent_id=str(parsed.get("a") or ""),
            expires_at=int(parsed.get("e", 0) or 0),
        )
    except (TypeError, ValueError) as exc:
        raise ProxyTokenError(ERR_INVALID_PROXY_TOKEN) from exc
    if claims.expires_at <= _now_unix(now):
        raise ProxyTokenError(ERR_PROXY_TOKEN_EXPIRED)
    if claims.ref is None or not (claims.ref.connector_id or "").strip():
        raise ProxyTokenError(ERR_INVALID_PROXY_TOKEN)
    return claims


__all__ = [
    "ERR_INVALID_PROXY_TOKEN",
    "ERR_MISSING_CONNECTOR_REF",
    "ERR_PROXY_TOKEN_EXPIRED",
    "PROXY_TOKEN_PREFIX",
    "PROXY_TOKEN_TTL",
    "ProxyClaims",
    "ProxyTokenError",
    "SecretError",
    "sign_proxy_token",
    "verify_proxy_token",
]