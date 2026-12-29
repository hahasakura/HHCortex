"""Time and JSON helpers."""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from dataclasses import is_dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ZERO_TIME = datetime(1, 1, 1, tzinfo=UTC)
BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")

_RFC3339_FORMATS = (
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
)


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def is_zero_time(value: datetime | None) -> bool:
    if value is None:
        return True
    value = ensure_utc(value)
    return value == ZERO_TIME


def parse_time(value: Any) -> datetime:
    """Parse a timestamp JSON value.

    JSON null leaves the zero time.
    """

    if value is None:
        return ZERO_TIME
    if isinstance(value, datetime):
        return ensure_utc(value)
    if not isinstance(value, str):
        raise ValueError("Time.UnmarshalJSON: input is not a JSON string")
    text = value
    if text.endswith("Z"):
        # Python's fromisoformat accepts Z in recent versions, but normalising
        # also works on older Python builds and preserves UTC.
        normalized = text
    else:
        normalized = text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        # Handle fractional seconds longer than microseconds.
        try:
            parsed = _parse_rfc3339_extra(text)
        except ValueError:
            raise ValueError(f'parsing time "{value}" as RFC3339 failed') from None
    return ensure_utc(parsed)


def _parse_rfc3339_extra(text: str) -> datetime:
    main = text
    offset = UTC
    if main.endswith("Z"):
        main = main[:-1]
    else:
        sign_index = max(main.rfind("+"), main.rfind("-"))
        # Skip the date's own dashes; an offset occurs after the T separator.
        t_index = main.find("T")
        if t_index >= 0 and sign_index > t_index:
            sign = 1 if main[sign_index] == "+" else -1
            off = main[sign_index + 1 :]
            main = main[:sign_index]
            if ":" in off:
                hours_text, minutes_text = off.split(":", 1)
            elif len(off) == 4:
                hours_text, minutes_text = off[:2], off[2:]
            else:
                hours_text = off
                minutes_text = "0"
            offset = timezone(sign * timedelta(hours=int(hours_text), minutes=int(minutes_text)))
    base, _, _fraction = main.partition(".")
    if "." not in main:
        fraction = ""
    else:
        fraction = main.split(".", 1)[1]
    fraction = fraction[:6]
    while len(fraction) < 6:
        fraction += "0"
    micro = int(fraction) if fraction else 0
    parsed = datetime.strptime(base, "%Y-%m-%dT%H:%M:%S")
    return parsed.replace(microsecond=micro, tzinfo=offset)


def format_time(value: datetime | None) -> str:
    """Format a timestamp as RFC3339Nano JSON."""

    if value is None:
        return "0001-01-01T00:00:00Z"
    value = ensure_utc(value)
    base = (
        f"{value.year:04d}-{value.month:02d}-{value.day:02d}"
        f"T{value.hour:02d}:{value.minute:02d}:{value.second:02d}"
    )
    if value.microsecond:
        frac = f"{value.microsecond:06d}".rstrip("0")
        base += "." + frac
    return base + "Z"


def format_beijing_date(value: datetime) -> str:
    local = value.astimezone(BEIJING)
    return f"{local.year:04d}-{local.month:02d}-{local.day:02d}"


def to_jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError("unsupported float value")
        return value
    if isinstance(value, datetime):
        return format_time(value)
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_jsonable(to_dict())
    if is_dataclass(value):
        return to_jsonable({field: getattr(value, field) for field in value.__dataclass_fields__})
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def json_dumps_indent(value: Any) -> str:
    return json.dumps(to_jsonable(value), ensure_ascii=False, indent=2)


def parse_json_bytes(data: bytes) -> Any:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(str(exc)) from exc
    decoder = json.JSONDecoder()
    idx = 0
    length = len(text)
    while idx < length and text[idx] in " \t\r\n":
        idx += 1
    if idx >= length:
        raise ValueError("unexpected end of JSON input")
    obj, end = decoder.raw_decode(text, idx)
    while end < length and text[end] in " \t\r\n":
        end += 1
    if end != length:
        raise ValueError("unexpected trailing JSON content")
    return obj


def retry_windows_sharing(operation: Any, *, attempts: int = 100, delay: float = 0.01) -> Any:
    """Retry transient Windows sharing violations around replace/open calls.

    Python's Windows file APIs do not share delete access the same way as
    other runtimes, so a concurrent reader or scanner can briefly hold a file
    that is being atomically replaced.  Unix keeps the single-attempt path.
    """

    if os.name != "nt":
        return operation()
    for attempt in range(attempts):
        try:
            return operation()
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def parse_json_file(path: str | os.PathLike[str]) -> Any:
    """Read a small regular JSON file (<= 1 MiB), rejecting trailing content."""

    path_str = os.fspath(path)

    def read_file() -> Any:
        info = os.lstat(path_str)
        import stat as stat_module

        if not stat_module.S_ISREG(info.st_mode) or info.st_size > (1 << 20):
            raise ManagedJSONError(f"invalid managed CLI JSON file: {path_str}")
        with open(path_str, "rb") as handle:
            data = handle.read((1 << 20) + 1)
        return data

    data = retry_windows_sharing(read_file)
    return parse_json_bytes(data)


class ManagedJSONError(ValueError):
    pass


def write_temporary_json(directory: str | os.PathLike[str], value: Any) -> str:
    data = json_dumps_indent(value) + "\n"
    directory_str = os.fspath(directory)
    fd, path = tempfile.mkstemp(prefix=".managed-cli-", dir=directory_str)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def atomic_json(path: str | os.PathLike[str], value: Any) -> None:
    path_str = os.fspath(path)
    try:
        info = os.lstat(path_str)
    except FileNotFoundError:
        info = None
    if info is not None:
        import stat as stat_module

        if not stat_module.S_ISREG(info.st_mode):
            raise ManagedJSONError("refuse to replace non-regular managed state file")
    tmp = write_temporary_json(os.path.dirname(path_str) or ".", value)
    try:
        retry_windows_sharing(lambda: os.replace(tmp, path_str))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def is_path_regular(path: str | os.PathLike[str]) -> bool:
    import stat as stat_module

    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat_module.S_ISREG(info.st_mode)


def path_str(path: Path | str) -> str:
    return os.fspath(path)