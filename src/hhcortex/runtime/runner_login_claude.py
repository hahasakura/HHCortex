"""Claude Code runner login stdin/stdout bridge."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import re
import threading
import time
from typing import Any

from .runner_login_lease import value_after

CLAUDE_LOGIN_MAX_INPUT_LINE = 8 << 20
ClaudeLoginMaxInputLine = CLAUDE_LOGIN_MAX_INPUT_LINE
CLAUDE_LOGIN_READY_TIMEOUT = 20.0
CLAUDE_LOGIN_RENEW_TIMEOUT = 30.0
CLAUDE_LOGIN_MIN_VERSION = (2, 1, 326)


class _ClaudeRenewContext:
    """Small timeout context passed to the sync lease renewal callback."""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.cancelled = False

    def err(self) -> None:
        return None

    def Err(self) -> None:
        return None

    def done(self) -> bool:
        return False

    def Done(self) -> bool:
        return False

    def check(self) -> None:
        return None


class _ScanError(Exception):
    pass


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def _envelope_type(raw: bytes) -> str:
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    value = parsed.get("type")
    if value is None:
        return ""
    if not isinstance(value, str):
        return ""
    return value


def _string_or_empty(mapping: dict[str, Any], key: str) -> str | None:
    if key not in mapping:
        return ""
    value = mapping[key]
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    return value


def _decode_claude_event(line: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(line)
    except (ValueError, RecursionError, TypeError):
        return None
    if parsed is None:
        return {
            "type": "",
            "request_id": "",
            "request": {"subtype": ""},
            "response": {"subtype": "", "request_id": ""},
            "subtype": "",
            "claude_code_version": "",
            "kind": "",
        }
    if not isinstance(parsed, dict):
        return None
    event: dict[str, Any] = {}
    for key in ("type", "request_id", "subtype"):
        value = _string_or_empty(parsed, key)
        if value is None:
            return None
        event[key] = value
    version = _string_or_empty(parsed, "claude_code_version")
    if version is None:
        return None
    event["claude_code_version"] = version
    request_raw = parsed.get("request")
    if request_raw is None:
        request = {}
    elif isinstance(request_raw, dict):
        request = request_raw
    else:
        return None
    request_subtype = _string_or_empty(request, "subtype")
    if request_subtype is None:
        return None
    request_kind = request.get("kind")
    kind = request_kind if isinstance(request_kind, str) else ""
    event["request"] = {"subtype": request_subtype, "kind": kind}
    response_raw = parsed.get("response")
    if response_raw is None:
        response = {}
    elif isinstance(response_raw, dict):
        response = response_raw
    else:
        return None
    response_subtype = _string_or_empty(response, "subtype")
    if response_subtype is None:
        return None
    response_request_id = _string_or_empty(response, "request_id")
    if response_request_id is None:
        return None
    event["response"] = {"subtype": response_subtype, "request_id": response_request_id}
    return event


_VERSION_PATTERN = re.compile(r"^\s*([+-]?\d+)\.\s*([+-]?\d+)\.\s*([+-]?\d+)")


def _parse_claude_version(version: str) -> tuple[int, int, int] | None:
    match = _VERSION_PATTERN.match(version)
    if match is None:
        return None
    try:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _iter_scanner_lines(source: Any, max_line: int) -> Any:
    """Yield bufio.Scanner-style lines, dropping one trailing CR."""
    if source is None:
        return
    if isinstance(source, str):
        stream: Any = io.BytesIO(source.encode("utf-8"))
    elif isinstance(source, (bytes, bytearray)):
        stream = io.BytesIO(bytes(source))
    else:
        stream = source
    read = getattr(stream, "read", None)
    if callable(read):
        pending = bytearray()
        while True:
            chunk = read(65536)
            if chunk is None:
                chunk = b""
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            if not chunk:
                break
            pending.extend(chunk)
            while True:
                index = pending.find(b"\n")
                if index < 0:
                    if len(pending) > max_line:
                        raise _ScanError("token too long")
                    break
                line = bytes(pending[:index])
                del pending[: index + 1]
                if line.endswith(b"\r"):
                    line = line[:-1]
                if len(line) > max_line:
                    raise _ScanError("token too long")
                yield line
        if pending:
            line = bytes(pending)
            if line.endswith(b"\r"):
                line = line[:-1]
            if len(line) > max_line:
                raise _ScanError("token too long")
            yield line
        return
    readline = getattr(stream, "readline", None)
    if not callable(readline):
        raise _ScanError("unsupported input reader")
    while True:
        raw = readline()
        if raw is None:
            break
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not raw:
            break
        if raw.endswith(b"\n"):
            raw = raw[:-1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
        elif raw.endswith(b"\r"):
            raw = raw[:-1]
        if len(raw) > max_line:
            raise _ScanError("token too long")
        yield raw


class claude_login_bridge:
    def __init__(
        self,
        cmd: Any,
        command: Any,
        *,
        stdin: Any = None,
        writer: Any = None,
        proc: Any = None,
    ) -> None:
        self.cmd = cmd
        self.command = command
        self.input: Any = None
        self.proc: Any = proc
        self.writer: Any = writer
        self.reader: Any = None
        if isinstance(cmd, dict):
            if stdin is None and cmd.get("stdin") is not None:
                stdin = cmd.get("stdin")
            if self.proc is None:
                self.proc = cmd.get("proc") or cmd.get("process")
            if self.writer is None:
                self.writer = (
                    cmd.get("writer")
                    or cmd.get("stdin_writer")
                    or cmd.get("proc_stdin")
                )
        elif cmd is not None:
            if stdin is None:
                stdin = getattr(cmd, "stdin", None)
            if self.proc is None:
                self.proc = getattr(cmd, "process", None) or getattr(cmd, "Process", None)
            if self.writer is None:
                self.writer = getattr(cmd, "stdin_writer", None) or getattr(cmd, "writer", None)
        self.input = stdin
        self.buffer = bytearray()
        self.outgoing: list[bytes] = []
        self.written_lines = self.outgoing
        self._writer_closed = False
        self.write_mu = threading.Lock()
        self.input_eof = False
        self.pending_turns = 0
        self.mu = threading.Lock()
        self.err: BaseException | None = None
        self.ready_event = threading.Event()
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        runner_login = getattr(command, "runner_login", None)
        login_id = str(getattr(runner_login, "id", "") or "")
        self.initialize_id = "runner-auth-" + login_id

    def attach(self, proc: Any) -> None:
        self.proc = proc

    Attach = attach

    def set_writer(self, writer: Any) -> None:
        with self.write_mu:
            self.writer = writer
            self._writer_closed = False
            if writer is not None and self.buffer:
                data = bytes(self.buffer)
                self.buffer.clear()
                self._write_bytes_locked(data)

    SetWriter = set_writer

    def _write_bytes_locked(self, data: bytes) -> None:
        if self._writer_closed:
            raise ValueError("writer closed")
        writer = self.writer
        if writer is None:
            self.buffer.extend(data)
            return
        written = writer.write(data)
        if isinstance(written, int) and written != len(data):
            raise OSError("short write")
        flush = getattr(writer, "flush", None)
        if callable(flush):
            flush()

    def send(self, value: Any) -> None:
        raw = _go_json_marshal(value).encode("utf-8")
        self.write_line(raw)

    Send = send

    def write_line(self, raw: bytes) -> None:
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        data = bytes(raw)
        envelope_type = _envelope_type(data)
        with self.write_mu:
            self._write_bytes_locked(data)
            self._write_bytes_locked(b"\n")
            self.outgoing.append(data)
            if envelope_type == "user":
                self.pending_turns += 1

    WriteLine = write_line

    def close_input_if_done(self) -> None:
        if self.input_eof and self.pending_turns == 0 and not self._writer_closed:
            self._writer_closed = True
            writer = self.writer
            if writer is not None:
                close = getattr(writer, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass

    CloseInputIfDone = close_input_if_done

    def fail(self, err: BaseException) -> None:
        if not isinstance(err, BaseException):
            err = RuntimeError(str(err))
        with self.mu:
            if self.err is None:
                self.err = err
        self._kill_process()
        self.ready_event.set()

    Fail = fail

    def _kill_process(self) -> None:
        proc = self.proc
        if proc is None:
            cmd = self.cmd
            if cmd is not None and not isinstance(cmd, dict):
                proc = getattr(cmd, "process", None) or getattr(cmd, "Process", None)
        if proc is None:
            return
        for name in ("kill", "Kill", "terminate", "Terminate"):
            method = getattr(proc, name, None)
            if callable(method):
                try:
                    method()
                except Exception:
                    pass
                return

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._thread = threading.Thread(target=self._run, name="claude-login-bridge", daemon=True)
        self._thread.start()

    Start = start

    def _wait_ready(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while True:
            if self.ready_event.is_set():
                if self.stop_event.is_set():
                    return "stopped"
                if self.result() is not None:
                    return "failed"
                return "ready"
            if self.stop_event.is_set():
                return "stopped"
            if self.result() is not None:
                return "failed"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            time.sleep(min(remaining, 0.02))

    def _run(self) -> None:
        command = self.command
        if bool(getattr(command, "runner_login_initialize", False)):
            try:
                self.send(
                    {
                        "type": "control_request",
                        "request_id": self.initialize_id,
                        "request": {"subtype": "initialize"},
                    }
                )
            except Exception:
                self.fail(ValueError("无法初始化 Claude Code 自动续期接口"))
                return
            status = self._wait_ready(CLAUDE_LOGIN_READY_TIMEOUT)
            if status == "stopped" or status == "failed":
                return
            if status == "timeout":
                self.fail(ValueError("Claude Code 未响应自动续期初始化，请更新 CLI"))
                return
            prompt = str(getattr(command, "runner_login_prompt", "") or "")
            if prompt != "":
                try:
                    self.send(
                        {
                            "type": "user",
                            "session_id": "",
                            "message": {"role": "user", "content": prompt},
                        }
                    )
                except Exception:
                    self.fail(ValueError("无法向 Claude Code 发送任务"))
                    return
        if self.input is not None:
            try:
                for line in _iter_scanner_lines(self.input, CLAUDE_LOGIN_MAX_INPUT_LINE):
                    if self.stop_event.is_set():
                        return
                    try:
                        self.write_line(line)
                    except Exception:
                        return
            except Exception:
                if not self.stop_event.is_set():
                    self.fail(ValueError("Claude Code 输入超过限制或读取失败"))
                return
        with self.write_mu:
            self.input_eof = True
            self.close_input_if_done()

    def _renew_token(self) -> tuple[str | None, bool]:
        context = _ClaudeRenewContext(CLAUDE_LOGIN_RENEW_TIMEOUT)
        lease = getattr(self.command, "runner_login", None)
        if lease is None:
            return None, False
        method = getattr(lease, "renew_claude", None)
        if not callable(method):
            method = getattr(lease, "renewClaude", None)
        if not callable(method):
            return None, False
        try:
            value = method(context)
            if inspect.isawaitable(value):
                value = _run_awaitable_sync(value)
        except Exception:
            return None, False
        return value, True

    def filter(self, line: str) -> bool:
        event = _decode_claude_event(line)
        if event is None:
            return True
        event_type = event.get("type", "")
        if event_type == "result":
            with self.write_mu:
                if self.pending_turns > 0:
                    self.pending_turns -= 1
                self.close_input_if_done()
        if (
            event_type == "system"
            and event.get("subtype", "") == "init"
            and event.get("claude_code_version", "") != ""
        ):
            version = _parse_claude_version(event["claude_code_version"])
            if version is not None:
                major, minor, patch = version
                if major < 2 or (
                    major == 2
                    and (minor < 1 or (minor == 1 and patch < 326))
                ):
                    self.fail(ValueError("Claude Code 自动续期需要 2.1.326 或更新版本，请更新 CLI"))
        if (
            bool(getattr(self.command, "runner_login_initialize", False))
            and event_type == "control_response"
            and event.get("response", {}).get("request_id", "") == self.initialize_id
        ):
            if event.get("response", {}).get("subtype", "") != "success":
                self.fail(ValueError("Claude Code 不支持 Runner 自动续期初始化"))
                return False
            self.ready_event.set()
            return False
        if event_type != "control_request" or event.get("request", {}).get("subtype", "") != "oauth_token_refresh":
            return True
        kind = event.get("request", {}).get("kind", "")
        response: dict[str, Any] = {"accessToken": None}
        if kind == "":
            token, ok = self._renew_token()
            if ok:
                response["accessToken"] = token
            else:
                response["reason"] = "temporarily_unavailable"
        try:
            self.send(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": event.get("request_id", ""),
                        "response": response,
                    },
                }
            )
        except Exception:
            if not self.stop_event.is_set():
                self.fail(ValueError("无法回复 Claude Code 自动续期请求"))
        return False

    Filter = filter

    def close(self) -> None:
        self.stop_event.set()
        with self.write_mu:
            if not self._writer_closed:
                self._writer_closed = True
                writer = self.writer
                if writer is not None:
                    close = getattr(writer, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
            reader = self.reader
            if reader is not None:
                close = getattr(reader, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        source = self.input
        if source is not None:
            close = getattr(source, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        self.ready_event.set()

    Close = close

    def result(self) -> BaseException | None:
        with self.mu:
            return self.err

    Result = result


claudeLoginBridge = claude_login_bridge


def new_claude_login_bridge(cmd: Any, command: Any = None, **kwargs: Any) -> claude_login_bridge:
    return claude_login_bridge(cmd, command, **kwargs)


NewClaudeLoginBridge = new_claude_login_bridge


def _run_awaitable_sync(value: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)
    result: list[Any] = []
    error: list[BaseException] = []

    def runner() -> None:
        try:
            result.append(asyncio.run(value))
        except BaseException as exc:
            error.append(exc)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if error:
        raise error[0]
    return result[0] if result else None


def is_managed_claude(command: Any) -> bool:
    return (
        getattr(command, "provider", "") == "claude-code"
        and getattr(command, "runner_login", None) is not None
        and value_after(list(getattr(command, "argv", None) or []), "--input-format") == "stream-json"
    )


IsManagedClaude = is_managed_claude


__all__ = [
    "CLAUDE_LOGIN_MAX_INPUT_LINE",
    "CLAUDE_LOGIN_MIN_VERSION",
    "CLAUDE_LOGIN_READY_TIMEOUT",
    "CLAUDE_LOGIN_RENEW_TIMEOUT",
    "ClaudeLoginMaxInputLine",
    "IsManagedClaude",
    "NewClaudeLoginBridge",
    "claudeLoginBridge",
    "claude_login_bridge",
    "is_managed_claude",
    "new_claude_login_bridge",
]