"""Control-plane preview configuration."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..procwatch import parse_duration

DEFAULT_MAX_FILES = 20_000
DEFAULT_MAX_COMPRESSED = 100 << 20
DEFAULT_MAX_EXPANDED = 500 << 20
HARD_MAX_FILES = 50_000
HARD_MAX_COMPRESSED = 500 << 20
HARD_MAX_EXPANDED = 2 << 30
DEFAULT_RETENTION = 30 * 24 * 3600.0
MAX_RETENTION = 30 * 24 * 3600.0
DEFAULT_FINALIZE_AFTER = 15 * 60.0
DEFAULT_SESSION_TTL = 30 * 60.0
DEFAULT_IDLE_GC_INTERVAL = 60.0

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1
_INT_MAX = (1 << 63) - 1  # 64-bit signed integer range on supported hosts
_GO_DECIMAL_INT_RE = re.compile(r"[+-]?[0-9]+")


@dataclass
class Config:
    public_host: str = ""
    public_scheme: str = ""
    public_url: str = ""
    frame_ancestors: str = ""
    max_files: int = 0
    max_compressed: int = 0
    max_expanded: int = 0
    default_retention: float = 0.0
    finalization_timeout: float = 0.0
    session_ttl: float = 0.0


def _positive_int_from_env(key: str, fallback: int, bit_size: int) -> int:
    raw = os.environ.get(key, "").strip()
    if raw == "" or not _GO_DECIMAL_INT_RE.fullmatch(raw):
        return fallback
    try:
        value = int(raw, 10)
    except ValueError:
        return fallback
    if value <= 0:
        return fallback
    if bit_size < 64:
        limit = (1 << (bit_size - 1)) - 1
        if value > limit:
            return fallback
    elif value > _INT64_MAX:
        return fallback
    return value


def int_from_env(key: str, fallback: int) -> int:
    return _positive_int_from_env(key, fallback, 64)


def int64_from_env(key: str, fallback: int) -> int:
    return _positive_int_from_env(key, fallback, 64)


def duration_from_env(key: str, fallback: float) -> float:
    raw = os.environ.get(key, "").strip()
    if raw == "":
        return fallback
    try:
        n = int(raw, 10) if _GO_DECIMAL_INT_RE.fullmatch(raw) else None
    except ValueError:
        n = None
    if n is not None:
        if n > 0 and n <= _INT64_MAX:
            return float(n)
        if _INT64_MIN <= n <= _INT64_MAX:
            # If integer parsing succeeded but n <= 0, fall through to duration parsing.
            pass
    nanos = parse_duration(raw)
    if nanos is None or nanos <= 0:
        return fallback
    return nanos / 1_000_000_000


def split_public_url(raw: str) -> tuple[str, str, bool]:
    value = (raw or "").strip()
    if value == "":
        return "", "", False
    if "://" not in value:
        value = "https://" + value
    try:
        parts = urlsplit(value)
    except ValueError:
        return "", "", False
    if parts.hostname in (None, "") or parts.netloc == "":
        return "", "", False
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "", "", False
    if parts.scheme not in ("http", "https"):
        return "", "", False
    # The host part preserves its port number and excludes userinfo.
    return parts.scheme, parts.netloc, True


def load_config() -> Config:
    cfg = Config(
        public_scheme=os.environ.get("AGENTFLOW_PREVIEW_PUBLIC_SCHEME", "").strip(),
        public_url=os.environ.get("AGENTFLOW_PREVIEW_PUBLIC_URL", "").strip(),
        frame_ancestors=os.environ.get("AGENTFLOW_PREVIEW_FRAME_ANCESTORS", "").strip(),
        max_files=int_from_env("AGENTFLOW_PREVIEW_MAX_FILES", DEFAULT_MAX_FILES),
        max_compressed=int64_from_env("AGENTFLOW_PREVIEW_MAX_COMPRESSED", DEFAULT_MAX_COMPRESSED),
        max_expanded=int64_from_env("AGENTFLOW_PREVIEW_MAX_EXPANDED", DEFAULT_MAX_EXPANDED),
        default_retention=duration_from_env("AGENTFLOW_PREVIEW_TTL", DEFAULT_RETENTION),
        finalization_timeout=duration_from_env("AGENTFLOW_PREVIEW_FINALIZE_TIMEOUT", DEFAULT_FINALIZE_AFTER),
        session_ttl=duration_from_env("AGENTFLOW_PREVIEW_SESSION_TTL", DEFAULT_SESSION_TTL),
    )
    if cfg.default_retention <= 0 or cfg.default_retention > MAX_RETENTION:
        cfg.default_retention = DEFAULT_RETENTION
    if cfg.max_files < 1 or cfg.max_files > HARD_MAX_FILES:
        cfg.max_files = DEFAULT_MAX_FILES
    if cfg.max_compressed < 1 or cfg.max_compressed > HARD_MAX_COMPRESSED:
        cfg.max_compressed = DEFAULT_MAX_COMPRESSED
    if cfg.max_expanded < 1 or cfg.max_expanded > HARD_MAX_EXPANDED:
        cfg.max_expanded = DEFAULT_MAX_EXPANDED
    if cfg.public_scheme == "":
        cfg.public_scheme = "https"
    if cfg.frame_ancestors == "":
        cfg.frame_ancestors = "'self'"
    scheme, host, ok = split_public_url(cfg.public_url)
    if ok:
        cfg.public_scheme = scheme
        cfg.public_host = host
    return cfg


LoadConfig = load_config
SplitPublicURL = split_public_url

__all__ = [
    "DEFAULT_FINALIZE_AFTER",
    "DEFAULT_IDLE_GC_INTERVAL",
    "DEFAULT_MAX_COMPRESSED",
    "DEFAULT_MAX_EXPANDED",
    "DEFAULT_MAX_FILES",
    "DEFAULT_RETENTION",
    "DEFAULT_SESSION_TTL",
    "HARD_MAX_COMPRESSED",
    "HARD_MAX_EXPANDED",
    "HARD_MAX_FILES",
    "MAX_RETENTION",
    "Config",
    "LoadConfig",
    "SplitPublicURL",
    "duration_from_env",
    "int64_from_env",
    "int_from_env",
    "load_config",
    "split_public_url",
]