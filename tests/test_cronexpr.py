"""Cron expression parsing and schedule semantics tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hhcortex import cronexpr

LOC = cronexpr.LOCATION


def shanghai(y: int, m: int, d: int, h: int, minute: int) -> datetime:
    return datetime(y, m, d, h, minute, tzinfo=LOC)


def test_parse_rejects_invalid_expressions():
    for expr in [
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "*/x * * * *",
        "5-1 * * * *",
        "1-2-3 * * * *",
        "a * * * *",
        "1,,2 * * * *",
    ]:
        with pytest.raises(ValueError):
            cronexpr.parse(expr)


def test_matches_lists_ranges_and_steps():
    sched = cronexpr.parse("0,30 9-17/4 * * 1-5")
    cases = [
        (shanghai(2026, 9, 28, 9, 0), True),
        (shanghai(2026, 9, 28, 13, 30), True),
        (shanghai(2026, 9, 28, 17, 0), True),
        (shanghai(2026, 9, 28, 11, 0), False),
        (shanghai(2026, 9, 28, 9, 15), False),
        (shanghai(2026, 9, 27, 9, 0), False),
    ]
    for at, want in cases:
        assert sched.matches(at) is want, at


def test_day_of_week_seven_is_sunday():
    sched = cronexpr.parse("0 8 * * 7")
    assert sched.matches(shanghai(2026, 9, 27, 8, 0))
    assert not sched.matches(shanghai(2026, 9, 28, 8, 0))


def test_day_of_month_and_week_match_either_when_both_restricted():
    cases = [
        ("0 9 1 * 1", shanghai(2026, 10, 1, 9, 0), True),
        ("0 9 1 * 1", shanghai(2026, 10, 5, 9, 0), True),
        ("0 9 1 * 1", shanghai(2026, 10, 6, 9, 0), False),
        ("0 9 1 * *", shanghai(2026, 10, 5, 9, 0), False),
        ("0 9 * * 1", shanghai(2026, 10, 1, 9, 0), False),
        ("0 9 */2 * 1", shanghai(2026, 10, 3, 9, 0), False),
        ("0 9 */2 * 1", shanghai(2026, 10, 5, 9, 0), True),
        ("0 9 1 * */3", shanghai(2026, 10, 1, 9, 0), False),
    ]
    for expr, at, want in cases:
        assert cronexpr.parse(expr).matches(at) is want, (expr, at)
    nxt = cronexpr.next_after("0 9 1 * 1", shanghai(2026, 10, 1, 9, 0))
    assert nxt == shanghai(2026, 10, 5, 9, 0)


def test_matches_uses_shanghai_time():
    sched = cronexpr.parse("0 9 * * *")
    assert sched.matches(datetime(2026, 9, 30, 1, 0, tzinfo=UTC))


def test_next_is_strictly_after_and_utc():
    after = shanghai(2026, 9, 30, 9, 0) + timedelta(seconds=20)
    nxt = cronexpr.next_after("0 9 * * *", after)
    want = shanghai(2026, 10, 1, 9, 0).astimezone(UTC)
    assert nxt == want
    assert nxt.tzinfo == UTC
    nxt = cronexpr.next_after("*/15 * * * *", shanghai(2026, 9, 30, 9, 14))
    assert nxt == shanghai(2026, 9, 30, 9, 15)


def test_next_reports_impossible_schedules():
    with pytest.raises(ValueError):
        cronexpr.next_after("0 0 30 2 *", datetime.now(UTC))
    with pytest.raises(ValueError):
        cronexpr.next_after("bad", datetime.now(UTC))


def test_parse_error_names_the_failing_field():
    cases = [
        ("60 * * * *", "分钟: 超出 0-59"),
        ("* 24 * * *", "小时: 超出 0-23"),
        ("* * 0 * *", "日: 超出 1-31"),
        ("* * * 13 *", "月: 超出 1-12"),
        ("* * * * 8", "周: 超出 0-7"),
        ("*/0 * * * *", "分钟: 步长无效"),
        ("* x * * *", "小时: 不是数字"),
        ("* * 1-2-3 * *", "日: 范围无效"),
        ("* * * 1,,2 *", "月: 无效分段"),
    ]
    for expr, want in cases:
        with pytest.raises(ValueError) as excinfo:
            cronexpr.parse(expr)
        assert str(excinfo.value) == want


def test_parse_sets_every_field_in_order():
    sched = cronexpr.parse("5 6 7 8 2")
    assert sched == cronexpr.Schedule(min=1 << 5, hour=1 << 6, day=1 << 7, month=1 << 8, dow=1 << 2)