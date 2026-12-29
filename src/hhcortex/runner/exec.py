"""Process execution, event batching, and stream handling for runner tasks."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import re
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.constants import (
    RunnerTaskCanceled,
    RunnerTaskDesiredCancel,
    RunnerTaskFailed,
    RunnerTaskSuccess,
    RunRecoveryRetryDecision,
)
from hhcortex.domain.models import RunnerTaskEvent, TelemetryEvent
from hhcortex.domain.run_eval import run_recovery_for_error

from .client import Unauthorized, ctx_cancelled, new_cancel_context

log = logging.getLogger(__name__)

EVENT_FLUSH_INTERVAL = 0.5
eventFlushInterval = EVENT_FLUSH_INTERVAL
RESULT_TAIL_BYTES = 32 << 10
resultTailBytes = RESULT_TAIL_BYTES
CANCEL_GRACE = 10.0
cancelGrace = CANCEL_GRACE
LEASE_RENEW_INTERVAL = 30.0
leaseRenewInterval = LEASE_RENEW_INTERVAL
CONTROL_FALLBACK_INTERVAL = 1.0
controlFallbackInterval = CONTROL_FALLBACK_INTERVAL
MAX_STREAM_LINE_BYTES = 1 << 20
maxStreamLineBytes = MAX_STREAM_LINE_BYTES

_DEFAULT_SOP_NODE_STALL_TIMEOUT = 30 * 60.0
_SOP_STALL_ENV = "AGENTFLOW_SOP_NODE_STALL_TIMEOUT"

_DURATION_UNITS = {
    "ns": 1e-9,
    "us": 1e-6,
    "µs": 1e-6,
    "μs": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|μs|ms|s|m|h)")


class MaxTurnsError(Exception):
    """Fallback for runtime.ErrMaxTurns when the runtime module is unavailable."""


try:  # pragma: no cover - runtime.runner may be incomplete
    from hhcortex.runtime.runner import ErrMaxTurns  # type: ignore[import-not-found]
except Exception:
    ErrMaxTurns = MaxTurnsError("executor reached max turns")
errMaxTurns = ErrMaxTurns


def _parse_go_duration(raw: str) -> float | None:
    value = (raw or "").strip()
    if not value:
        return None
    sign = 1.0
    if value[0] in "+-":
        if value[0] == "-":
            sign = -1.0
        value = value[1:]
    if value == "0":
        return 0.0
    total = 0.0
    index = 0
    for match in _DURATION_PART.finditer(value):
        if match.start() != index:
            return None
        total += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
        index = match.end()
    if index != len(value):
        return None
    return sign * total


def format_go_duration(seconds: float) -> str:
    """Format seconds compactly for common values."""
    if seconds == 0:
        return "0s"
    negative = seconds < 0
    remaining = abs(seconds)
    if remaining >= 1.0:
        total_ns = round(remaining * 1e9)
        secs, ns = divmod(total_ns, 1_000_000_000)
        hours, secs = divmod(secs, 3600)
        minutes, secs = divmod(secs, 60)
        frac = ""
        if ns:
            frac = ("." + f"{ns:09d}".rstrip("0"))
        parts: list[str] = []
        if hours:
            parts.append(f"{hours}h")
            parts.append(f"{minutes}m")
        elif minutes:
            parts.append(f"{minutes}m")
        parts.append(f"{secs}{frac}s")
        text = "".join(parts)
    else:
        total_ns = round(remaining * 1e9)
        if total_ns >= 1_000_000:
            text = f"{total_ns / 1_000_000:g}ms"
        elif total_ns >= 1_000:
            text = f"{total_ns / 1_000:g}µs"
        else:
            text = f"{total_ns}ns"
    return "-" + text if negative else text


def sop_node_stall_timeout() -> float:
    raw = os.environ.get(_SOP_STALL_ENV, "").strip()
    if raw == "":
        return _DEFAULT_SOP_NODE_STALL_TIMEOUT
    if raw == "0":
        return 0.0
    parsed = _parse_go_duration(raw)
    if parsed is not None and parsed >= 0:
        return parsed
    return _DEFAULT_SOP_NODE_STALL_TIMEOUT


SOPNodeStallTimeout = sop_node_stall_timeout
sopNodeStallTimeout = sop_node_stall_timeout


def _is_max_turns(err: BaseException | None) -> bool:
    if err is None:
        return False
    if err is ErrMaxTurns:
        return True
    if isinstance(err, MaxTurnsError):
        return True
    if type(err).__name__ == "MaxTurnsError":
        return True
    return str(err) == "executor reached max turns"


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def tail_string(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    raw = (value or "").encode("utf-8")
    if len(raw) <= limit:
        return value or ""
    return raw[len(raw) - limit :].decode("utf-8", errors="ignore")


tailString = tail_string


def runner_error_recovery_state(err: BaseException | None) -> str:
    if _is_max_turns(err):
        return RunRecoveryRetryDecision
    return run_recovery_for_error(err)


runnerErrorRecoveryState = runner_error_recovery_state


@dataclass
class ExecResult:
    status: str = ""
    exit_code: int = 0
    result: str = ""
    error: str = ""
    recovery_state: str = ""
    outputs: Any = None

    @property
    def err_msg(self) -> str:
        return self.error

    @err_msg.setter
    def err_msg(self, value: str) -> None:
        self.error = value


execResult = ExecResult


class EventBatcher:
    def __init__(self, task: Any, client: Any) -> None:
        self.mu = threading.Lock()
        self.task_id = getattr(task, "id", "")
        self.client = client
        self.seq = 0
        self.size = 0
        self.buf: list[RunnerTaskEvent] = []
        self.tail: list[str] = []
        self.observer: Any = None
        self.last_activity = time.monotonic()
        invocation = getattr(task, "invocation", None)
        if invocation is not None:
            try:
                from hhcortex.runtime.protocol import new_protocol_observer

                self.observer = new_protocol_observer(
                    getattr(invocation, "executor", None), self.add_observation
                )
            except Exception as exc:
                log.debug("protocol observer unavailable: %s", exc)
                self.observer = None

    def touch_activity(self) -> None:
        with self.mu:
            self.last_activity = time.monotonic()

    def idle_for(self) -> float:
        with self.mu:
            if not self.last_activity:
                return 0.0
            return time.monotonic() - self.last_activity

    def add(self, typ: str, data: str) -> None:
        with self.mu:
            self.last_activity = time.monotonic()
            self.seq += 1
            self.buf.append(RunnerTaskEvent(seq=self.seq, type=typ, data=data, ts=_utcnow()))
            self.size += len((data or "").encode("utf-8"))
            if typ == "stdout":
                self.tail.append(data)

    def add_line(self, typ: str, line: str) -> None:
        if line == "":
            return
        self.add(typ, line)
        observer = self.observer
        if observer is not None and typ in ("stdout", "stderr"):
            level = "error" if typ == "stderr" else "info"
            observer.handle(
                TelemetryEvent(
                    category="process",
                    name="process." + typ,
                    phase="progress",
                    level=level,
                    message=line,
                    timestamp=_utcnow(),
                )
            )

    def add_observation(self, event: Any) -> None:
        if isinstance(event, dict):
            if event.get("name") == "process.stdout":
                return
            if not event.get("timestamp"):
                event = dict(event)
                event["timestamp"] = _utcnow()
            try:
                raw = json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str)
            except Exception as exc:
                self.add("system", "encode observation: " + str(exc))
                return
            self.add("observation", raw)
            return
        if getattr(event, "name", "") == "process.stdout":
            return
        if getattr(event, "timestamp", None) is None:
            try:
                event.timestamp = _utcnow()
            except Exception:
                pass
        try:
            wire = event.to_wire() if hasattr(event, "to_wire") else event
            raw = json.dumps(wire, ensure_ascii=False, separators=(",", ":"), default=str)
        except Exception as exc:
            self.add("system", "encode observation: " + str(exc))
            return
        self.add("observation", raw)

    def finalize_protocol(self, success: bool) -> None:
        if self.observer is not None:
            self.observer.finalize(success)

    def protocol_process_error(self, err: BaseException | None, stopped_after_drain: bool) -> BaseException | None:
        protocol_err: BaseException | None = None
        if self.observer is not None:
            try:
                protocol_err = self.observer.sop_result_error()
            except Exception as exc:
                log.debug("protocol result error: %s", exc)
                protocol_err = None
        if err is None or stopped_after_drain or _is_max_turns(protocol_err):
            return protocol_err
        return err

    async def flush(self, ctx: Any) -> None:
        with self.mu:
            pending = self.buf
            self.buf = []
            self.size = 0
        if not pending:
            return
        try:
            await self.client.send_events(ctx, self.task_id, pending)
        except Exception:
            with self.mu:
                self.buf = list(pending) + self.buf
                self.size = sum(len((event.data or "").encode("utf-8")) for event in self.buf)

    def result(self) -> str:
        with self.mu:
            joined = "\n".join(self.tail)
        if len(joined.encode("utf-8")) > RESULT_TAIL_BYTES:
            return tail_string(joined, RESULT_TAIL_BYTES)
        return joined

    def visible_output(self) -> str:
        if self.observer is None:
            return ""
        try:
            return (self.observer.visible_output() or "").strip()
        except Exception:
            return ""

    def task_result(self, raw_fallback: str) -> str:
        text = self.visible_output()
        if text:
            size = len(text.encode("utf-8"))
            if size <= RESULT_TAIL_BYTES:
                return text
            clipped = text.encode("utf-8")[:RESULT_TAIL_BYTES].decode("utf-8", errors="ignore")
            return clipped + f"\n… [output truncated, {size} bytes]"
        return tail_string(raw_fallback, RESULT_TAIL_BYTES)


eventBatcher = EventBatcher


def new_event_batcher(task: Any, client: Any) -> EventBatcher:
    return EventBatcher(task, client)


newEventBatcher = new_event_batcher


class LineStreamWriter:
    def __init__(self, typ: str, batcher: EventBatcher) -> None:
        self.mu = threading.Lock()
        self.typ = typ
        self.batcher = batcher
        self.pending = bytearray()

    def write(self, chunk: bytes | str) -> int:
        if isinstance(chunk, str):
            raw = chunk.encode("utf-8")
        else:
            raw = bytes(chunk)
        with self.mu:
            self.pending.extend(raw)
            while True:
                idx = self.pending.find(b"\n")
                if idx >= 0:
                    line_bytes = bytes(self.pending[:idx])
                    if line_bytes.endswith(b"\r"):
                        line_bytes = line_bytes[:-1]
                    del self.pending[: idx + 1]
                    self.batcher.add_line(self.typ, line_bytes.decode("utf-8", errors="replace"))
                    continue
                if len(self.pending) >= MAX_STREAM_LINE_BYTES:
                    line_bytes = bytes(self.pending)
                    self.pending.clear()
                    self.batcher.add_line(self.typ, line_bytes.decode("utf-8", errors="replace"))
                break
        return len(raw)

    def flush(self) -> None:
        with self.mu:
            if not self.pending:
                return
            line_bytes = bytes(self.pending)
            if line_bytes.endswith(b"\r"):
                line_bytes = line_bytes[:-1]
            self.pending.clear()
            self.batcher.add_line(self.typ, line_bytes.decode("utf-8", errors="replace"))

    Write = write
    Flush = flush


lineStreamWriter = LineStreamWriter


def new_line_stream_writer(typ: str, batcher: EventBatcher) -> LineStreamWriter:
    return LineStreamWriter(typ, batcher)


newLineStreamWriter = new_line_stream_writer


async def stream_pipe(reader: Any, typ: str, batcher: EventBatcher, done: Any = None) -> None:
    writer = LineStreamWriter(typ, batcher)
    try:
        while True:
            try:
                chunk = await reader.read(64 << 10)
            except Exception as exc:
                if not is_benign_stream_close(exc):
                    batcher.add_line("system", f"stream {typ}: {exc}")
                break
            if not chunk:
                break
            writer.write(chunk)
        writer.flush()
    finally:
        if done is not None:
            if callable(done):
                done()
            elif hasattr(done, "set"):
                done.set()
            elif hasattr(done, "put_nowait"):
                with contextlib.suppress(Exception):
                    done.put_nowait(None)


streamPipe = stream_pipe


def is_benign_stream_close(err: BaseException | None) -> bool:
    if err is None:
        return True
    if isinstance(err, (BrokenPipeError, ValueError)):
        pass
    message = str(err)
    for marker in (
        "file already closed",
        "use of closed file",
        "I/O operation on closed file",
        "read of closed file",
        "closed pipe",
    ):
        if marker in message:
            return True
    if isinstance(err, OSError) and getattr(err, "errno", None) == 9:  # EBADF
        return True
    return False


isBenignStreamClose = is_benign_stream_close

_EXIT_STATUS_RE = re.compile(r"exit status (\d+)")


def exit_code(err: BaseException | None) -> int:
    if err is None:
        return 0
    value = getattr(err, "exit_code", None)
    if isinstance(value, int):
        return value
    value = getattr(err, "returncode", None)
    if isinstance(value, int):
        return value
    match = _EXIT_STATUS_RE.search(str(err))
    if match:
        return int(match.group(1))
    return -1


exitCode = exit_code


def upsert_process_env(env: list[str], key: str, value: str) -> list[str]:
    prefix = key + "="
    out: list[str] = []
    found = False
    for kv in env:
        if kv.startswith(prefix):
            if not found:
                out.append(prefix + value)
                found = True
            continue
        out.append(kv)
    if not found:
        out.append(prefix + value)
    return out


upsertProcessEnv = upsert_process_env


async def _terminate_process(proc: Any, *, grace: float = CANCEL_GRACE) -> None:
    if proc is None or getattr(proc, "returncode", None) is not None:
        return
    if os.name == "nt":
        with contextlib.suppress(Exception):
            proc.kill()
        return
    pid = getattr(proc, "pid", None)
    if not pid:
        with contextlib.suppress(Exception):
            proc.kill()
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, signal.SIGKILL)


def set_process_group(cmd: Any) -> None:
    try:
        if getattr(cmd, "SysProcAttr", None) is None:
            cmd.SysProcAttr = type("SysProcAttr", (), {})()
        cmd.SysProcAttr.Setpgid = True
    except Exception:
        pass


setProcessGroup = set_process_group


async def terminate_process_group(cmd: Any, process_done: Any = None) -> None:
    if process_done is not None and getattr(process_done, "done", lambda: False)():
        return
    proc = getattr(cmd, "process", None) if hasattr(cmd, "process") else cmd
    if proc is None:
        return
    if cmd is not proc:
        cmd.process = proc
    await _terminate_process(proc)


terminateProcessGroup = terminate_process_group


def _open_sop_input(observer: Any, command: Any) -> tuple[Any, Callable[[], None], BaseException | None]:
    if observer is None:
        if getattr(command, "code_buddy_sop_input", None):
            return command, (lambda: None), RuntimeError("CodeBuddy SOP stdin requires a protocol observer")
        return command, (lambda: None), None
    try:
        return observer.open_sop_input(command)
    except Exception as exc:
        return command, (lambda: None), exc


def _drain_deadline(observer: Any, ctx: Any) -> Any:
    if observer is None:
        return None
    try:
        return observer.sop_drain_deadline(ctx)
    except Exception:
        return None


def _deadline_is_set(deadline: Any) -> bool:
    if deadline is None:
        return False
    is_set = getattr(deadline, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    done = getattr(deadline, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            return False
    return False


def _signal_message(returncode: int) -> str:
    try:
        return signal.Signals(-returncode).name.lower().replace("sig", "")
    except Exception:
        return str(-returncode)


async def _wait_process_done(proc: Any) -> BaseException | None:
    code = await proc.wait()
    if code is None or code == 0:
        return None
    if code < 0:
        return RuntimeError(f"signal: {_signal_message(code)}")
    return RuntimeError(f"exit status {code}")


async def _drain_stdin(stdin: Any, stream: Any) -> None:
    if stream is None:
        return
    try:
        if isinstance(stream, (bytes, bytearray, str)):
            data = stream.encode("utf-8") if isinstance(stream, str) else bytes(stream)
            stream_writer = getattr(stdin, "write", None)
            if stream_writer is not None:
                stdin.write(data)
                drain = getattr(stdin, "drain", None)
                if drain is not None:
                    await drain()
        else:
            reader = getattr(stream, "read", None)
            if reader is not None:
                data = reader()
                if hasattr(data, "__await__"):
                    data = await data
                if isinstance(data, str):
                    data = data.encode("utf-8")
                if data:
                    stdin.write(data)
                drain = getattr(stdin, "drain", None)
                if drain is not None:
                    await drain()
    except Exception:
        pass
    finally:
        with contextlib.suppress(Exception):
            stdin.close()
            wait_closed = getattr(stdin, "wait_closed", None)
            if wait_closed is not None:
                await wait_closed()


async def execute_sandbox_process(daemon: Any, ctx: Any, task: Any, sandbox: Any, command: Any) -> ExecResult:
    batcher = new_event_batcher(task, daemon.client)
    command, close_input, open_err = _open_sop_input(batcher.observer, command)
    if open_err is not None:
        return ExecResult(status=RunnerTaskFailed, error=str(open_err))
    try:
        try:
            await daemon.client.start_task(ctx, task.id)
        except Exception as exc:
            return ExecResult(status=RunnerTaskFailed, error=f"start: {exc}")

        exec_ctx = new_cancel_context(ctx)
        drain_deadline = _drain_deadline(batcher.observer, exec_ctx)

        def sink(event: Any) -> None:
            name = getattr(event, "name", "")
            if name == "process.stdout":
                batcher.add_line("stdout", getattr(event, "message", ""))
            elif name == "process.stderr":
                batcher.add_line("stderr", getattr(event, "message", ""))
            else:
                batcher.add_observation(event)
                batcher.add_line("system", getattr(event, "message", ""))

        async def run_sandbox() -> tuple[str, BaseException | None]:
            try:
                return await sandbox.exec(exec_ctx, command, sink)
            except Exception as exc:
                return "", exc

        done_task = asyncio.ensure_future(run_sandbox())
        control_queue = None
        try:
            from .control import task_control

            control_queue = task_control(daemon, task.id)
        except Exception:
            control_queue = None
        canceled = False
        stopped_after_drain = False
        stalled_out = False
        stall_timeout = sop_node_stall_timeout()
        batcher.touch_activity()
        now = time.monotonic()
        next_flush = now + EVENT_FLUSH_INTERVAL
        next_renew = now + LEASE_RENEW_INTERVAL
        next_control = now + CONTROL_FALLBACK_INTERVAL
        try:
            while True:
                if done_task.done():
                    output, err = done_task.result()
                    err = batcher.protocol_process_error(err, stopped_after_drain)
                    batcher.finalize_protocol(err is None)
                    await batcher.flush(None)
                    result = ExecResult(result=batcher.task_result(output))
                    if stalled_out:
                        result.status = RunnerTaskFailed
                        result.error = (
                            f"executor produced no output for {format_go_duration(stall_timeout)} (stall timeout)"
                        )
                        return result
                    if canceled or (stopped_after_drain and ctx_cancelled(ctx)):
                        result.status = RunnerTaskCanceled
                        result.error = "runner stopped"
                        return result
                    result.exit_code = exit_code(err)
                    if err is not None:
                        result.status = RunnerTaskFailed
                        result.error = str(err)
                        result.recovery_state = runner_error_recovery_state(err)
                    else:
                        result.status = RunnerTaskSuccess
                    return result
                if ctx_cancelled(ctx) and not canceled:
                    canceled = True
                    exec_ctx.cancel()
                if _deadline_is_set(drain_deadline) and drain_deadline is not None and not canceled:
                    drain_deadline = None
                    stopped_after_drain = True
                    exec_ctx.cancel()
                now = time.monotonic()
                if now >= next_flush:
                    next_flush = now + EVENT_FLUSH_INTERVAL
                    await batcher.flush(ctx)
                    if (
                        stall_timeout > 0
                        and not canceled
                        and not stalled_out
                        and batcher.idle_for() >= stall_timeout
                    ):
                        stalled_out = True
                        batcher.add_line(
                            "system",
                            f"executor produced no output for {format_go_duration(stall_timeout)}; "
                            "stopping stalled process",
                        )
                        exec_ctx.cancel()
                if now >= next_renew:
                    next_renew = now + LEASE_RENEW_INTERVAL
                    from .task_lease import task_lease_managed

                    if not task_lease_managed(ctx):
                        try:
                            resp = await asyncio.wait_for(daemon.client.renew_lease(ctx, task.id), timeout=20.0)
                        except Unauthorized:
                            return ExecResult(status=RunnerTaskFailed, error="runner session rejected")
                        except Exception:
                            resp = None
                        desired = str(getattr(resp, "desired_state", "") or "").casefold()
                        if desired == RunnerTaskDesiredCancel.casefold() and not canceled:
                            canceled = True
                            batcher.add_line("system", "cancel requested by platform")
                            exec_ctx.cancel()
                if now >= next_control:
                    next_control = now + CONTROL_FALLBACK_INTERVAL
                    state = await _control_check(daemon, ctx, task)
                    if state == "unauthorized":
                        return ExecResult(status=RunnerTaskFailed, error="runner session rejected")
                    if state == "cancel" and not canceled:
                        canceled = True
                        batcher.add_line("system", "cancel requested by platform")
                        exec_ctx.cancel()
                if control_queue is not None:
                    try:
                        desired_state = control_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        desired_state = ""
                    except Exception:
                        desired_state = ""
                    if desired_state and str(desired_state).casefold() == RunnerTaskDesiredCancel.casefold():
                        if not canceled:
                            canceled = True
                            batcher.add_line("system", "cancel requested by platform")
                            exec_ctx.cancel()
                await asyncio.sleep(0.05)
        finally:
            if not done_task.done():
                exec_ctx.cancel()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(done_task), timeout=1.0)
            if not done_task.done():
                done_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await done_task
    finally:
        with contextlib.suppress(Exception):
            close_input()


executeSandboxProcess = execute_sandbox_process


class _CancelBox:
    def __init__(self, canceled: bool = False) -> None:
        self.canceled = canceled

    def set(self, value: bool = True) -> None:
        self.canceled = value


def _set_cancel(box: _CancelBox) -> None:
    box.set(True)


def _was_renew_unauthorized(_daemon: Any) -> bool:
    return False


async def _renew_lease_check(
    daemon: Any, ctx: Any, task: Any, batcher: EventBatcher, is_canceled: Callable[[], bool], set_cancel: Callable[[Any], None]
) -> None:
    try:
        resp = await asyncio.wait_for(daemon.client.renew_lease(ctx, task.id), timeout=20.0)
    except Unauthorized:
        raise
    except Exception:
        return
    desired = str(getattr(resp, "desired_state", "") or "").casefold()
    if desired == RunnerTaskDesiredCancel.casefold() and not is_canceled():
        if isinstance(set_cancel, _CancelBox):
            set_cancel.set(True)
        batcher.add_line("system", "cancel requested by platform")


async def _control_check(daemon: Any, ctx: Any, task: Any) -> str:
    try:
        resp = await asyncio.wait_for(daemon.client.task_control(ctx, task.id), timeout=5.0)
    except Unauthorized:
        return "unauthorized"
    except Exception:
        return ""
    desired = str(getattr(resp, "desired_state", "") or "").casefold()
    if desired == RunnerTaskDesiredCancel.casefold():
        return "cancel"
    return ""


def _normalize_extra_env(extra_env: tuple[dict[str, str], ...]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for env in extra_env or ():
        if not env:
            continue
        for key, value in dict(env).items():
            merged[str(key)] = str(value)
    return merged


async def execute_host_command(
    daemon: Any, ctx: Any, task: Any, command: Any, *extra_env: dict[str, str]
) -> ExecResult:
    batcher = new_event_batcher(task, daemon.client)
    command, close_input, open_err = _open_sop_input(batcher.observer, command)
    if open_err is not None:
        return ExecResult(status=RunnerTaskFailed, error=str(open_err))
    proc: Any = None
    stdout_writer = new_line_stream_writer("stdout", batcher)
    stderr_writer = new_line_stream_writer("stderr", batcher)
    try:
        try:
            await daemon.client.start_task(ctx, task.id)
        except Unauthorized:
            return ExecResult(status=RunnerTaskFailed, error="runner session rejected")
        except Exception as exc:
            return ExecResult(status=RunnerTaskFailed, error=f"start: {exc}")

        directory = daemon.task_workspace(task)
        try:
            await asyncio.to_thread(os.makedirs, directory, 0o755, exist_ok=True)
        except OSError as exc:
            return ExecResult(status=RunnerTaskFailed, error=f"workspace {directory}: {exc}")

        try:
            from hhcortex.runtime.agent_cli_opencode import prepare_host_open_code_command

            prepared = prepare_host_open_code_command(ctx, directory, command)
            if hasattr(prepared, "__await__"):
                prepared = await prepared
            if prepared is not None:
                command = prepared
        except Exception as exc:
            return ExecResult(status=RunnerTaskFailed, error=str(exc))

        argv = [str(item) for item in (getattr(command, "argv", None) or [])]
        env_map: dict[str, str] = dict(os.environ)
        for key, value in _normalize_extra_env(extra_env).items():
            env_map[key] = value
        env_list = [f"{key}={value}" for key, value in env_map.items()]
        for key, value in _normalize_extra_env(extra_env).items():
            env_list = upsert_process_env(env_list, key, value)
        stdin_spec = getattr(command, "stdin", None)
        try:
            if not argv:
                raise OSError("empty command")
            proc = await asyncio.create_subprocess_exec(
                argv[0],
                *argv[1:],
                cwd=directory,
                env=env_map,
                stdin=asyncio.subprocess.PIPE if stdin_spec is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=os.name != "nt",
                creationflags=(0x00000200 if os.name == "nt" else 0),
                limit=4 * 1024 * 1024,
            )
        except Exception as exc:
            executable = argv[0] if argv else ""
            return ExecResult(status=RunnerTaskFailed, error=f"spawn {executable}: {exc}")

        started_msg = f"spawned pid={proc.pid} workspace={directory}"
        batcher.add_line("system", started_msg)
        batcher.add_observation(
            TelemetryEvent(
                category="process",
                name="process.started",
                phase="start",
                message=started_msg,
            )
        )

        stdin_task = None
        if stdin_spec is not None:
            stdin_task = asyncio.ensure_future(_drain_stdin(proc.stdin, stdin_spec))
        out_task = asyncio.ensure_future(stream_pipe(proc.stdout, "stdout", batcher, None))
        err_task = asyncio.ensure_future(stream_pipe(proc.stderr, "stderr", batcher, None))

        async def wait_with_flush() -> BaseException | None:
            err = await _wait_process_done(proc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(out_task, err_task), timeout=1.0)
            if not out_task.done():
                out_task.cancel()
            if not err_task.done():
                err_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(out_task, err_task, return_exceptions=True)
            stdout_writer.flush()
            stderr_writer.flush()
            return err

        process_task = asyncio.ensure_future(wait_with_flush())
        drain_ctx = new_cancel_context(ctx)
        drain_deadline = _drain_deadline(batcher.observer, drain_ctx)
        control_queue = None
        try:
            from .control import task_control

            control_queue = task_control(daemon, task.id)
        except Exception:
            control_queue = None
        canceled = False
        stopped_after_drain = False
        stalled_out = False
        stall_timeout = sop_node_stall_timeout()
        batcher.touch_activity()
        now = time.monotonic()
        next_flush = now + EVENT_FLUSH_INTERVAL
        next_renew = now + LEASE_RENEW_INTERVAL
        next_control = now + CONTROL_FALLBACK_INTERVAL
        try:
            while True:
                if process_task.done():
                    process_err = process_task.result()
                    err = batcher.protocol_process_error(process_err, stopped_after_drain)
                    canceled = canceled or (stopped_after_drain and ctx_cancelled(ctx))
                    if canceled:
                        err = None
                    code = exit_code(err)
                    level = "error" if (err is not None or stalled_out) else "info"
                    batcher.add_observation(
                        TelemetryEvent(
                            category="process",
                            name="process.finished",
                            phase="finish",
                            level=level,
                            message=f"executor exited {code}",
                            attributes={"exitCode": code},
                        )
                    )
                    batcher.finalize_protocol(err is None and not stalled_out)
                    await batcher.flush(None)
                    result = ExecResult(result=batcher.task_result(batcher.result()))
                    if stalled_out:
                        result.status = RunnerTaskFailed
                        result.error = (
                            f"executor produced no output for {format_go_duration(stall_timeout)} (stall timeout)"
                        )
                        return result
                    if canceled:
                        result.status = RunnerTaskCanceled
                        result.error = "runner stopped"
                        return result
                    result.exit_code = code
                    if err is not None:
                        result.status = RunnerTaskFailed
                        result.error = str(err)
                        result.recovery_state = runner_error_recovery_state(err)
                    else:
                        result.status = RunnerTaskSuccess
                    return result
                if ctx_cancelled(ctx) and not canceled:
                    canceled = True
                    await _terminate_process(proc)
                if _deadline_is_set(drain_deadline) and drain_deadline is not None and not canceled:
                    drain_deadline = None
                    stopped_after_drain = True
                    await _terminate_process(proc)
                now = time.monotonic()
                if now >= next_flush:
                    next_flush = now + EVENT_FLUSH_INTERVAL
                    await batcher.flush(ctx)
                    if (
                        stall_timeout > 0
                        and not canceled
                        and not stalled_out
                        and batcher.idle_for() >= stall_timeout
                    ):
                        stalled_out = True
                        batcher.add_line(
                            "system",
                            f"executor produced no output for {format_go_duration(stall_timeout)}; "
                            "stopping stalled process",
                        )
                        await _terminate_process(proc)
                if now >= next_renew:
                    next_renew = now + LEASE_RENEW_INTERVAL
                    from .task_lease import task_lease_managed

                    if not task_lease_managed(ctx):
                        try:
                            resp = await asyncio.wait_for(daemon.client.renew_lease(ctx, task.id), timeout=20.0)
                        except Unauthorized:
                            return ExecResult(status=RunnerTaskFailed, error="runner session rejected")
                        except Exception:
                            resp = None
                        desired = str(getattr(resp, "desired_state", "") or "").casefold()
                        if desired == RunnerTaskDesiredCancel.casefold() and not canceled:
                            canceled = True
                            batcher.add_line("system", "cancel requested by platform")
                            await _terminate_process(proc)
                if now >= next_control:
                    next_control = now + CONTROL_FALLBACK_INTERVAL
                    state = await _control_check(daemon, ctx, task)
                    if state == "unauthorized":
                        return ExecResult(status=RunnerTaskFailed, error="runner session rejected")
                    if state == "cancel" and not canceled:
                        canceled = True
                        batcher.add_line("system", "cancel requested by platform")
                        await _terminate_process(proc)
                if control_queue is not None:
                    try:
                        desired_state = control_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        desired_state = ""
                    except Exception:
                        desired_state = ""
                    if desired_state and str(desired_state).casefold() == RunnerTaskDesiredCancel.casefold():
                        if not canceled:
                            canceled = True
                            batcher.add_line("system", "cancel requested by platform")
                            await _terminate_process(proc)
                await asyncio.sleep(0.05)
        finally:
            if not process_task.done():
                await _terminate_process(proc)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(process_task), timeout=1.0)
            if not process_task.done():
                process_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await process_task
            if stdin_task is not None and not stdin_task.done():
                stdin_task.cancel()
            drain_ctx.cancel()
    finally:
        with contextlib.suppress(Exception):
            close_input()


executeHostCommand = execute_host_command


async def execute_process(daemon: Any, ctx: Any, task: Any, argv: list[str], *extra_env: dict[str, str]) -> ExecResult:
    from hhcortex.runtime.core import CommandSpec

    return await execute_host_command(daemon, ctx, task, CommandSpec(argv=list(argv)), *extra_env)


executeProcess = execute_process


__all__ = [
    "CANCEL_GRACE",
    "CONTROL_FALLBACK_INTERVAL",
    "EVENT_FLUSH_INTERVAL",
    "LEASE_RENEW_INTERVAL",
    "MAX_STREAM_LINE_BYTES",
    "RESULT_TAIL_BYTES",
    "EventBatcher",
    "ExecResult",
    "LineStreamWriter",
    "MaxTurnsError",
    "cancelGrace",
    "controlFallbackInterval",
    "errMaxTurns",
    "eventBatcher",
    "eventFlushInterval",
    "execResult",
    "executeHostCommand",
    "executeProcess",
    "executeSandboxProcess",
    "execute_host_command",
    "execute_process",
    "execute_sandbox_process",
    "exitCode",
    "exit_code",
    "format_go_duration",
    "isBenignStreamClose",
    "is_benign_stream_close",
    "leaseRenewInterval",
    "lineStreamWriter",
    "maxStreamLineBytes",
    "newEventBatcher",
    "newLineStreamWriter",
    "new_event_batcher",
    "new_line_stream_writer",
    "resultTailBytes",
    "runnerErrorRecoveryState",
    "runner_error_recovery_state",
    "setProcessGroup",
    "set_process_group",
    "sopNodeStallTimeout",
    "sop_node_stall_timeout",
    "streamPipe",
    "stream_pipe",
    "tailString",
    "tail_string",
    "terminateProcessGroup",
    "terminate_process_group",
    "upsertProcessEnv",
    "upsert_process_env",
]