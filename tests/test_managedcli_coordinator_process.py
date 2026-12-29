"""Cross-process managed CLI coordinator tests."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import tempfile

import pytest
from test_managedcli_coordinator import _claim_and_close, wait_for_maintenance_intent
from test_managedcli_helpers import read_file_bytes

from hhcortex.managedcli import (
    PROVIDER_ALLOWLIST_ENV,
    ZERO_TIME,
    WithMaintenance,
    read_state,
)

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="documented platform skip: Go coordinator_process_test.go is linux||darwin only",
)

_CHILD_SCRIPT = r"""
import asyncio
import os
import sys
from datetime import datetime

import httpx

from hhcortex.managedcli import BEIJING, BeginClaim, NewManager, WithMaintenance

mode = os.environ.get("MANAGED_TEST_MODE", "")
root = os.environ.get("MANAGED_TEST_ROOT", "")


async def main():
    async with asyncio.timeout(10):
        if mode == "claim":
            lease = await BeginClaim(root)
            try:
                print("ready", flush=True)
                await asyncio.to_thread(sys.stdin.readline)
            finally:
                lease.close()
        elif mode == "maintenance":
            async def callback():
                print("ready", flush=True)
                await asyncio.to_thread(sys.stdin.readline)

            await WithMaintenance(root, callback)
        elif mode in ("check", "crash-check"):
            manager = NewManager(root)
            manager.Now = lambda: datetime(2026, 1, 1, 8, 0, tzinfo=BEIJING)

            def handler(request):
                with open(os.path.join(root, "attempts"), "a", encoding="utf-8") as handle:
                    handle.write("attempt\n")
                if mode == "crash-check":
                    print("ready", flush=True)
                    sys.stdin.readline()
                raise httpx.ConnectError("offline", request=request)

            manager.Client = httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                follow_redirects=False,
            )
            try:
                await manager.Check()
            except Exception:
                pass


asyncio.run(main())
"""


class ManagedProcessChild:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.lines: asyncio.Queue[str] = asyncio.Queue()
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        assert self.proc.stdout is not None
        while True:
            raw = await self.proc.stdout.readline()
            if not raw:
                return
            await self.lines.put(raw.decode("utf-8", errors="replace").strip())

    async def ready(self) -> None:
        line = await asyncio.wait_for(self.lines.get(), timeout=5)
        assert line == "ready"

    async def kill(self) -> None:
        self.proc.kill()
        await self.proc.wait()

    async def close(self) -> None:
        if self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
        if self.proc.stdin is not None:
            with contextlib.suppress(Exception):
                self.proc.stdin.close()
        self._reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._reader


async def start_child(root: str, mode: str) -> ManagedProcessChild:
    env = os.environ.copy()
    env["MANAGED_TEST_ROOT"] = root
    env["MANAGED_TEST_MODE"] = mode
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _CHILD_SCRIPT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env=env,
    )
    return ManagedProcessChild(proc)


async def test_cross_process_drain_and_crash_recovery() -> None:
    for crash_writer_first in (False, True):
        root = tempfile.mkdtemp(prefix="managedcli-drain-")
        reader = await start_child(root, "claim")
        writer: ManagedProcessChild | None = None
        try:
            await reader.ready()
            writer = await start_child(root, "maintenance")
            await wait_for_maintenance_intent(root)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.15):
                    await _claim_and_close(root)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(writer.lines.get(), timeout=0.05)
            if crash_writer_first:
                await writer.kill()
                await _claim_and_close(root)
                await reader.kill()
            else:
                await reader.kill()
                await writer.ready()
                await writer.kill()
            async with asyncio.timeout(2):
                await WithMaintenance(root, lambda: None)
        finally:
            if writer is not None:
                await writer.close()
            await reader.close()


async def test_daily_claim_across_processes_and_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PROVIDER_ALLOWLIST_ENV, "")
    monkeypatch.delenv("AGENTFLOW_SKIP_CODEBUDDY_INSTALL", raising=False)
    for crash in (False, True):
        root = tempfile.mkdtemp(prefix="managedcli-daily-claim-")
        if crash:
            child = await start_child(root, "crash-check")
            try:
                await child.ready()
                state = read_state(root)
                assert state.last_check != ZERO_TIME
                await child.kill()
            finally:
                await child.close()
        children = [await start_child(root, "check") for _ in range(4)]
        try:
            for child in children:
                await asyncio.wait_for(child.proc.wait(), timeout=10)
        finally:
            for child in children:
                await child.close()
        data = read_file_bytes(os.path.join(root, "attempts")).decode("utf-8")
        want = "attempt\n" if crash else "attempt\n" * 3
        assert data == want