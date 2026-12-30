"""Process command streaming, telemetry and redaction."""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import signal
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from hhcortex.domain.models import TelemetryEvent

from .core import CommandSpec, EventSink

PROCESS_WAIT_DELAY = 1.0
processWaitDelay = PROCESS_WAIT_DELAY
ERR_PROCESS_NOT_STARTED = "process was not started"
errProcessNotStarted = ERR_PROCESS_NOT_STARTED
CONVERSATION_TERMINAL_RESULT_DRAIN = 2.5

try:
    from hhcortex.procwatch import StoppedError as _StoppedError
except Exception:
    _StoppedError = None


class ProcessNotStartedError(RuntimeError):
    def __init__(self, message: str = ERR_PROCESS_NOT_STARTED, cause: BaseException | None = None) -> None:
        self.cause = cause
        super().__init__(message)


class _ProcessFailure(RuntimeError):
    pass


def _stamp() -> datetime:
    return datetime.now(UTC)


async def wait_for_process_terminal_drain(
    ctx: Any,
    terminal: asyncio.Event | None,
    finished: asyncio.Event | None,
) -> bool:
    """Wait for a terminal frame, then allow trailing output to drain."""
    drain = CONVERSATION_TERMINAL_RESULT_DRAIN
    try:
        from .conversation_process import ConversationTerminalResultDrain as cross_value

        if cross_value is not None:
            drain = float(cross_value)
    except Exception:
        pass
    if terminal is None:
        return False

    def _cancelled() -> bool:
        return _context_cancelled(ctx)

    while not terminal.is_set():
        if _cancelled() or (finished is not None and finished.is_set()):
            return False
        try:
            await asyncio.wait_for(terminal.wait(), timeout=0.05)
        except TimeoutError:
            continue
    if _cancelled() or (finished is not None and finished.is_set()):
        return False
    try:
        if finished is None:
            await asyncio.sleep(drain)
            return not _cancelled()
        await asyncio.wait_for(finished.wait(), timeout=drain)
        return False
    except TimeoutError:
        return not _cancelled()


def _context_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, asyncio.CancelledError):
        return True
    cancelled = getattr(ctx, "cancelled", False)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except Exception:
            return True
    elif cancelled:
        return True
    is_cancelled = getattr(ctx, "is_cancelled", None)
    if callable(is_cancelled):
        try:
            if is_cancelled():
                return True
        except Exception:
            return True
    check = getattr(ctx, "check", None)
    if callable(check):
        try:
            result = check()
            if result is not None:
                if isinstance(result, BaseException):
                    return True
                return bool(result)
        except Exception:
            return True
    return False


class processWriter:
    """Line-buffering writer that streams telemetry and appends to an output buffer."""

    def __init__(
        self,
        output: Any,
        mu: threading.Lock,
        sink: EventSink | None = None,
        name: str = "process.stdout",
        level: str = "info",
        observe: Callable[[str, bytes], None] | None = None,
        redact: Callable[[str], str] | None = None,
        translate: Callable[[str], str] | None = None,
        filter: Callable[[str], bool] | None = None,
    ) -> None:
        self.output = output
        self.mu = mu
        self.sink = sink
        self.name = name
        self.level = level
        self.observe = observe
        self.redact = redact
        self.translate = translate
        self.filter = filter
        self.pending = bytearray()
        self._owned_lock = False

    def _safe_emit(self, event: TelemetryEvent) -> None:
        if self.sink is None:
            return
        try:
            self.sink(event)
        except Exception:
            pass

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        with self.mu:
            if self.observe is not None:
                try:
                    self.observe(self.name, data)
                except Exception:
                    pass
            self.pending.extend(data)
            self.emit_lines(False)
        return len(data)

    def flush(self) -> None:
        with self.mu:
            self.emit_lines(True)

    def emit_lines(self, include_partial: bool) -> None:
        while True:
            raw = bytes(self.pending)
            index = raw.find(b"\n")
            if index < 0:
                if include_partial and raw:
                    self.pending.clear()
                    self.emit(raw.decode("utf-8", errors="replace"))
                return
            line_bytes = raw[:index]
            if line_bytes.endswith(b"\r"):
                line_bytes = line_bytes[:-1]
            del self.pending[: index + 1]
            self.emit(line_bytes.decode("utf-8", errors="replace"))

    def emit(self, line: str) -> None:
        if self.translate is not None:
            translated = self.translate(line)
            for event in translated.split("\n"):
                if event != "":
                    self.emit_line(event)
            return
        self.emit_line(line)

    def emit_line(self, line: str) -> None:
        if self.filter is not None and not self.filter(line):
            return
        if self.redact is not None:
            line = self.redact(line)
        payload = (line + "\n").encode("utf-8")
        if hasattr(self.output, "write"):
            self.output.write(payload)
        else:
            self.output.extend(payload)
        self._safe_emit(
            TelemetryEvent(
                category="process",
                name=self.name,
                timestamp=_stamp(),
                phase="progress",
                level=self.level,
                message=line,
            )
        )


def compact_command(args: list[str] | tuple[str, ...], *credential_env_keys: str) -> str:
    credential_keys = {str(key).upper() for key in credential_env_keys}

    def redact(key: str) -> bool:
        return sensitive_process_environment_key(key) or key.upper() in credential_keys

    safe = list(args or [])
    index = 0
    while index < len(safe):
        value = safe[index]
        if value == "-e" and index + 1 < len(safe):
            next_value = safe[index + 1]
            if "=" in next_value:
                key, _rest = next_value.split("=", 1)
                if redact(key):
                    safe[index + 1] = key + "=<redacted>"
            index += 2
            continue
        if "=" in value:
            key, _rest = value.split("=", 1)
            if redact(key):
                safe[index] = key + "=<redacted>"
        index += 1
    joined = " ".join(safe)
    max_runes = 1024
    if len(joined) <= max_runes:
        return joined
    return joined[:max_runes] + f" … [arguments truncated, {len(joined)} chars]"


compactCommand = compact_command


def sensitive_process_environment_key(key: str) -> bool:
    key = str(key or "").upper()
    if key == "CODEX_REFRESH_TOKEN_URL_OVERRIDE":
        return True
    for suffix in ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD"):
        if key.endswith(suffix):
            return True
    return key.startswith("GIT_CONFIG_KEY_")


sensitiveProcessEnvironmentKey = sensitive_process_environment_key


def command_result(err: BaseException | None) -> str:
    if err is None:
        return "process exited successfully"
    return str(err)


commandResult = command_result


def _signal_go_name(signum: int) -> str:
    names = {
        signal.SIGKILL: "killed",
        signal.SIGTERM: "terminated",
        signal.SIGINT: "interrupt",
        signal.SIGQUIT: "quit",
        signal.SIGSEGV: "segmentation fault",
        signal.SIGPIPE: "broken pipe",
        signal.SIGABRT: "aborted",
    }
    try:
        if signum in names:
            return names[signum]
    except Exception:
        pass
    try:
        return signal.Signals(signum).name.lower()
    except Exception:
        return f"signal {signum}"


def _wait_delay_error_text() -> str:
    return "exec: WaitDelay expired before I/O complete"


def _prepare_invocation(cmd: Any, command: CommandSpec | None) -> dict[str, Any]:
    if isinstance(cmd, dict):
        spec = dict(cmd)
    elif isinstance(cmd, (list, tuple)):
        spec = {"argv": [str(item) for item in cmd]}
    elif isinstance(cmd, str):
        spec = {"argv": [cmd]}
    else:
        spec = {
            "argv": list(getattr(cmd, "argv", []) or []),
            "env": getattr(cmd, "env", None),
            "cwd": getattr(cmd, "cwd", None) or getattr(cmd, "dir", None),
            "stdin": getattr(cmd, "stdin", None),
            "own_process_group": bool(getattr(cmd, "own_process_group", False)),
            "ctx": getattr(cmd, "ctx", None),
        }
    if spec.get("env") is None:
        spec["env"] = dict(os.environ)
    if spec.get("stdin") is None and command is not None:
        spec["stdin"] = getattr(command, "stdin", None)
    return spec


def _make_redactor(command: CommandSpec | None) -> Callable[[str], str] | None:
    if command is None:
        return None
    env = getattr(command, "project_credential_env", None) or {}
    if not env:
        return None
    try:
        from .project_credentials import project_credential_redactor

        return project_credential_redactor(env)
    except Exception:
        values = sorted({part for value in env.values() for part in str(value).split("\n") if part}, key=len, reverse=True)

        def _fallback(line: str) -> str:
            for value in values:
                line = line.replace(value, "[redacted]")
            return line

        return _fallback


async def _pump(stream: asyncio.StreamReader | None, writer: processWriter, timeout_after: float | None = None) -> bool:
    if stream is None:
        return False
    incomplete = False
    while True:
        try:
            if timeout_after is None:
                chunk = await stream.read(65536)
            else:
                chunk = await asyncio.wait_for(stream.read(65536), timeout=timeout_after)
        except TimeoutError:
            incomplete = True
            break
        except Exception:
            break
        if not chunk:
            break
        writer.write(chunk)
    return incomplete


async def _feed_stdin(proc: asyncio.subprocess.Process, stdin: Any) -> None:
    if proc.stdin is None:
        return
    try:
        if isinstance(stdin, str):
            data: bytes | None = stdin.encode("utf-8")
            proc.stdin.write(data)
            await proc.stdin.drain()
        elif isinstance(stdin, (bytes, bytearray)):
            proc.stdin.write(bytes(stdin))
            await proc.stdin.drain()
        elif hasattr(stdin, "read"):
            while True:
                chunk = stdin.read(65536)
                if asyncio.iscoroutine(chunk):
                    chunk = await chunk
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                proc.stdin.write(chunk)
                await proc.stdin.drain()
        elif hasattr(stdin, "readline"):
            while True:
                line = stdin.readline()
                if asyncio.iscoroutine(line):
                    line = await line
                if not line:
                    break
                if isinstance(line, str):
                    line = line.encode("utf-8")
                proc.stdin.write(line)
                await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass


async def _terminate_process(proc: asyncio.subprocess.Process, own_process_group: bool) -> None:
    if proc.returncode is not None:
        return
    try:
        if own_process_group and os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        elif own_process_group and os.name == "nt":
            proc.kill()
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except Exception:
            pass


async def run_command(
    cmd: Any,
    sink: EventSink | None = None,
    command: CommandSpec | None = None,
    ctx: Any = None,
) -> tuple[str, BaseException | None]:
    """Run a process, streaming output as telemetry lines."""
    spec = _prepare_invocation(cmd, command)
    argv = [str(item) for item in spec.get("argv", [])]
    env = spec.get("env")
    if isinstance(env, (list, tuple)):
        env_map: dict[str, str] = {}
        for item in env:
            key, sep, value = str(item).partition("=")
            if sep and key:
                env_map[key] = value
        env = env_map
    cwd = spec.get("cwd")
    stdin = spec.get("stdin")
    own_group = bool(spec.get("own_process_group", False))
    effective_ctx = ctx if ctx is not None else spec.get("ctx")

    if not argv:
        error = ProcessNotStartedError(f"{ERR_PROCESS_NOT_STARTED}: empty command")
        if sink is not None:
            _emit(
                sink,
                TelemetryEvent(
                    category="process",
                    name="process.start_failed",
                    timestamp=_stamp(),
                    phase="start",
                    level="error",
                    message=str(error),
                ),
            )
        return "", error

    credential_keys: list[str] = []
    redact: Callable[[str], str] | None = None
    observe: Callable[[str, bytes], None] | None = None
    if command is not None:
        credential_keys = list(getattr(command, "credential_env_keys", []) or [])
        redact = _make_redactor(command)
        observe = getattr(command, "observe_output", None)

    bridge = None
    if command is not None and getattr(command, "provider", "") == "claude-code" and getattr(command, "runner_login", None):
        try:
            from .runner_login_claude import is_managed_claude, new_claude_login_bridge

            if is_managed_claude(command):
                bridge = new_claude_login_bridge(spec, command)
        except ImportError:
            bridge = None

    codex_client = None
    if command is not None and getattr(command, "codex_sop", None) is not None:
        try:
            from .codex_sop import new_codex_sop_client

            codex_client = new_codex_sop_client(spec, command.codex_sop)
        except ImportError:
            codex_client = None

    output_buffer = bytearray()
    mu = threading.Lock()
    stdout = processWriter(
        output=output_buffer,
        mu=mu,
        sink=sink,
        name="process.stdout",
        level="info",
        observe=observe,
        redact=redact,
    )
    stderr = processWriter(
        output=output_buffer,
        mu=mu,
        sink=sink,
        name="process.stderr",
        level="error",
        observe=observe,
        redact=redact,
    )
    if bridge is not None:
        stdout.filter = getattr(bridge, "filter", None)
    if codex_client is not None:
        stdout.translate = getattr(codex_client, "translate", None)

    def _emit_sink(event: TelemetryEvent) -> None:
        if sink is None:
            return
        try:
            sink(event)
        except Exception:
            pass

    _emit_sink_fn = _emit_sink

    start_error: BaseException | None = None
    proc: asyncio.subprocess.Process | None = None
    try:
        spawn_argv = list(argv)
        if spawn_argv and spawn_argv[0] == "docker":
            from .container_command import resolve_container_argv

            spawn_argv = resolve_container_argv(spawn_argv)
        proc = await asyncio.create_subprocess_exec(
            spawn_argv[0],
            *spawn_argv[1:],
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=own_group and os.name != "nt",
            creationflags=(0x00000200 if (own_group and os.name == "nt") else 0),
            limit=4 * 1024 * 1024,
        )
    except OSError as exc:
        start_error = exc
    except Exception as exc:
        start_error = exc

    if start_error is None and proc is not None and sink is not None:
        _emit_sink(
            TelemetryEvent(
                category="process",
                name="process.started",
                timestamp=_stamp(),
                phase="start",
                message=compact_command(argv, *credential_keys),
                attributes={"pid": proc.pid},
            )
        )

    err: BaseException | None = None
    output_incomplete = False
    rusage_before = _rusage_children()
    if start_error is not None:
        err = start_error
        if sink is not None:
            _emit_sink(
                TelemetryEvent(
                    category="process",
                    name="process.start_failed",
                    timestamp=_stamp(),
                    phase="start",
                    level="error",
                    message=str(start_error),
                )
            )
        if isinstance(start_error, OSError) and getattr(start_error, "errno", None) == errno.E2BIG:
            err = ProcessNotStartedError(
                f"{ERR_PROCESS_NOT_STARTED}: {start_error} (a single argument exceeds the ~128KiB kernel limit; "
                "pass long prompts on stdin or in a file)"
            )
        else:
            err = ProcessNotStartedError(f"{ERR_PROCESS_NOT_STARTED}: {start_error}")
    else:
        assert proc is not None
        if bridge is not None and hasattr(bridge, "start"):
            try:
                bridge.start()
            except Exception:
                pass
        stdin_task = None
        if stdin is not None:
            stdin_task = asyncio.create_task(_feed_stdin(proc, stdin))
        pump_out = asyncio.create_task(_pump(proc.stdout, stdout))
        pump_err = asyncio.create_task(_pump(proc.stderr, stderr))
        wait_task = asyncio.create_task(proc.wait())
        cancelled = False
        while not wait_task.done():
            if _context_cancelled(effective_ctx):
                cancelled = True
                await _terminate_process(proc, own_group)
                break
            try:
                await asyncio.wait_for(asyncio.shield(wait_task), timeout=0.05)
            except TimeoutError:
                continue
            except Exception:
                break
        if not wait_task.done():
            try:
                await wait_task
            except Exception:
                pass
        try:
            await asyncio.wait_for(asyncio.gather(pump_out, pump_err), timeout=PROCESS_WAIT_DELAY)
        except TimeoutError:
            output_incomplete = True
            pump_out.cancel()
            pump_err.cancel()
            try:
                await asyncio.gather(pump_out, pump_err, return_exceptions=True)
            except Exception:
                pass
        if stdin_task is not None and not stdin_task.done():
            stdin_task.cancel()
        if own_group and proc.returncode is not None:
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        returncode = proc.returncode
        if cancelled:
            err = RuntimeError("context canceled")
        elif output_incomplete:
            err = None
        elif returncode is not None and returncode < 0:
            err = RuntimeError(f"signal: {_signal_go_name(-returncode)}")
        elif returncode not in (None, 0):
            err = RuntimeError(f"exit status {returncode}")

    stdout.flush()
    stderr.flush()
    if bridge is not None and hasattr(bridge, "result"):
        try:
            bridge_result = bridge.result()
            if bridge_result is not None:
                err = bridge_result if isinstance(bridge_result, BaseException) else RuntimeError(str(bridge_result))
        except Exception as exc:
            err = exc
    if codex_client is not None:
        codex_err = getattr(codex_client, "err", None)
        done = bool(getattr(codex_client, "done", False))
        if codex_err is not None:
            err = codex_err if isinstance(codex_err, BaseException) else RuntimeError(str(codex_err))
        elif err is None and not done:
            err = RuntimeError("Codex app-server exited before completing the turn")

    if sink is not None:
        phase, level = "finish", "info"
        if err is not None:
            level = "error"
        attrs: dict[str, Any] = {"outputIncomplete": output_incomplete}
        if proc is not None and proc.returncode is not None:
            attrs["pid"] = proc.pid
            attrs["exitCode"] = proc.returncode
            user_ms, system_ms = _rusage_delta(rusage_before)
            attrs["userCpuMs"] = user_ms
            attrs["systemCpuMs"] = system_ms
            if proc.returncode < 0:
                attrs["signal"] = _signal_go_name(-proc.returncode)
        _emit_sink(
            TelemetryEvent(
                category="process",
                name="process.finished",
                timestamp=_stamp(),
                phase=phase,
                level=level,
                message=command_result(err),
                attributes=attrs,
            )
        )
    try:
        output = output_buffer.decode("utf-8", errors="replace")
    except Exception:
        output = ""
    return output, err


runCommand = run_command


def _emit(sink: EventSink, event: TelemetryEvent) -> None:
    try:
        sink(event)
    except Exception:
        pass


def _rusage_children() -> Any:
    if os.name == "nt":
        return None
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_CHILDREN)
    except Exception:
        return None


def _rusage_delta(before: Any) -> tuple[int, int]:
    if before is None or os.name == "nt":
        return 0, 0
    try:
        import resource

        now = resource.getrusage(resource.RUSAGE_CHILDREN)
        user = max(0.0, now.ru_utime - before.ru_utime)
        system = max(0.0, now.ru_stime - before.ru_stime)
        return int(user * 1000), int(system * 1000)
    except Exception:
        return 0, 0


__all__ = [
    "CONVERSATION_TERMINAL_RESULT_DRAIN",
    "ERR_PROCESS_NOT_STARTED",
    "PROCESS_WAIT_DELAY",
    "ProcessNotStartedError",
    "commandResult",
    "command_result",
    "compactCommand",
    "compact_command",
    "errProcessNotStarted",
    "processWaitDelay",
    "processWriter",
    "runCommand",
    "run_command",
    "sensitiveProcessEnvironmentKey",
    "sensitive_process_environment_key",
    "wait_for_process_terminal_drain",
]
