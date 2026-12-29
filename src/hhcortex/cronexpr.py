"""Five-field cron expressions (Asia/Shanghai) with standard day-of-week semantics."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    LOCATION = ZoneInfo("Asia/Shanghai")
except (ZoneInfoNotFoundError, ValueError):  # pragma: no cover - zoneinfo data missing
    LOCATION = None

_FIELD_SPECS = (
    ("分钟", 0, 59),
    ("小时", 0, 23),
    ("日", 1, 31),
    ("月", 1, 12),
    ("周", 0, 7),
)
_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


def _atoi(raw: str) -> int | None:
    if not _INT_RE.fullmatch(raw):
        return None
    value = int(raw)
    if value < _INT64_MIN or value > _INT64_MAX:
        return None
    return value


@dataclass(frozen=True)
class Schedule:
    min: int
    hour: int
    day: int
    month: int
    dow: int
    # Standard cron: when both day fields are restricted a time matches if
    # either does; a field starting with * defers to the other one.
    day_star: bool = False
    dow_star: bool = False

    def matches(self, t: datetime) -> bool:
        if t.tzinfo is None:
            t = t.replace(tzinfo=LOCATION)
        t = t.astimezone(LOCATION)
        if self.min & (1 << t.minute) == 0:
            return False
        if self.hour & (1 << t.hour) == 0:
            return False
        if self.month & (1 << t.month) == 0:
            return False
        day_ok = self.day & (1 << t.day) != 0
        # Python weekday is Monday=0 ... Sunday=6; scheduled days use Sunday=0 ...
        # Saturday=6.
        go_weekday = (t.weekday() + 1) % 7
        dow_ok = self.dow & (1 << go_weekday) != 0
        if self.day_star or self.dow_star:
            return day_ok and dow_ok
        return day_ok or dow_ok

    def next(self, after: datetime) -> datetime:
        if after.tzinfo is None:
            after = after.replace(tzinfo=LOCATION)
        local = after.astimezone(LOCATION).replace(second=0, microsecond=0)
        cursor = local + timedelta(minutes=1)
        limit = cursor + timedelta(days=366)
        t = cursor
        while t < limit:
            if self.matches(t):
                return t.astimezone(UTC)
            t += timedelta(minutes=1)
        raise ValueError("cron 在一年内没有下次执行时间")


def _parse_field(raw: str, minimum: int, maximum: int) -> int:
    raw = raw.strip()
    if raw == "":
        raise ValueError("为空")
    bits = 0
    for part in raw.split(","):
        part = part.strip()
        if part == "":
            raise ValueError("无效分段")
        step = 1
        range_part = part
        slash = part.find("/")
        if slash >= 0:
            range_part = part[:slash]
            n = _atoi(part[slash + 1 :])
            if n is None or n <= 0:
                raise ValueError("步长无效")
            step = n
        start, end = minimum, maximum
        if range_part != "*":
            bounds = range_part.split("-")
            if len(bounds) == 1:
                n = _atoi(bounds[0])
                if n is None:
                    raise ValueError("不是数字")
                start = end = n
            elif len(bounds) == 2:
                a = _atoi(bounds[0])
                b = _atoi(bounds[1])
                if a is None or b is None:
                    raise ValueError("范围无效")
                start, end = a, b
            else:
                raise ValueError("范围无效")
        if start < minimum or end > maximum or start > end:
            raise ValueError(f"超出 {minimum}-{maximum}")
        n = start
        while True:
            bits |= 1 << n
            if step > end - n:
                break
            n += step
    if bits == 0:
        raise ValueError("没有有效取值")
    return bits


def parse(expr: str) -> Schedule:
    fields = expr.strip().split()
    if len(fields) != len(_FIELD_SPECS):
        raise ValueError("cron 需为 5 段（分 时 日 月 周），例如 0 * * * *")
    bits = []
    for field, (name, minimum, maximum) in zip(fields, _FIELD_SPECS):
        try:
            bits.append(_parse_field(field, minimum, maximum))
        except ValueError as err:
            raise ValueError(f"{name}: {err}") from None
    dow = bits[4]
    if dow & (1 << 7):
        dow |= 1 << 0
    return Schedule(
        min=bits[0],
        hour=bits[1],
        day=bits[2],
        month=bits[3],
        dow=dow,
        day_star=fields[2].startswith("*"),
        dow_star=fields[4].startswith("*"),
    )


def next_after(expr: str, after: datetime) -> datetime:
    """Parse expr and return the next matching UTC instant strictly after `after`."""
    return parse(expr).next(after)