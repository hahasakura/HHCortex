"""Managed CLI coordinator lock tests."""

from __future__ import annotations

import asyncio
import os
import tempfile

import pytest
from test_managedcli_helpers import read_file_bytes, write_test_file

from hhcortex.managedcli import (
    MAINTENANCE_INTENT_LOCK_NAME,
    USAGE_LOCK_NAME,
    BeginClaim,
    ManagedCLIError,
    WithMaintenance,
    WithUpdateLock,
    lock,
    open_coordinator_lock,
    try_coordinator_lock,
)


async def _claim_and_close(root: str) -> None:
    lease = await BeginClaim(root)
    try:
        lease.close()
    finally:
        if lease is not None and lease.usage is not None:
            lease.close()


async def test_lock_cancellation_and_permanent_files() -> None:
    async def bypass_usage(root: str) -> None:
        def panic() -> None:
            raise RuntimeError("bypassed usage")

        await WithMaintenance(root, panic)

    async def bypass_updater(root: str) -> None:
        def panic() -> None:
            raise RuntimeError("bypassed updater")

        await WithUpdateLock(root, panic)

    cases = [
        (USAGE_LOCK_NAME, True, _claim_and_close),
        (USAGE_LOCK_NAME, False, bypass_usage),
        ("updater.lock", True, bypass_updater),
    ]
    for name, exclusive, wait in cases:
        root = tempfile.mkdtemp(prefix="managedcli-coord-")
        held = await lock(root, name, exclusive)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1):
                await wait(root)
        intent = await lock(root, MAINTENANCE_INTENT_LOCK_NAME, True)
        intent.close()
        before = held.stat()
        held.close()
        after = os.stat(os.path.join(root, name))
        assert os.path.samestat(before, after)


async def test_callbacks_release_and_updater_does_not_block_claims() -> None:
    root = tempfile.mkdtemp(prefix="managedcli-callbacks-")
    want = RuntimeError("callback failed")

    async def callback() -> None:
        await _claim_and_close(root)

        async def maintenance() -> None:
            raise want

        await WithMaintenance(root, maintenance)

    async with asyncio.timeout(5):
        with pytest.raises(RuntimeError) as caught:
            await WithUpdateLock(root, callback)
        assert caught.value is want

        def panic() -> None:
            raise RuntimeError("test")

        with pytest.raises(RuntimeError, match="test"):
            await WithMaintenance(root, panic)
        await _claim_and_close(root)
        await WithUpdateLock(root, lambda: None)


async def test_reject_non_regular_locks() -> None:
    for name in (MAINTENANCE_INTENT_LOCK_NAME, USAGE_LOCK_NAME, "updater.lock"):
        root = tempfile.mkdtemp(prefix="managedcli-lockdir-")
        target = os.path.join(tempfile.mkdtemp(prefix="managedcli-locktarget-"), "target")
        write_test_file(target, "untouched")
        os.mkdir(os.path.join(root, name), 0o700)
        with pytest.raises(ManagedCLIError):
            handle = await lock(root, name, True)
            handle.close()
        assert read_file_bytes(target) == b"untouched"

    for name in (MAINTENANCE_INTENT_LOCK_NAME, USAGE_LOCK_NAME, "updater.lock"):
        root = tempfile.mkdtemp(prefix="managedcli-locklink-")
        target = os.path.join(tempfile.mkdtemp(prefix="managedcli-locktarget-"), "target")
        write_test_file(target, "untouched")
        try:
            os.symlink(target, os.path.join(root, name))
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"documented platform skip: symlink creation unavailable: {exc}")
        with pytest.raises(ManagedCLIError):
            handle = await lock(root, name, True)
            handle.close()
        assert read_file_bytes(target) == b"untouched"


async def wait_for_maintenance_intent(root: str, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        intent = open_coordinator_lock(root, MAINTENANCE_INTENT_LOCK_NAME)
        try:
            locked = try_coordinator_lock(intent, False)
        finally:
            intent.close()
        if not locked:
            return
        if loop.time() >= deadline:
            pytest.fail("maintenance intent was not held")
        await asyncio.sleep(0.01)


async def test_long_poll_readers_cannot_starve_maintenance() -> None:
    root = tempfile.mkdtemp(prefix="managedcli-longpoll-")
    ready = [asyncio.Event() for _ in range(4)]

    async def reader(index: int, first_ready: asyncio.Event) -> None:
        first = True
        try:
            while True:
                lease = await BeginClaim(root)
                try:
                    if first:
                        first_ready.set()
                        first = False
                    await asyncio.sleep((80 + index * 13) / 1000)
                finally:
                    lease.close()
        except asyncio.CancelledError:
            return

    tasks = [asyncio.create_task(reader(index, ready[index])) for index in range(4)]
    try:
        async with asyncio.timeout(5):
            for event in ready:
                await event.wait()
        async with asyncio.timeout(2):
            await WithMaintenance(root, lambda: None)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)