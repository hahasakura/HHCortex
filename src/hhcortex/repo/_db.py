"""Shared persistence helpers for the domain repos.

Every domain repo works on raw SQL through the same async engine, so the generic JSON-payload pattern (an ``id``/``name``/``payload`` table whose payload carries a serialized model) is implemented once here.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from typing import Any, TypeVar

from sqlalchemy import text

T = TypeVar("T")


def utc_now() -> dt.datetime:
    """Naive UTC ``time.Now().UTC()``."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def as_datetime(value: Any) -> dt.datetime | None:
    """Raw SQL returns DATETIME as datetime on MySQL but text on SQLite."""
    if value is None or isinstance(value, dt.datetime):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return dt.datetime.fromisoformat(raw)
    except ValueError:
        return None


def time_ptr(value: dt.datetime | None) -> str | None:
    """Bind a nullable DATETIME in the format MySQL and SQLite both compare."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    if value == dt.datetime.min or value.year <= 1:
        return None
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


def wire(value: Any) -> Any:
    """Return the wire dict of a model, or the value itself for plain data."""
    to_wire = getattr(value, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    if isinstance(value, dt.datetime):
        return time_ptr(value)
    if isinstance(value, bytes):
        import base64

        return base64.b64encode(value).decode("ascii")
    if isinstance(value, list | tuple):
        return [wire(item) for item in value]
    if isinstance(value, dict):
        return {key: wire(item) for key, item in value.items()}
    return value


def json_text(value: Any) -> str:
    """Marshal like ``mustJSON``: compact JSON, ``{}`` when nothing is written."""
    raw = json.dumps(wire(value), ensure_ascii=False, separators=(",", ":"))
    return raw or "{}"


def payload_value(raw: Any) -> Any:
    """Decode a stored payload column.

    MySQL/asyncmy returns text (or dict for JSON columns) while aiosqlite
    returns text; bytes appear when a caller bound encoded JSON.
    """
    if raw is None:
        return None
    if isinstance(raw, dict | list):
        return raw
    if isinstance(raw, bytes | bytearray):
        raw = bytes(raw).decode("utf-8", "replace")
    return json.loads(raw)


def payload_json_text(path: str, *, is_mysql: bool) -> str:
    """Portable "extract text at a payload JSON path" projection.

    ``path`` is the JSON path below ``$.`` and must be a code constant.
    """
    if is_mysql:
        return f"JSON_UNQUOTE(JSON_EXTRACT(payload, '$.{path}'))"
    return f"json_extract(payload, '$.{path}')"


def execution_context_json_text(path: str, *, is_mysql: bool) -> str:
    """``execution_context`` counterpart of :func:`payload_json_text`."""
    if is_mysql:
        return f"JSON_UNQUOTE(JSON_EXTRACT(execution_context, '$.{path}'))"
    return f"json_extract(execution_context, '$.{path}')"


def upsert_sql(table: str, values: dict[str, Any], is_mysql: bool) -> str:
    """Build the ``upsert`` statement (all columns replaced on conflict)."""
    columns = sorted(values)
    placeholders = ", ".join(f":{name}" for name in columns)
    if is_mysql:
        updates = ", ".join(f"{name} = VALUES({name})" for name in columns)
        return (
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON DUPLICATE KEY UPDATE {updates}"
        )
    updates = ", ".join(f"{name} = excluded.{name}" for name in columns)
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
        f"ON CONFLICT DO UPDATE SET {updates}"
    )


async def upsert(conn, table: str, values: dict[str, Any], *, is_mysql: bool) -> None:
    """Insert a full row, replacing every column when the primary key exists."""
    try:
        await conn.execute(text(upsert_sql(table, values, is_mysql)), values)
    except Exception as err:
        raise RuntimeError(f"{table} write: {err}") from err


def upsert_columns_sql(
    table: str, values: dict[str, Any], update_columns: list[str], is_mysql: bool
) -> str:
    """Insert a row and update only ``update_columns`` on conflict."""
    columns = sorted(values)
    placeholders = ", ".join(f":{name}" for name in columns)
    if is_mysql:
        updates = ", ".join(f"{name} = VALUES({name})" for name in update_columns)
        return (
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON DUPLICATE KEY UPDATE {updates}"
        )
    updates = ", ".join(f"{name} = excluded.{name}" for name in update_columns)
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
        f"ON CONFLICT DO UPDATE SET {updates}"
    )


async def upsert_columns(
    conn,
    table: str,
    values: dict[str, Any],
    update_columns: list[str],
    *,
    is_mysql: bool,
) -> None:
    try:
        await conn.execute(
            text(upsert_columns_sql(table, values, update_columns, is_mysql)), values
        )
    except Exception as err:
        raise RuntimeError(f"{table} write: {err}") from err


async def insert_ignore(
    conn, table: str, values: dict[str, Any], *, is_mysql: bool
) -> bool:
    """Insert a row, keeping the existing one on conflict; report insertion."""
    columns = sorted(values)
    placeholders = ", ".join(f":{name}" for name in columns)
    verb = "INSERT IGNORE" if is_mysql else "INSERT OR IGNORE"
    result = await conn.execute(
        text(
            f"{verb} INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
        ),
        values,
    )
    return (result.rowcount or 0) > 0


async def payload_one(  # noqa: UP047
    conn, table: str, row_id: str, decode: Callable[[Any], T], *, where: str = "id"
) -> T | None:
    """Read a single JSON payload row by primary key."""
    row = (
        await conn.execute(
            text(f"SELECT payload FROM {table} WHERE {where} = :id"), {"id": row_id}
        )
    ).first()
    if row is None:
        return None
    raw = payload_value(row._mapping["payload"])
    if raw is None:
        return None
    try:
        return decode(raw)
    except (ValueError, TypeError):
        return None


PAYLOAD_MENTIONS_CHUNK = 64


async def payload_mentions(conn, table: str, ids: list[str], *, is_mysql: bool) -> dict[str, bool]:
    """Report which ids appear anywhere in a payload column.

    Each chunk of ids costs one table scan that returns a single row of flags.
    A database error propagates because callers that delete what nothing
    mentions must then keep everything.
    """
    found: dict[str, bool] = {}
    has = "INSTR(CAST(payload AS CHAR), :{name}) > 0" if is_mysql else (
        "instr(CAST(payload AS TEXT), :{name}) > 0"
    )
    for start in range(0, len(ids), PAYLOAD_MENTIONS_CHUNK):
        chunk = ids[start : start + PAYLOAD_MENTIONS_CHUNK]
        columns = []
        params: dict[str, Any] = {}
        for index, item in enumerate(chunk):
            name = f"id{index}"
            columns.append(f"MAX(CASE WHEN {has.format(name=name)} THEN 1 ELSE 0 END)")
            params[name] = item
        try:
            row = (await conn.execute(
                text("SELECT " + ", ".join(columns) + f" FROM {table}"), params
            )).first()
        except Exception as err:
            raise RuntimeError(f"scan {table} for attachment references: {err}") from err
        if row is None:
            continue
        values = list(row._mapping.values())
        for index, item in enumerate(chunk):
            value = values[index] if index < len(values) else None
            if value is not None and int(value) > 0:
                found[item] = True
    return found


async def payload_list(  # noqa: UP047
    conn,
    table: str,
    decode: Callable[[Any], T],
    query: str = "",
    params: dict[str, Any] | None = None,
) -> list[T]:
    """Read every JSON payload row matching the optional condition."""
    sql = f"SELECT payload FROM {table}"
    if query:
        sql += f" WHERE {query}"
    rows = (await conn.execute(text(sql), params or {})).fetchall()
    out: list[T] = []
    for row in rows:
        raw = payload_value(row._mapping["payload"])
        if raw is None:
            continue
        try:
            out.append(decode(raw))
        except (ValueError, TypeError):
            continue
    return out