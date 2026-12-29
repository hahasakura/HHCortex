"""Managed CLI command capture tests."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import tempfile
import time

import pytest
from test_managedcli_helpers import new_updater_fixture

from hhcortex.managedcli import (
    COMMAND_OUTPUT_LIMIT,
    PROVIDER_SPECS,
    SUPPORTED_PLATFORM_ERROR,
    ManagedCLIError,
    WithUpdateLock,
    execute_command,
)
from hhcortex.managedcli.command import CommandError, supported_platform

_CAPTURE_SCRIPT = r"""
import os
import sys
import time

mode = sys.argv[1]
size = 32 * 1024
if mode == "oversize":
    size = 2 * (1 << 20)
os.write(1, b"x" * size)
os.write(2, b" --required-tail-flag\n")
if mode == "oversize":
    time.sleep(30)
"""

_DESCENDANT_GROUP_SCRIPT = r"""
import subprocess
import sys

subprocess.run([sys.executable, "-c", sys.argv[1]], check=True)
"""

_DESCENDANT_CHILD_SCRIPT = r"""
import fcntl
import time

lock_file = open("updater.lock", "a+")
fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
with open("child-ready", "wb"):
    pass
time.sleep(30)
"""


async def test_execute_command_rejects_unsupported_platform() -> None:
    if supported_platform():
        pytest.skip("documented platform skip: only asserts the non-Linux/macOS error path")
    directory = tempfile.mkdtemp(prefix="managedcli-unsupported-")
    with pytest.raises(ManagedCLIError) as caught:
        await execute_command(None, sys.executable, ["-c", "pass"], directory, None)
    assert str(caught.value) == SUPPORTED_PLATFORM_ERROR
    assert os.listdir(directory) == []


@pytest.mark.skipif(
    not supported_platform(),
    reason="documented platform skip: Go command_capture_test.go is linux||darwin only",
)
async def test_regular_file_capture_and_oversize_cancellation() -> None:
    assert COMMAND_OUTPUT_LIMIT == 1 << 20
    for mode in ("normal", "oversize"):
        directory = tempfile.mkdtemp(prefix="managedcli-capture-")
        started = time.monotonic()
        async with asyncio.timeout(3):
            if mode == "normal":
                data = await execute_command(
                    None,
                    sys.executable,
                    ["-c", _CAPTURE_SCRIPT, mode],
                    directory,
                    None,
                )
                assert len(data) > 8192
                assert data.endswith(b" --required-tail-flag\n")
            else:
                with pytest.raises(ManagedCLIError) as caught:
                    await execute_command(
                        None,
                        sys.executable,
                        ["-c", _CAPTURE_SCRIPT, mode],
                        directory,
                        None,
                    )
                assert "exceeds 1 MiB" in str(caught.value)
                assert time.monotonic() - started < 2
        assert os.listdir(directory) == []


async def wait_until(ready, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not ready():
        if time.monotonic() >= deadline:
            pytest.fail("condition did not become ready")
        await asyncio.sleep(0.005)


@pytest.mark.skipif(
    not supported_platform(),
    reason="documented platform skip: Go command_capture_test.go is linux||darwin only",
)
async def test_cancellation_kills_real_descendant() -> None:
    directory = tempfile.mkdtemp(prefix="managedcli-descendant-")
    task = asyncio.create_task(
        execute_command(
            None,
            sys.executable,
            ["-c", _DESCENDANT_GROUP_SCRIPT, _DESCENDANT_CHILD_SCRIPT],
            directory,
            None,
        )
    )
    try:
        await wait_until(lambda: os.path.exists(os.path.join(directory, "child-ready")))
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < 3
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
    async with asyncio.timeout(1):
        await WithUpdateLock(directory, lambda: None)


@pytest.mark.parametrize("mode", ["supported", "unknown-flag", "ignores-unknown"])
async def test_claude_hidden_file_argument_requires_positive_and_negative_controls(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = new_updater_fixture(monkeypatch)
    positive_calls = 0

    def run(ctx, name, args, dir_path, env):
        nonlocal positive_calls
        if (os.sep + "claude-code" + os.sep) in name and args:
            if args[0] == "--help":
                flags = " ".join(PROVIDER_SPECS["claude-code"].flags).replace(
                    "--system-prompt-file", ""
                )
                return flags.encode("utf-8")
            if args[0] == "--agentflow-invalid-option-probe":
                if mode == "ignores-unknown":
                    return b"help"
                raise CommandError(
                    "exit status 1",
                    output=b"error: unknown option '--agentflow-invalid-option-probe'\n",
                    returncode=1,
                )
            if args[0] == "--system-prompt-file":
                positive_calls += 1
                assert len(args) == 3
                assert args[2] == "--print"
                assert not os.path.exists(args[1])
                if mode == "unknown-flag":
                    raise CommandError(
                        "exit status 1",
                        output=b"error: unknown option '--system-prompt-file'",
                        returncode=1,
                    )
                raise CommandError(
                    "exit status 1",
                    output=(
                        "Error: System prompt file not found: " + args[1] + "\n"
                    ).encode("utf-8"),
                    returncode=1,
                )
        return f.run(ctx, name, args, dir_path, env)

    f.manager.RunCommand = run
    if mode == "supported":
        await f.manager.Update()
        assert positive_calls == 1
    else:
        with pytest.raises(ManagedCLIError):
            await f.manager.Update()