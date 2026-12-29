"""Async child-command execution with private file capture.

On platforms other than Linux and macOS managed CLI updates are refused; lock coordination still has a working fallback so tests can run on Windows.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import signal
import sys
import tempfile
from typing import Any

from .errors import CommandError, ManagedCLIError

COMMAND_OUTPUT_LIMIT = 1 << 20
SUPPORTED_PLATFORM_ERROR = "managed CLI updates are supported only on Linux and macOS"


def supported_platform() -> bool:
    return sys.platform.startswith(("linux", "darwin"))


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


def _env_dict(env: list[str] | None) -> dict[str, str] | None:
    if env is None:
        return None
    result: dict[str, str] = {}
    for entry in env:
        if "=" in entry:
            key, value = entry.split("=", 1)
        else:
            key, value = entry, ""
        result[key] = value
    return result


def _describe_returncode(returncode: int) -> str:
    if returncode >= 0:
        return f"exit status {returncode}"
    signum = -returncode
    try:
        name = signal.Signals(signum).name.lower().replace("sig", "", 1)
    except ValueError:
        name = str(signum)
    return f"signal: {name}"


async def execute_command(
    ctx: Any,
    name: str,
    args: list[str],
    dir: str,
    env: list[str] | None,
) -> bytes:
    """Run an argv without a shell, capturing stdout/stderr in a private file.

    A regular file is used instead of pipes because some native CLIs exit
    before their async pipe writes drain.  Output larger than 1 MiB terminates
    the entire process group.
    """

    del ctx  # cooperative cancellation is delivered through asyncio tasks
    if not supported_platform():
        raise ManagedCLIError(SUPPORTED_PLATFORM_ERROR)

    fd, output_path = tempfile.mkstemp(prefix=".managed-cli-output-", dir=dir)
    handle = os.fdopen(fd, "w+b", buffering=0)
    proc: asyncio.subprocess.Process | None = None
    oversize = False
    monitor: asyncio.Task[None] | None = None
    try:
        var_env = _env_dict(env)
        proc = await asyncio.create_subprocess_exec(
            name,
            *args,
            cwd=dir,
            env=var_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=handle,
            stderr=handle,
            start_new_session=True,
        )

        async def _monitor() -> None:
            nonlocal oversize
            while True:
                await asyncio.sleep(0.01)
                try:
                    size = os.fstat(handle.fileno()).st_size
                except OSError:
                    return
                if size > COMMAND_OUTPUT_LIMIT:
                    oversize = True
                    _kill_process_group(proc)
                    return

        monitor = asyncio.create_task(_monitor())
        try:
            returncode = await proc.wait()
        except asyncio.CancelledError:
            _kill_process_group(proc)
            with contextlib.suppress(Exception):
                await proc.wait()
            raise
        finally:
            if monitor is not None:
                monitor.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await monitor
        try:
            size = os.fstat(handle.fileno()).st_size
        except OSError as exc:
            raise ManagedCLIError(str(exc)) from exc
        if oversize or size > COMMAND_OUTPUT_LIMIT:
            raise ManagedCLIError("CLI validation output exceeds 1 MiB")
        handle.seek(0)
        data = handle.read(COMMAND_OUTPUT_LIMIT + 1)
        if len(data) > COMMAND_OUTPUT_LIMIT:
            raise ManagedCLIError("CLI validation output exceeds 1 MiB")
        if returncode != 0:
            raise CommandError(
                f"command {os.path.basename(name)} failed: {_describe_returncode(returncode)}",
                output=data,
                returncode=returncode,
            )
        return data
    finally:
        if proc is not None and proc.returncode is None:
            _kill_process_group(proc)
            with contextlib.suppress(Exception):
                await proc.wait()
        try:
            handle.close()
        except OSError:
            pass
        try:
            os.unlink(output_path)
        except OSError:
            pass


executeCommand = execute_command


async def invoke_runner(
    runner: Any,
    ctx: Any,
    name: str,
    args: list[str],
    dir: str,
    env: list[str],
) -> bytes:
    """Invoke a Manager.RunCommand callback with flexible signatures.

    Runners normally receive ``(ctx, name, args, dir, env)`` and return bytes
    or await an async result.  For compatibility with test fakes a runner may
    also return ``(bytes, error)``; an exception is raised on error.
    """

    result: Any = runner(ctx, name, args, dir, env)
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, tuple) and len(result) == 2:
        data, err = result
        if err is not None:
            if isinstance(err, BaseException):
                raise err
            raise CommandError(str(err), output=bytes(data or b""))
        return bytes(data) if data is not None else b""
    if result is None:
        return b""
    return bytes(result)


__all__ = [
    "COMMAND_OUTPUT_LIMIT",
    "SUPPORTED_PLATFORM_ERROR",
    "executeCommand",
    "execute_command",
    "invoke_runner",
    "supported_platform",
]