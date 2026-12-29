"""Knowledge connector redaction and credential detection."""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import urlsplit, urlunsplit

from .constants import (
    ConnectorTypeFeishu,
    ConnectorTypeNotion,
    ConnectorTypeObsidian,
    ConnectorTypeSiYuan,
    ConnectorTypeWeKnora,
)
from .models import KnowledgeConnector, KnowledgeConnectorSecret

_NATIVE_REST_TYPES = {
    ConnectorTypeWeKnora,
    ConnectorTypeObsidian,
    ConnectorTypeNotion,
    ConnectorTypeSiYuan,
    ConnectorTypeFeishu,
}


def is_native_rest_connector_type(typ: str) -> bool:
    """Whether typ uses the canonical 4-tool native read-only REST contract."""
    return (typ or "").strip().lower() in _NATIVE_REST_TYPES


def has_credential(secret: KnowledgeConnectorSecret) -> bool:
    """Whether any upstream credential material is present."""
    if (
        (secret.token or "").strip() != ""
        or (secret.refresh_token or "").strip() != ""
        or (secret.oauth_client_secret or "").strip() != ""
    ):
        return True
    return any((value or "").strip() != "" for value in (secret.headers or {}).values())


def _go_url_parse_ok(raw: str) -> bool:
    """Approximate URL parsing validation for the inputs we scrub."""
    for ch in raw:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            return False
    # net/url rejects a scheme-looking prefix without valid scheme characters.
    if ":" in raw:
        scheme = raw.split(":", 1)[0]
        if scheme and not scheme[0].isalpha():
            return False
    return True


def public_connector_endpoint(raw: str, typ: str) -> str:
    """Strip userinfo and, for native REST connectors, query/fragment."""
    raw = (raw or "").strip()
    if raw == "":
        return raw
    native = is_native_rest_connector_type(typ)
    if not _go_url_parse_ok(raw):
        if native:
            cut = min((i for i in (raw.find("?"), raw.find("#")) if i >= 0), default=-1)
            if cut >= 0:
                return raw[:cut]
        return raw
    parts = urlsplit(raw)
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    query = parts.query
    fragment = parts.fragment
    if native:
        query = ""
        fragment = ""
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def public_knowledge_connector(connector: KnowledgeConnector) -> KnowledgeConnector:
    """Client-safe copy with sealed credentials stripped and sensitive URL parts scrubbed."""
    return replace(
        connector,
        secret_enc="",
        endpoint=public_connector_endpoint(connector.endpoint, connector.type),
    )


__all__ = [
    "has_credential",
    "is_native_rest_connector_type",
    "public_connector_endpoint",
    "public_knowledge_connector",
]