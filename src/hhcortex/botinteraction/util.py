from __future__ import annotations

import datetime as dt
import json
import secrets
from typing import Any

from ..domain.notification_template import notification_text as _notification_text


class _ErrorMeta(type):
    """Lets sentinel error classes stringify to their default message.

    The notification service compares ``str(getattr(botinteraction, name))``
    and ``str(err)`` to classify failures.
    """

    def __str__(cls) -> str:
        return str(getattr(cls, "_default_message", cls.__name__))

    def __repr__(cls) -> str:
        return cls.__name__


class DefaultMessageError(Exception, metaclass=_ErrorMeta):
    """Base for sentinel errors carrying a fixed default message."""

    _default_message = ""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message if message is not None else self._default_message)

    def __str__(self) -> str:
        text = super().__str__()
        return text if text != "" else str(self._default_message)


def utc_now() -> dt.datetime:
    """Naive UTC datetime, matching the repository clock."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def from_unix_us(us: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(us / 1_000_000, tz=dt.UTC).replace(tzinfo=None)


def from_unix_ms(ms: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.UTC).replace(tzinfo=None)


def to_unix_ms(value: dt.datetime | None) -> int:
    if value is None or value.year <= 1:
        return 0
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return int(value.timestamp() * 1000)


def random_id() -> str:
    """Generate an id from 16 random bytes as lowercase hex."""
    return secrets.token_hex(16)


def truncate_utf8(value: str, limit: int) -> str:
    """Cut to *limit* UTF-8 bytes, replacing the tail with an ellipsis."""
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    cut = max(limit - len("…".encode()), 0)
    while cut > 0 and (raw[cut] & 0xC0) == 0x80:
        cut -= 1
    return raw[:cut].decode("utf-8", errors="ignore") + "…"


def truncate_bytes(value: str, limit: int) -> str:
    """Truncate a string to at most ``limit`` UTF-8 bytes, keeping a valid UTF-8 prefix."""
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    return raw[:limit].decode("utf-8", errors="ignore")


def truncate_runes(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    return value[:limit]


def marshal_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def unmarshal_json(raw: bytes | str) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    return json.loads(raw)


def parse_json_object(raw: bytes | str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = unmarshal_json(raw) if not isinstance(raw, dict) else raw
    except (ValueError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def notification_text_value(value: str, limit: int) -> str:
    return _notification_text(value, limit)