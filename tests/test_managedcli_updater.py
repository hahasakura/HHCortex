"""Managed CLI updater, release-gate and staging tests."""

from __future__ import annotations

import asyncio
import copy
import os
from datetime import UTC, datetime, timedelta

import pytest
from test_managedcli_helpers import failing_client, new_updater_fixture

from hhcortex.managedcli import (
    OBSERVATION_WINDOW,
    Installation,
    ManagedCLIError,
    ManagedJSONError,
    Manager,
    Release,
    Report,
    State,
    WithUpdateLock,
    provider_names,
)
from hhcortex.managedcli.coordinator import BeginClaim


async def test_update_pins_rollback_and_idempotence(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    await f.pin("empty")
    for result in (await f.update(False)).results:
        assert result.status == "updated"
        assert result.validation == "version-and-required-arguments"
    first = await f.pin("run1")
    for result in (await f.update(False)).results:
        assert result.status == "unchanged"
        assert f.installs[result.provider] == 1
    f.set_version("2.0.0")
    await f.update(False)
    second = await f.pin("run2")
    await f.manager.Rollback("codex")
    state = f.state()
    assert state.current["codex"] == first["codex"]
    assert state.rejected["codex"] == "2.0.0"
    for key, want in {"run1": first, "run2": second, "empty": {}}.items():
        assert await f.pin(key) == want
        for installation in want.values():
            assert os.path.exists(installation.binary)
    await f.update(False)
    assert f.state().current["codex"].version == "1.0.0"
    f.set_version("3.0.0")
    await f.update(False)
    assert f.state().current["codex"].version == "3.0.0"
    assert os.path.exists(os.path.join(f.manager.Root, "last-report.json"))


async def test_npm_waits_past_rollback_when_registry_tag_retreats(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)

    async def update(version: str, status: str) -> None:
        f.set_version(version)
        report = await f.manager.UpdateProvider("pi")
        assert len(report.results) == 1
        assert report.results[0].to == version
        assert report.results[0].status == status

    await update("1.0.0", "updated")
    await update("3.0.0", "updated")
    await f.manager.Rollback("pi")

    await update("2.0.0", "skipped")
    await update("3.0.0", "skipped")
    state = f.state()
    assert state.current["pi"].version == "1.0.0"
    assert state.rejected["pi"] == "3.0.0"
    await update("4.0.0", "updated")
    assert f.state().rejected.get("pi", "") == ""


@pytest.mark.parametrize(
    "mode",
    ["help", "integrity-before-hook", "integrity-after-hook", "offline", "maintenance"],
)
async def test_update_failures_and_candidate_reuse(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    await f.update(False)
    f.set_version("2.0.0")
    lease = None
    if mode == "help":
        f.fail_help = "codex"
    elif mode == "integrity-before-hook":
        f.bad_integrity = True
    elif mode == "integrity-after-hook":
        f.tamper_lock = True
    elif mode == "offline":
        f.manager.Client = failing_client()
    elif mode == "maintenance":
        lease = await BeginClaim(f.manager.Root)

    try:
        limit = 2.0 if mode == "maintenance" else 10.0
        with pytest.raises((ManagedCLIError, TimeoutError)):
            async with asyncio.timeout(limit):
                await f.manager.Update()
        state = f.state()
        assert state.current["codex"].version == "1.0.0"
        if mode == "help":
            assert state.current["codebuddy"].version == "2.0.0"
            await f.update(True)
            f.fail_help = ""
        if mode in ("maintenance", "help"):
            if lease is not None:
                lease.close()
            await f.update(False)
            assert f.installs["codex"] == 2
            assert f.state().candidates["codex"].version == "2.0.0"
        if mode == "integrity-before-hook":
            assert f.rebuild_calls == 7
    finally:
        if lease is not None:
            lease.close()


async def test_activation_cancellation_before_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    await f.update(False)

    def cancel_now() -> datetime:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        return datetime.now(UTC)

    f.manager.Now = cancel_now
    state = State(current={})
    with pytest.raises(asyncio.CancelledError):
        await WithUpdateLock(f.manager.Root, lambda: f.manager.activate(state))
    assert len(f.state().current) == len(provider_names())


async def test_observation_and_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    f.set_version("2.0.0")
    await f.update(False)
    for version, age, want_error in [
        ("3.0.0", timedelta(hours=1), False),
        ("3.0.0-beta.1", timedelta(hours=48), True),
        ("1.0.0", timedelta(hours=48), False),
    ]:
        f.set_version(version)
        f.published = f.manager.Now() - age
        await f.update(want_error)
        assert f.state().current["codex"].version == "2.0.0"


async def test_missing_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    for provider in ("codex", "shell"):
        with pytest.raises(ManagedCLIError):
            await f.manager.Rollback(provider)


async def test_updater_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in [
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CODEBUDDY_API_KEY",
        "AGENTFLOW_WORKER_CONTROL_TOKEN",
        "AGENTFLOW_PLATFORM_MCP_TOKEN",
        "AGENTFLOW_API_KEY",
        "AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN",
        "NODE_OPTIONS",
        "NPM_TOKEN",
        "NPM_CONFIG_REGISTRY",
        "npm_config_registry",
        "NPM_CONFIG_USERCONFIG",
        "NPM_CONFIG_GLOBALCONFIG",
        "AGENTFLOW_MANAGED_CLI_CONFIG",
    ]:
        monkeypatch.setenv(key, "not-for-updater")
    f = new_updater_fixture(monkeypatch)
    await f.update(False)
    for env in f.environments:
        joined = "\n".join(env)
        assert "not-for-updater" not in joined
        for required in [
            "HOME=" + os.path.join(f.manager.Root, "updater-home"),
            "DISABLE_AUTOUPDATER=1",
            "DISABLE_UPDATES=1",
            "OPENCODE_DISABLE_AUTOUPDATE=1",
            "KIMI_CODE_NO_AUTO_UPDATE=1",
        ]:
            assert required in joined


async def test_update_provider_only_changes_requested_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    f = new_updater_fixture(monkeypatch)
    await f.update(False)
    f.set_version("2.0.0")
    report = await f.manager.UpdateProvider("codex")
    assert len(report.results) == 1
    assert report.results[0].provider == "codex"
    assert report.results[0].status == "updated"
    state = f.state()
    assert state.current["codex"].version == "2.0.0"
    assert state.current["claude-code"].version == "1.0.0"
    assert state.current["codebuddy"].version == "1.0.0"


async def test_release_gate() -> None:
    now = datetime(2026, 11, 13, 2, 0, tzinfo=UTC)
    manager = Manager(now=lambda: now)
    old = now - 2 * OBSERVATION_WINDOW
    state = State(rejected={"codex": "3.0.0"})
    cases = [
        ("same version", "codex", "2.0.0", "2.0.0", old, "unchanged", ""),
        ("downgrade", "codex", "2.0.0", "1.9.0", old, "skipped", "automatic downgrade refused"),
        (
            "rolled back",
            "codex",
            "2.0.0",
            "3.0.0",
            old,
            "skipped",
            "this release was rolled back; waiting for a newer release",
        ),
        (
            "intermediate release after rollback",
            "codex",
            "2.0.0",
            "2.1.0",
            old,
            "skipped",
            "waiting for a release newer than the rolled-back version",
        ),
        ("rejected only for its provider", "claude-code", "2.0.0", "3.0.0", old, "", ""),
        (
            "observation window",
            "codex",
            "2.0.0",
            "3.1.0",
            now - timedelta(hours=1),
            "skipped",
            "release is still in the observation window",
        ),
        ("eligible upgrade", "codex", "2.0.0", "3.1.0", old, "", ""),
        ("first install", "claude-code", "", "2.1.0", old, "", ""),
        (
            "first install in observation window",
            "claude-code",
            "",
            "2.1.0",
            now,
            "skipped",
            "release is still in the observation window",
        ),
    ]
    for _name, provider, from_version, version, published, want_status, want_message in cases:
        status, message = manager.release_gate(
            state,
            provider,
            from_version,
            Release(version=version, published=published),
        )
        assert (status, message) == (want_status, want_message)


async def stage_fixture(monkeypatch: pytest.MonkeyPatch):
    f = new_updater_fixture(monkeypatch)
    await f.update(False)
    f.set_version("2.0.0")
    await f.manager.prepare_tools()
    candidate = await f.manager.candidate("codex")
    return f, candidate


async def test_stage_candidate_installs_caches_and_reuses(monkeypatch: pytest.MonkeyPatch) -> None:
    f, candidate = await stage_fixture(monkeypatch)
    state = f.state()
    installed = await f.manager.stage_candidate(state, "codex", candidate)
    assert installed.version == "2.0.0"
    assert f.installs["codex"] == 2
    assert state.candidates["codex"] == installed
    assert f.state().candidates["codex"] == installed
    again = await f.manager.stage_candidate(state, "codex", candidate)
    assert again == installed
    assert f.installs["codex"] == 2
    changed = copy.deepcopy(candidate)
    changed.dist.integrity = "sha512-other"
    with pytest.raises(ManagedCLIError):
        await f.manager.stage_candidate(state, "codex", changed)
    assert f.installs["codex"] == 3


async def test_stage_candidate_save_failure_stops_before_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    f, candidate = await stage_fixture(monkeypatch)
    state = f.state()
    state_path = os.path.join(f.manager.Root, "state.json")
    os.remove(state_path)
    os.mkdir(state_path, 0o700)
    probes = len(f.environments)
    with pytest.raises(ManagedJSONError):
        await f.manager.stage_candidate(state, "codex", candidate)
    assert f.installs["codex"] == 2
    assert len(f.environments) - probes == 2
    assert Installation() == Installation()


async def test_stage_candidate_validation_failure_keeps_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    f, candidate = await stage_fixture(monkeypatch)
    f.fail_help = "codex"
    state = f.state()
    with pytest.raises(ManagedCLIError):
        await f.manager.stage_candidate(state, "codex", candidate)
    cached = f.state().candidates["codex"]
    assert cached.version == "2.0.0"
    assert f.state().current["codex"].version == "1.0.0"


def test_report_defaults_match_go_zero_time() -> None:
    report = Report()
    assert report.action == ""
    assert report.to_dict()["startedAt"] == "0001-01-01T00:00:00Z"