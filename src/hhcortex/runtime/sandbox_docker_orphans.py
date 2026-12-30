"""Reclaiming orphaned processes in Docker sandbox containers."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from typing import Any

from .container_command import resolve_container_argv
from .managed_files import go_quote

DOCKER_PROCESS_LISTING = """printf 'self %s\\n' "$$"
for d in /proc/[0-9]*; do
  set -f
  IFS= read -r s 2>/dev/null < "$d/stat" || continue
  s=${s##*) }
  set -- $s
  printf '%s %s %s\\n' "${d#/proc/}" "$2" "${20}"
done"""

dockerProcessListing = DOCKER_PROCESS_LISTING


def docker_object_gone(output: str, err: BaseException | None) -> bool:
    if err is None:
        return False
    msg = (output + "\n" + str(err)).lower()
    return (
        "no such object" in msg
        or "no such container" in msg
        or "container not found" in msg
    )


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            return True
    elif bool(cancelled):
        return True
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            if is_set():
                return True
        except Exception:
            return True
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            return check() is not None
        except Exception:
            return True
    return False


def _ctx_reason(ctx: Any) -> BaseException:
    if ctx is not None:
        check = getattr(ctx, "check", None)
        if callable(check):
            try:
                result = check()
                if isinstance(result, BaseException):
                    return result
            except Exception:
                pass
    return RuntimeError("context canceled")


def _resolve_docker_executable(argv: list[str]) -> list[str]:
    return resolve_container_argv(argv)


async def _run_combined(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    if _ctx_cancelled(ctx):
        return b"", _ctx_reason(ctx)
    try:
        proc = await asyncio.create_subprocess_exec(
            *_resolve_docker_executable(args),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as exc:
        return b"", exc
    communicate = asyncio.create_task(proc.communicate())
    try:
        while True:
            done, _ = await asyncio.wait({communicate}, timeout=0.05)
            if communicate in done:
                out, _ = communicate.result()
                break
            if _ctx_cancelled(ctx):
                try:
                    proc.kill()
                except OSError:
                    pass
                await proc.wait()
                return b"", _ctx_reason(ctx)
    finally:
        if not communicate.done():
            communicate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await communicate
    if proc.returncode != 0:
        return out or b"", RuntimeError(f"exit status {proc.returncode}")
    return out or b"", None


async def _run_output(ctx: Any, args: list[str]) -> tuple[bytes, BaseException | None]:
    """Run a process and capture stdout only."""
    if _ctx_cancelled(ctx):
        return b"", _ctx_reason(ctx)
    try:
        proc = await asyncio.create_subprocess_exec(
            *_resolve_docker_executable(args),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return b"", exc
    communicate = asyncio.create_task(proc.communicate())
    try:
        while True:
            done, _ = await asyncio.wait({communicate}, timeout=0.05)
            if communicate in done:
                out, _err = communicate.result()
                break
            if _ctx_cancelled(ctx):
                try:
                    proc.kill()
                except OSError:
                    pass
                await proc.wait()
                return b"", _ctx_reason(ctx)
    finally:
        if not communicate.done():
            communicate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await communicate
    if proc.returncode != 0:
        return out or b"", RuntimeError(f"exit status {proc.returncode}")
    return out or b"", None


def count_leftover_processes(listing: str) -> tuple[int, BaseException | None]:
    processes: dict[int, tuple[int, int]] = {}
    self_pid = 0
    for line in (listing or "").split("\n"):
        fields = line.split()
        if not fields:
            continue
        if fields[0] == "self" and len(fields) == 2:
            try:
                self_pid = int(fields[1], 10)
            except ValueError:
                return 0, RuntimeError(f"parse container process listing: {go_quote(line)}")
            continue
        if len(fields) != 3:
            return 0, RuntimeError(f"parse container process listing: {go_quote(line)}")
        try:
            pid = int(fields[0], 10)
            ppid = int(fields[1], 10)
            start = int(fields[2], 10)
        except ValueError:
            return 0, RuntimeError(f"parse container process listing: {go_quote(line)}")
        if start < 0:
            return 0, RuntimeError(f"parse container process listing: {go_quote(line)}")
        processes[pid] = (ppid, start)
    if self_pid == 0:
        return 0, RuntimeError("container process listing has no listing shell")
    if 1 not in processes:
        return 0, RuntimeError("container process listing has no PID 1")
    children: dict[int, list[int]] = {}
    for pid, (ppid, _start) in processes.items():
        children.setdefault(ppid, []).append(pid)

    def subtree(root: int, into: set[int]) -> None:
        stack = [root]
        while stack:
            pid = stack.pop()
            if pid in into:
                continue
            into.add(pid)
            stack.extend(children.get(pid, []))

    ignored: set[int] = set()
    subtree(self_pid, ignored)
    ignored.add(1)
    keep_alive = 0
    for pid in children.get(1, []):
        if pid in ignored:
            continue
        if (
            keep_alive == 0
            or processes[pid][1] < processes[keep_alive][1]
            or (processes[pid][1] == processes[keep_alive][1] and pid < keep_alive)
        ):
            keep_alive = pid
    if keep_alive != 0:
        subtree(keep_alive, ignored)
    leftovers = 0
    for pid in processes:
        if pid not in ignored:
            leftovers += 1
    return leftovers, None


countLeftoverProcesses = count_leftover_processes


def unwrap_sandbox(sandbox: Any) -> Any:
    current = sandbox
    for _ in range(16):
        if current is None:
            return None
        method = getattr(current, "unwrap", None)
        if not callable(method):
            return current
        nxt = method()
        if nxt is None or nxt is current:
            return current
        current = nxt
    return current


def _is_docker_sandbox(sandbox: Any) -> bool:
    if sandbox is None:
        return False
    name = type(sandbox).__name__.lower()
    if "dockersandbox" in name:
        return True
    driver = getattr(sandbox, "driver", None)
    if callable(driver):
        try:
            return str(driver() or "").strip().lower() == "docker"
        except Exception:
            return False
    return False


async def reclaim_orphaned_workload(ctx: Any, sandbox: Any) -> tuple[int, BaseException | None]:
    s = unwrap_sandbox(sandbox)
    if not _is_docker_sandbox(s):
        return 0, None
    from .container_command import container_available

    if shutil.which("docker") is None and not container_available():
        try:
            from . import sandbox_docker

            if not sandbox_docker.docker_available():
                return 0, None
        except Exception:
            return 0, None
    return await _reclaim_orphaned_workload(ctx, s)


ReclaimOrphanedWorkload = reclaim_orphaned_workload


async def _reclaim_orphaned_workload(ctx: Any, s: Any) -> tuple[int, BaseException | None]:
    lock = getattr(s, "mu", None)
    if lock is not None and hasattr(lock, "acquire"):
        lock.acquire()
    try:
        if bool(getattr(s, "started", False)):
            return 0, None
        name = getattr(s, "name", "")
        out_b, err = await _run_combined(
            ctx,
            ["docker", "inspect", "--type", "container", "--format", "{{.State.Running}}", name],
        )
        out = out_b.decode("utf-8", errors="replace")
        if docker_object_gone(out, err):
            return 0, None
        if err is not None:
            return 0, RuntimeError(f"inspect Docker sandbox state: {err}: {out.strip()}")
        if out.strip() != "true":
            return 0, None
        leftovers = -1
        listing_b, listing_err = await _run_output(
            ctx,
            ["docker", "exec", "--workdir", "/", name, "sh", "-c", DOCKER_PROCESS_LISTING],
        )
        parse_err: BaseException | None = None
        if listing_err is None:
            leftovers, parse_err = count_leftover_processes(listing_b.decode("utf-8", errors="replace"))
        if listing_err is None and parse_err is None and leftovers == 0:
            return 0, None
        if _ctx_cancelled(ctx):
            return 0, _ctx_reason(ctx)
        if listing_err is not None or parse_err is not None:
            leftovers = -1
        stop_b, stop_err = await _run_combined(ctx, ["docker", "stop", "-t", "0", name])
        stop_out = stop_b.decode("utf-8", errors="replace")
        if stop_err is not None and not docker_object_gone(stop_out, stop_err):
            return leftovers, RuntimeError(
                f"停止仍有遗留进程的 Docker 沙箱 {name} 失败: {stop_err}: {stop_out.strip()}"
            )
        return leftovers, None
    finally:
        if lock is not None and hasattr(lock, "release"):
            lock.release()


__all__ = [
    "DOCKER_PROCESS_LISTING",
    "ReclaimOrphanedWorkload",
    "countLeftoverProcesses",
    "count_leftover_processes",
    "dockerProcessListing",
    "docker_object_gone",
    "reclaim_orphaned_workload",
    "unwrap_sandbox",
]
