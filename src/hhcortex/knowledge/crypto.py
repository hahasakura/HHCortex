"""AES-256-GCM sealing for knowledge connector credentials."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hhcortex.domain import knowledge as domain_knowledge
from hhcortex.domain import models as domain_models

CONNECTOR_SECRET_PREFIX = "v1:"
LOCAL_DEV_SECRET = "hhcortex-local-dev-knowledge-secret"

ERR_SECRET_KEY_REQUIRED = (
    "未配置知识库凭据加密密钥（HHCORTEX_KNOWLEDGE_SECRET_KEY 或 AGENTFLOW_SESSION_SECRET）"
)


class SecretError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


def auth_required_env() -> bool:
    value = (os.environ.get("AGENTFLOW_AUTH_REQUIRED") or "").strip()
    if not value:
        return False
    return value.lower() in ("1", "t", "true", "yes", "y", "on")


def platform_secret_material() -> str:
    for key in (
        (os.environ.get("HHCORTEX_KNOWLEDGE_SECRET_KEY") or "").strip(),
        (os.environ.get("AGENTFLOW_SESSION_SECRET") or "").strip(),
        (os.environ.get("SESSION_SECRET") or "").strip(),
    ):
        if key:
            return key
    if auth_required_env():
        raise SecretError(ERR_SECRET_KEY_REQUIRED)
    return LOCAL_DEV_SECRET


def connector_secret_aead() -> AESGCM:
    material = platform_secret_material()
    key = hashlib.sha256(("hhcortex/knowledge/connector-secret/v1\x00" + material).encode("utf-8")).digest()
    return AESGCM(key)


def connector_secret_aad(owner_user_id: int, connector_id: str) -> bytes:
    return f"kbconn:{int(owner_user_id)}:{(connector_id or '').strip()}".encode()


def seal_secret(owner_user_id: int, connector_id: str, secret: domain_models.KnowledgeConnectorSecret) -> str:
    if not domain_knowledge.has_credential(secret):
        return ""
    raw = json.dumps(secret.to_wire(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    aead = connector_secret_aead()
    nonce = os.urandom(12)
    sealed = nonce + aead.encrypt(nonce, raw, connector_secret_aad(owner_user_id, connector_id))
    return CONNECTOR_SECRET_PREFIX + base64.b64encode(sealed).decode("ascii")


def open_secret(owner_user_id: int, connector_id: str, stored: str) -> domain_models.KnowledgeConnectorSecret:
    stored = (stored or "").strip()
    if not stored:
        return domain_models.KnowledgeConnectorSecret()
    if not stored.startswith(CONNECTOR_SECRET_PREFIX):
        raise SecretError("知识库连接器凭据格式无法识别")
    encoded = stored[len(CONNECTOR_SECRET_PREFIX) :]
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SecretError(str(exc) or "illegal base64 data") from exc
    aead = connector_secret_aead()
    if len(raw) < 12:
        raise SecretError("知识库连接器凭据内容不完整")
    nonce, ciphertext = raw[:12], raw[12:]
    try:
        plain = aead.decrypt(nonce, ciphertext, connector_secret_aad(owner_user_id, connector_id))
    except InvalidTag as exc:
        raise SecretError("知识库连接器凭据解密失败：cipher: message authentication failed") from exc
    try:
        parsed = json.loads(plain.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SecretError(f"知识库连接器凭据内容损坏：{exc}") from exc
    if not isinstance(parsed, dict):
        raise SecretError("知识库连接器凭据内容损坏：json: cannot unmarshal value")
    return domain_models.KnowledgeConnectorSecret.from_wire(parsed)


def redact_secrets(text: str, secret: domain_models.KnowledgeConnectorSecret) -> str:
    candidates: list[str] = []
    if (secret.token or "").strip():
        candidates.append(secret.token.strip())
    if (secret.refresh_token or "").strip():
        candidates.append(secret.refresh_token.strip())
    if (secret.oauth_client_secret or "").strip():
        candidates.append(secret.oauth_client_secret.strip())
    for v in (secret.headers or {}).values():
        if (v or "").strip():
            candidates.append(v.strip())
    for s in candidates:
        text = text.replace(s, "***")
    return text


__all__ = [
    "CONNECTOR_SECRET_PREFIX",
    "ERR_SECRET_KEY_REQUIRED",
    "LOCAL_DEV_SECRET",
    "SecretError",
    "auth_required_env",
    "connector_secret_aad",
    "connector_secret_aead",
    "open_secret",
    "platform_secret_material",
    "redact_secrets",
    "seal_secret",
]