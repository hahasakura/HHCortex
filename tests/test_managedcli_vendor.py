"""Managed CLI vendor release tests."""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime, timedelta

import pytest
from test_managedcli_helpers import new_updater_fixture

from hhcortex.managedcli import ManagedCLIError, Release, new_manager, newer_release


def test_cursor_prevents_same_day_downgrades() -> None:
    now = datetime.now(UTC)
    version = "2026.11.19-0123456"
    older = Release(version="2026.11.19-abcdef0", published=now - timedelta(hours=1))
    assert not newer_release("cursor", older, version, now)


async def test_cursor_refuses_ambiguous_same_day_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    first, second = "2025.12.15-abcdef0", "2025.12.15-0123456"
    f.versions["cursor"] = first
    await f.manager.UpdateProvider("cursor")
    f.versions["cursor"] = second
    report = await f.manager.UpdateProvider("cursor")
    assert len(report.results) == 1
    assert report.results[0].status == "skipped"
    assert f.state().current["cursor"].version == first


async def test_vendor_rollback_without_node(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    f.manager.node_binary = ""
    f.manager.npm_binary = ""
    monkeypatch.setenv("PATH", tempfile.mkdtemp(prefix="managedcli-empty-path-"))
    await f.manager.UpdateProvider("cursor")
    first = f.state().current["cursor"]
    f.set_version("2.0.0")
    await f.manager.UpdateProvider("cursor")
    report = await f.manager.Rollback("cursor")
    assert len(report.results) == 1
    assert report.results[0].status == "rolled-back"
    assert f.state().current["cursor"].binary == first.binary


@pytest.mark.parametrize("provider", ["cursor", "agy"])
async def test_vendor_observations_survive_daily_channel_changes(
    provider: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = new_updater_fixture(monkeypatch)
    now_box = [f.manager.Now()]
    f.manager.Now = lambda: now_box[0]

    def fresh(version: str) -> None:
        f.set_version(version)
        f.published = now_box[0] - timedelta(minutes=1)

    async def check(manager, status: str, version: str) -> None:
        report = await manager.UpdateProvider(provider)
        assert len(report.results) == 1
        assert report.results[0].status == status
        assert report.results[0].to == version

    fresh("1.0.0")
    first = f.versions[provider]
    await check(f.manager, "skipped", first)

    restarted = new_manager(f.manager.Root)
    restarted.Client = f.manager.Client
    restarted.RunCommand = f.manager.RunCommand
    restarted.Now = f.manager.Now
    now_box[0] = now_box[0] + timedelta(hours=23, minutes=50)
    fresh("2.0.0")
    await check(restarted, "skipped", f.versions[provider])

    now_box[0] = now_box[0] + timedelta(hours=23, minutes=55)
    fresh("3.0.0")
    third = f.versions[provider]
    await check(restarted, "updated", first)

    now_box[0] = now_box[0] + timedelta(hours=24)
    fresh("4.0.0")
    await check(restarted, "updated", third)


async def test_vendor_observation_retained_after_failed_install_and_channel_retreat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = new_updater_fixture(monkeypatch)
    now_box = [f.manager.Now()]
    f.manager.Now = lambda: now_box[0]

    async def update(version: str):
        f.set_version(version)
        f.published = now_box[0] - timedelta(minutes=1)
        return await f.manager.UpdateProvider("agy")

    await update("1.1.0")
    now_box[0] = now_box[0] + timedelta(hours=1)
    await update("1.3.0")
    now_box[0] = now_box[0] + timedelta(hours=25)
    f.missing_vendor_version = "1.3.0"
    with pytest.raises(ManagedCLIError) as caught:
        await update("1.4.0")
    report = caught.value.report
    assert report is not None
    assert len(report.results) == 1
    assert report.results[0].to == "1.3.0"
    report = await update("1.2.0")
    assert len(report.results) == 1
    assert report.results[0].to == "1.1.0"
    assert report.results[0].status == "updated"


@pytest.mark.parametrize("provider", ["cursor", "agy"])
async def test_vendor_waits_for_newer_release_after_rollback(
    provider: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = new_updater_fixture(monkeypatch)
    now_box = [f.manager.Now()]
    f.manager.Now = lambda: now_box[0]

    async def update(version: str, age: timedelta, status: str) -> None:
        f.set_version(version)
        f.published = now_box[0] - age
        report = await f.manager.UpdateProvider(provider)
        assert len(report.results) == 1
        assert report.results[0].to == f.versions[provider]
        assert report.results[0].status == status

    await update("1.0.0", timedelta(hours=48), "updated")
    first = f.versions[provider]
    await update("2.0.0", timedelta(minutes=1), "skipped")
    now_box[0] = now_box[0] + timedelta(hours=48)
    await update("3.0.0", timedelta(hours=25), "updated")
    rejected = f.versions[provider]
    await f.manager.Rollback(provider)

    await update("4.0.0", timedelta(minutes=1), "skipped")
    await update("3.0.0", timedelta(hours=25), "skipped")
    state = f.state()
    assert state.current[provider].version == first
    assert state.rejected[provider] == rejected
    now_box[0] = now_box[0] + timedelta(hours=48)
    await update("4.0.0", timedelta(hours=48), "updated")
    assert f.state().rejected.get(provider, "") == ""


# Keep os imported for parity helpers on platforms where PATH handling differs.
_ = os