"""Watchdog for long external commands (git clone, docker build ...)."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
import re
import signal
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

# Lifecycle kinds reported on events.
STARTED = "started"
PROGRESS = "progress"
COMPLETED = "completed"
FAILED = "failed"

TAIL_LINES = 20
PROGRESS_EVERY = 10.0
WAIT_DELAY = 5.0


@dataclass
class Event:
    """One lifecycle step. `stage` is a stable key ("clone", "image")."""

    stage: str
    kind: str
    message: str
    elapsed: float


Observer = Callable[[Event], None]

_observer_var: contextvars.ContextVar[Observer | None] = contextvars.ContextVar(
    "procwatch_observer", default=None
)


@contextlib.contextmanager
def with_observer(observer: Observer | None):
    """Attach the observer that `run`/`run_with_output` report to."""
    token = _observer_var.set(observer)
    try:
        yield
    finally:
        _observer_var.reset(token)


def observer_from_context() -> Observer | None:
    return _observer_var.get()


@dataclass
class Options:
    """Describes one watched command."""

    stage: str = ""
    label: str = ""
    # Stall kills the command after this many seconds without any output.
    # Zero disables it. `stall_env` names the setting for the error message.
    stall: float = 0.0
    stall_env: str = ""
    # Timeout bounds the whole command in seconds. Zero leaves only the
    # caller's deadline.
    timeout: float = 0.0
    timeout_env: str = ""
    # Redact scrubs secrets from every line before it is kept or reported.
    redact: Callable[[str], str] | None = None
    # OnLine receives each nonempty line after redaction.
    on_line: Callable[[str], None] | None = None
    # CancelCheck polls an external context; when true the command is stopped
    # and reported as canceled.
    cancel_check: Callable[[], bool] | None = None


class _Cause:
    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text


ERR_STALLED = _Cause("procwatch: no output")
ERR_TIMEOUT = _Cause("procwatch: timeout")
DEADLINE_EXCEEDED = _Cause("context deadline exceeded")
_CALLER_CANCELLED = _Cause("context canceled")


class ProcessError(Exception):
    """A launched command failed (non-zero exit, signal, or lost pipe)."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.tail = ""


class StoppedError(Exception):
    """The command was killed because it stalled or ran past its timeout."""

    def __init__(self, reason: str, err: BaseException) -> None:
        super().__init__(f"{reason}: {err}")
        self.reason = reason
        self.err = err
        self.tail = getattr(err, "tail", "")
        self.__cause__ = err


def stopped(err: BaseException | None) -> bool:
    """Report whether err comes from a stall, timeout or caller deadline.

    Follows ``__cause__`` so wrapped setup errors keep the stopped
    classification.
    """
    seen: set[int] = set()
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        if isinstance(err, StoppedError):
            return True
        cause = getattr(err, "__cause__", None)
        if not isinstance(cause, BaseException):
            cause = getattr(err, "cause", None)
        err = cause if isinstance(cause, BaseException) else None
    return False


def stop_error(cause: object, opts: Options, elapsed: float, err: BaseException) -> BaseException:
    """Wrap err in StoppedError when cause shows the command was stopped."""
    if cause is ERR_STALLED:
        reason = (
            f"{opts.label} 已 {round_duration(opts.stall)} 没有任何输出，判定卡住并停止"
            f"{setting_hint(opts.stall_env)}"
        )
        return StoppedError(reason, err)
    if cause is ERR_TIMEOUT:
        reason = (
            f"{opts.label} 超过 {round_duration(opts.timeout)} 仍未完成，已停止"
            f"{setting_hint(opts.timeout_env)}"
        )
        return StoppedError(reason, err)
    if cause is DEADLINE_EXCEEDED:
        reason = f"{opts.label} 在调用方时限内没有完成（已运行 {round_duration(elapsed)}），已停止"
        return StoppedError(reason, err)
    return err


def failure_message(label: str, elapsed: float, err: BaseException, tail: str) -> str:
    """The Failed event text: the error plus the last few lines of output."""
    message = f"{label} 失败（耗时 {round_duration(elapsed)}）：{err}"
    last = last_lines(tail, 3)
    if last != "":
        message += "\n" + last
    return message


def setting_hint(env: str) -> str:
    if not env:
        return ""
    return "（可用 " + env + " 调整）"


def last_lines(text: str, n: int) -> str:
    lines = text.split("\n")
    return "\n".join(lines[max(0, len(lines) - n) :])


# --- Durations ---

_UNIT_NS = {
    "ns": 1,
    "us": 1_000,
    "µs": 1_000,
    "μs": 1_000,
    "ms": 1_000_000,
    "s": 1_000_000_000,
    "m": 60_000_000_000,
    "h": 3_600_000_000_000,
}
_DURATION_RE = re.compile(r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(ns|us|µs|μs|ms|s|m|h)")


def parse_duration(raw: str) -> int | None:
    """Parse a duration such as "10m", "1m30s" or "300ms" into nanoseconds."""
    text = raw.strip()
    if not text:
        return None
    sign = 1
    if text[0] in "+-":
        if text[0] == "-":
            sign = -1
        text = text[1:]
    if text == "0":
        return 0
    if not text:
        return None
    pos = 0
    total = 0
    while pos < len(text):
        match = _DURATION_RE.match(text, pos)
        if not match:
            return None
        number, unit = match.group(1), match.group(2)
        scale = _UNIT_NS[unit]
        if "." in number:
            whole, frac = number.split(".", 1)
            value = int(whole or "0") * scale
            if frac:
                value += (int(frac) * scale) // (10 ** len(frac))
        else:
            value = int(number) * scale
        total += value
        pos = match.end()
    return sign * total


def _fmt_fraction(value: int, scale: int, unit: str) -> str:
    whole, frac = divmod(value, scale)
    if frac == 0:
        return f"{whole}{unit}"
    digits = len(str(scale)) - 1
    return f"{whole}.{frac:0{digits}d}".rstrip("0") + unit


def format_duration(ns: int) -> str:
    """Format nanoseconds as a compact duration string."""
    negative = ns < 0
    if negative:
        ns = -ns
    if ns == 0:
        text = "0s"
    elif ns < 1_000:
        text = f"{ns}ns"
    elif ns < 1_000_000:
        text = _fmt_fraction(ns, 1_000, "µs")
    elif ns < 1_000_000_000:
        text = _fmt_fraction(ns, 1_000_000, "ms")
    else:
        seconds, frac = divmod(ns, 1_000_000_000)
        frac_text = "" if frac == 0 else f".{frac:09d}".rstrip("0")
        seconds_text = f"{seconds}{frac_text}s"
        if seconds < 60:
            text = seconds_text
        else:
            minutes, rem = divmod(seconds, 60)
            rem_text = f"{rem}{frac_text}s"
            if minutes < 60:
                text = f"{minutes}m{rem_text}"
            else:
                hours, minutes = divmod(minutes, 60)
                text = f"{hours}h{minutes}m{rem_text}"
    return "-" + text if negative else text


def round_duration(seconds: float) -> str:
    """Round sub-second durations to ms and longer ones to whole seconds."""
    ns = max(0, int(seconds * 1_000_000_000))
    if ns < 1_000_000_000:
        rounded = ((ns + 500_000) // 1_000_000) * 1_000_000
    else:
        rounded = ((ns + 500_000_000) // 1_000_000_000) * 1_000_000_000
    return format_duration(rounded)


def duration_env(name: str, default: float) -> float:
    """Read a duration in seconds from the environment; "0" disables it and invalid values keep the default."""
    raw = os.environ.get(name, "").strip()
    if raw == "":
        return default
    if raw == "0":
        return 0.0
    parsed = parse_duration(raw)
    if parsed is None or parsed < 0:
        return default
    return parsed / 1_000_000_000


# --- output capture --------------------------------------------------------


def _same_counter(previous: str, line: str) -> bool:
    index = line.find(": ")
    if index <= 0 or "%" not in line[index:]:
        return False
    return previous.startswith(line[: index + 2])


class LineWriter:
    """Splits output on \\n and \\r, keeps the last lines, tracks activity."""

    def __init__(
        self,
        redact: Callable[[str], str] | None = None,
        on_line: Callable[[str, float], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._redact = redact
        self._on_line = on_line
        self._pending = bytearray()
        self._lines: list[str] = []
        self.last = time.monotonic()
        self.last_emit = 0.0

    def write(self, data: bytes) -> int:
        with self._lock:
            now = time.monotonic()
            self.last = now
            for byte in data:
                if byte == 0x0A or byte == 0x0D:
                    self._end_line(now)
                else:
                    self._pending.append(byte)
        return len(data)

    def _end_line(self, now: float) -> None:
        raw = bytes(self._pending)
        self._pending.clear()
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            return
        if self._redact is not None:
            line = self._redact(line)
        if self._lines and _same_counter(self._lines[-1], line):
            self._lines[-1] = line
        else:
            self._lines.append(line)
            if len(self._lines) > TAIL_LINES:
                del self._lines[: len(self._lines) - TAIL_LINES]
        if self._on_line is not None:
            self._on_line(line, now)

    def flush(self) -> None:
        with self._lock:
            self._end_line(time.monotonic())

    def tail(self) -> str:
        with self._lock:
            return "\n".join(self._lines)

    def last_activity(self) -> float:
        with self._lock:
            return self.last


class RunControl:
    """Cancellation scope with a cause."""

    def __init__(self) -> None:
        self.cause: object | None = None

    def cancel(self, cause: object) -> None:
        if self.cause is None:
            self.cause = cause


async def kill_process(proc: asyncio.subprocess.Process) -> None:
    """Kill the process tree. POSIX starts each command in its own group."""
    if proc.returncode is not None:
        return
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    with contextlib.suppress(TimeoutError, OSError):
        await asyncio.wait_for(proc.wait(), timeout=WAIT_DELAY)
    # On Windows the proactor pipe transport must be closed before the loop
    # goes away or GC reports an unraisable exception.
    if proc.stdout is not None:
        with contextlib.suppress(Exception):
            proc.stdout.feed_eof()
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()


def command_builder(argv, *, cwd=None, env=None):
    """Build a `build` callback for `run` that launches argv as a watched process."""

    async def build(control: RunControl) -> asyncio.subprocess.Process:
        kwargs = {}
        if os.name != "nt":
            kwargs["start_new_session"] = True
        return await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd,
            env=env,
            **kwargs,
        )

    return build


async def run(build, opts: Options, *, deadline: float | None = None) -> str:
    """Start the process build launches and wait for it.

    `build(control)` returns the launched `asyncio.subprocess.Process` with
    stdout/stderr handled here. Returns the redacted tail of the output; on
    failure raises with the tail attached as `.tail` and the reason prefixed
    (exit, stall, timeout).
    """

    async def work(control: RunControl, writer: LineWriter) -> None:
        proc = await build(control)
        try:
            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                writer.write(chunk)
            code = await proc.wait()
        except asyncio.CancelledError:
            await kill_process(proc)
            if control.cause is None:
                raise
            raise ProcessError("signal: killed") from None
        if code != 0:
            raise ProcessError(f"exit status {code}", code=code)

    return await run_with_output(work, opts, deadline=deadline)


async def run_with_output(
    work: Callable[[RunControl, LineWriter], Awaitable[None]],
    opts: Options,
    *,
    deadline: float | None = None,
) -> str:
    """Watch a process launched by an execution environment writing to a writer.

    `deadline` is an absolute `loop.time()` value (the caller's own limit).
    """
    observer = observer_from_context()
    started = time.monotonic()

    def emit(kind: str, message: str, elapsed: float) -> None:
        if observer is not None:
            observer(Event(stage=opts.stage, kind=kind, message=message, elapsed=elapsed))

    def handle_line(line: str, now: float) -> None:
        if opts.on_line is not None:
            opts.on_line(line)
        if now - writer.last_emit < PROGRESS_EVERY:
            return
        writer.last_emit = now
        emit(PROGRESS, opts.label + "：" + line, now - started)

    writer = LineWriter(redact=opts.redact, on_line=handle_line)
    emit(STARTED, "正在" + opts.label, 0.0)

    control = RunControl()
    task = asyncio.create_task(work(control, writer))
    watchers: list[asyncio.Task[None]] = []

    async def watch_stall() -> None:
        tick = min(opts.stall / 4, 1.0)
        if tick <= 0:
            tick = 0.001
        while True:
            await asyncio.sleep(tick)
            if time.monotonic() - writer.last_activity() >= opts.stall:
                control.cancel(ERR_STALLED)
                task.cancel()
                return

    async def watch_sleep(seconds: float, cause: object) -> None:
        await asyncio.sleep(seconds)
        control.cancel(cause)
        task.cancel()

    if opts.stall > 0:
        watchers.append(asyncio.create_task(watch_stall()))
    cancel_check = opts.cancel_check
    if cancel_check is not None:
        async def watch_caller() -> None:
            while True:
                await asyncio.sleep(0.05)
                try:
                    if cancel_check():
                        control.cancel(_CALLER_CANCELLED)
                        task.cancel()
                        return
                except Exception:
                    return

        watchers.append(asyncio.create_task(watch_caller()))
    timeout_at = started + opts.timeout if opts.timeout > 0 else None
    if timeout_at is not None and (deadline is None or timeout_at <= deadline):
        watchers.append(asyncio.create_task(watch_sleep(opts.timeout, ERR_TIMEOUT)))
    elif deadline is not None:
        delay = max(0.0, deadline - time.monotonic())
        watchers.append(asyncio.create_task(watch_sleep(delay, DEADLINE_EXCEEDED)))

    err: BaseException | None = None
    try:
        try:
            await task
        except asyncio.CancelledError:
            if control.cause is None:
                # The caller cancelled us: stop the work and propagate.
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                raise
            err = ProcessError("signal: killed")
        except Exception as exc:
            err = exc
    finally:
        for watcher in watchers:
            watcher.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)

    writer.flush()
    elapsed = time.monotonic() - started
    tail = writer.tail()
    if err is None:
        emit(COMPLETED, f"{opts.label} 完成，耗时 {round_duration(elapsed)}", elapsed)
        return tail
    if control.cause is not None:
        err = stop_error(control.cause, opts, elapsed, err)
    if isinstance(err, ProcessError | StoppedError):
        err.tail = tail
    emit(FAILED, failure_message(opts.label, elapsed, err, tail), elapsed)
    raise err


async def within_timeout(
    work: Callable[[float | None], Awaitable[str]],
    opts: Options,
    *,
    deadline: float | None = None,
) -> str:
    """Share the configured command budget across preparation stages.

    `work(effective_deadline)` receives the tighter of the caller's deadline
    and this command's own budget. An earlier caller deadline still wins.
    """
    if opts.timeout <= 0:
        return await work(deadline)
    started = time.monotonic()
    budget_at = started + opts.timeout
    if deadline is None or budget_at < deadline:
        effective, cause = budget_at, ERR_TIMEOUT
    else:
        effective, cause = deadline, DEADLINE_EXCEEDED
    try:
        return await work(effective)
    except Exception as err:
        if stopped(err):
            raise
        elapsed = time.monotonic() - started
        expired = time.monotonic() >= effective
        wrapped = stop_error(cause if expired else None, opts, elapsed, err)
        if isinstance(wrapped, BaseException) and wrapped is not err:
            raise wrapped from err
        raise