"""Managed CLI scheduler tests."""

from __future__ import annotations

import asyncio
import os
import time
from datetime import UTC, datetime, timedelta

import pytest
from test_managedcli_helpers import UpdaterFixture, new_updater_fixture, write_test_file

from hhcortex.managedcli import (
    BEIJING,
    Installation,
    ManagedCLIError,
    Report,
    WithUpdateLock,
    next_scheduled_at,
    provider_names,
    scheduled_at,
    start,
)


async def wait_until(ready, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not ready():
        if time.monotonic() >= deadline:
            pytest.fail("condition did not become ready")
        await asyncio.sleep(0.005)


def test_next_scheduled_window_boundaries() -> None:
    for root in ("/srv/managed-a", "/srv/managed-b"):
        for date in (
            datetime(2026, 1, 1, 4, 0, tzinfo=BEIJING),
            datetime(2026, 12, 31, 4, 0, tzinfo=BEIJING),
            datetime(2028, 2, 29, 4, 0, tzinfo=BEIJING),
        ):
            at = scheduled_at(root, date)
            assert not at < date
            assert at <= date + timedelta(minutes=10)
            assert at == scheduled_at(root, date.astimezone(UTC))
            cases = [
                (at - timedelta(microseconds=1), at),
                (at, scheduled_at(root, date + timedelta(days=1))),
                (at + timedelta(microseconds=1), scheduled_at(root, date + timedelta(days=1))),
                (date + timedelta(hours=19, minutes=59), scheduled_at(root, date + timedelta(days=1))),
                (
                    date + timedelta(days=3) - timedelta(hours=4),
                    scheduled_at(root, date + timedelta(days=3)),
                ),
                (
                    date + timedelta(days=3, hours=1),
                    scheduled_at(root, date + timedelta(days=4)),
                ),
            ]
            for now, want in cases:
                got = next_scheduled_at(root, now.astimezone(UTC))
                assert got == want
                assert got > now


async def test_daily_check_window_and_high_water_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    m = f.manager
    at = scheduled_at(m.Root, datetime(2026, 1, 1, 4, 0, tzinfo=BEIJING))
    cases = [
        ("before", at - timedelta(microseconds=1), False),
        ("window", at, True),
        ("restart", at + timedelta(hours=12), False),
        ("catchup-no-backlog", at + timedelta(days=3, hours=1), True),
        ("backwards-clock", at + timedelta(days=2), False),
    ]
    for name, now, should_run in cases:
        m.Now = lambda now=now: now.astimezone(UTC)
        report = await m.Check()
        assert (report.action != "") == should_run
        if not should_run:
            assert report == Report()
        if name == "before":
            assert f.state().last_check == datetime(1, 1, 1, tzinfo=UTC)
    before = f.state().last_check
    for name in ("schedule-state.json", "candidates.json"):
        write_test_file(os.path.join(m.Root, name), "legacy-invalid")
    f.set_version("2.0.0")
    await f.update(False)
    await m.Rollback("codex")
    assert f.state().last_check == before


async def test_daily_failure_retries_next_day_and_reuses_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    m = f.manager
    f.fail_help = "codex"
    with pytest.raises(ManagedCLIError):
        await m.Check()
    f.fail_help = ""
    report = await m.Check()
    assert report.action == ""
    assert f.state().current.get("codex", Installation()).version == ""
    m.Now = lambda: datetime(2026, 1, 2, 8, 0, tzinfo=BEIJING)
    report = await m.Check()
    assert report.action == "check"
    assert f.state().current["codex"].version == "1.0.0"
    assert f.installs["codex"] == 1


async def test_loop_waits_for_timer_and_stop_is_concurrent_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    at = scheduled_at(f.manager.Root, f.manager.Now())
    clock_calls = 0
    factory_calls = 0
    waiting = asyncio.Event()

    def now() -> datetime:
        nonlocal clock_calls
        clock_calls += 1
        if clock_calls == 2:
            waiting.set()
        return at - timedelta(hours=1)

    def factory():
        nonlocal factory_calls
        factory_calls += 1
        return f.manager

    f.manager.Now = now
    stop = start(factory)
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2.0)
        stops = [asyncio.create_task(stop()) for _ in range(4)]
        await asyncio.wait_for(asyncio.gather(*stops), timeout=1.0)
        await stop()
    finally:
        await stop()
    assert clock_calls == 2
    assert factory_calls == 1
    assert len(f.installs) == 0
    assert f.state().last_check == datetime(1, 1, 1, tzinfo=UTC)


async def test_loop_startup_crossing_window_does_not_skip_today(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    at = scheduled_at(f.manager.Root, f.manager.Now())
    calls = 0

    def now() -> datetime:
        nonlocal calls
        calls += 1
        if calls == 1:
            return at - timedelta(microseconds=1)
        return at + timedelta(microseconds=1)

    f.manager.Now = now
    stop = start(lambda: f.manager)
    try:
        await wait_until(lambda: len(f.state().current) == len(provider_names()))
        await stop()
    finally:
        await stop()
    assert f.state().last_check == at + timedelta(microseconds=1)
    assert len(f.installs) == len(provider_names())


async def test_loop_timer_starts_next_check(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    at = scheduled_at(f.manager.Root, f.manager.Now())
    started = time.monotonic()
    f.manager.Now = lambda: at - timedelta(milliseconds=50) + timedelta(seconds=time.monotonic() - started)
    stop = start(lambda: f.manager)
    try:
        await wait_until(lambda: len(f.state().current) == len(provider_names()))
        await stop()
    finally:
        await stop()
    state = f.state()
    assert not state.last_check < at
    assert len(f.installs) == len(provider_names())


async def test_loop_startup_check_uses_fixture_and_ignores_legacy_config(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    write_test_file(os.path.join(f.manager.Root, "config.json"), '{"enabled":false}')
    stop = start(lambda: f.manager)
    try:
        await wait_until(lambda: len(f.state().current) == len(provider_names()))
        await stop()
    finally:
        await stop()
    assert len(f.installs) == len(provider_names())


async def test_stop_joins_canceled_command(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    entered = asyncio.Event()
    canceled = asyncio.Event()
    release = asyncio.Event()

    async def run(ctx, name, args, dir_path, env):
        del ctx, name, args, dir_path, env
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            canceled.set()
            await release.wait()
            raise
        return b""

    f.manager.RunCommand = run
    stop = start(lambda: f.manager)
    try:
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        stop_task = asyncio.create_task(stop())
        await asyncio.wait_for(canceled.wait(), timeout=5.0)
        assert not stop_task.done()
        release.set()
        await asyncio.wait_for(stop_task, timeout=5.0)
        await stop()
    finally:
        release.set()
        await stop()
    async with asyncio.timeout(1.0):
        await WithUpdateLock(f.manager.Root, lambda: None)
    assert f.state().last_check != datetime(1, 1, 1, tzinfo=UTC)
    report = await f.manager.Check()
    assert report.action == ""


# Keep the fixture class import used for type-aware helper exports in this module.
_ = UpdaterFixture