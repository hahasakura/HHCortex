"""Row accessors for the run-family tables.

Rows map onto objects here; every helper tolerates a missing column and a NULL value because legacy rows predate several columns.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

from ._db import as_datetime, payload_value


def row_get(row: Mapping[str, Any], name: str) -> Any:
    try:
        return row[name]
    except (KeyError, IndexError):
        return None


def row_str(row: Mapping[str, Any], name: str) -> str:
    value = row_get(row, name)
    return "" if value is None else str(value)


def row_int(row: Mapping[str, Any], name: str) -> int:
    value = row_get(row, name)
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def row_bool(row: Mapping[str, Any], name: str) -> bool:
    value = row_get(row, name)
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, int | float):
        return value != 0
    return str(value).strip() in ("1", "true", "True", "TRUE")


def row_time(row: Mapping[str, Any], name: str) -> dt.datetime | None:
    return as_datetime(row_get(row, name))


def decode_struct(row: Mapping[str, Any], name: str, cls: Any) -> Any:
    """Decode one JSON column, ignoring decode failures."""
    raw = row_get(row, name)
    if raw is None:
        return cls()
    try:
        value = payload_value(raw)
    except (TypeError, ValueError):
        return cls()
    if value is None:
        return cls()
    try:
        return cls.from_wire(value)
    except (TypeError, ValueError, KeyError, AttributeError):
        return cls()


def decode_list(row: Mapping[str, Any], name: str, cls: Any) -> list[Any]:
    raw = row_get(row, name)
    if raw is None:
        return []
    try:
        value = payload_value(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    out: list[Any] = []
    for item in value:
        try:
            out.append(cls.from_wire(item))
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
    return out


__all__ = [
    "decode_list",
    "decode_struct",
    "row_bool",
    "row_get",
    "row_int",
    "row_str",
    "row_time",
]