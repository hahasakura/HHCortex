"""Transient PTY terminal pool for workspace editing.

Unix-only PTY behavior degrades
to a clear error on platforms without ``pty.fork``; validation and pool
bookkeeping remain usable everywhere.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import datetime as dt
import errno
import inspect
import os
import secrets
import signal
import struct
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .core import RunCredentials
from .managed_files import maybe_await
from .sandbox_docker_orphans import unwrap_sandbox
from .workspace_terminal_sandbox import (
    TERMINAL_SHELL_LAUNCH,
    TerminalCommand,
    sandbox_terminal_cleanup,
    sandbox_terminal_command_with_binding,
    terminal_base_environment,
)

try:
    import fcntl as _fcntl
    import pty as _pty
    import termios as _termios
except ImportError:  # pragma: no cover - Windows
    _fcntl = None
    _pty = None
    _termios = None

TERMINAL_DEFAULT_TTL = 15.0
TERMINAL_INPUT_LIMIT = 32768
TERMINAL_INPUT_TIMEOUT = 2.0
TERMINAL_OUTPUT_LIMIT = 256 * 1024
TERMINAL_OUTPUT_TRUNCATED = b"\r\n[\xe8\xbe\x93\xe5\x87\xba\xe8\xbf\x87\xe5\xa4\x9a\xef\xbc\x8c\xe8\xbe\x83\xe6\x97\xa9\xe5\x86\x85\xe5\xae\xb9\xe5\xb7\xb2\xe7\x9c\x81\xe7\x95\xa5]\r\n"
TERMINAL_SCOPE_LIMIT = 2
TERMINAL_TOTAL_LIMIT = 64

_EXPIRED_MESSAGE = "工作区编辑会话已过期，请重新打开终端"
_LIMIT_MESSAGE = "终端数量已达上限，请先关闭已有终端"
_ACCESS_MESSAGE = "终端已关闭或无权访问"
_INPUT_TOO_LONG_MESSAGE = "终端输入过长"
_INPUT_TIMEOUT_MESSAGE = "终端输入超时，连接已关闭"
_UNKNOWN_OPERATION_MESSAGE = "未知终端操作"
_WORKSPACE_UNAVAILABLE_MESSAGE = "工作区不可用"


@dataclass
class TerminalResult:
    id: str = ""
    data: bytes = b""
    exited: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.data, str):
            self.data = self.data.encode("utf-8")
        elif self.data is None:
            self.data = b""
        else:
            self.data = bytes(self.data)

    def to_wire(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id}
        if self.data:
            payload["data"] = base64.b64encode(self.data).decode("ascii")
        payload["exited"] = bool(self.exited)
        return payload

    @classmethod
    def from_wire(cls, data: Any) -> TerminalResult:
        if not isinstance(data, dict):
            return cls()
        raw = data.get("data")
        if isinstance(raw, str) and raw:
            try:
                decoded = base64.b64decode(raw)
            except Exception:
                decoded = raw.encode("utf-8")
        elif isinstance(raw, (bytes, bytearray)):
            decoded = bytes(raw)
        else:
            decoded = b""
        return cls(
            id=str(data.get("id", "") or ""),
            data=decoded,
            exited=bool(data.get("exited", False)),
        )


@dataclass
class TerminalGitCredentials:
    https: dict[str, Any] = field(default_factory=dict)
    ssh_keys: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.https is None:
            self.https = {}
        if self.ssh_keys is None:
            self.ssh_keys = {}

    @property
    def HTTPS(self) -> dict[str, Any]:
        return self.https

    @property
    def SSHKeys(self) -> dict[str, str]:
        return self.ssh_keys


def _req_get(req: Any, name: str, default: Any = None) -> Any:
    if isinstance(req, dict):
        if name in req:
            return req[name]
        camel = {
            "expires_at": "expiresAt",
        }.get(name, name)
        return req.get(camel, default)
    return getattr(req, name, default)


def _parse_expires(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if text in ("", "0001-01-01T00:00:00Z"):
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(text)
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        if value == 0:
            return None
        parsed = dt.datetime.fromtimestamp(float(value), tz=dt.UTC)
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    if parsed.year <= 1:
        return None
    return parsed.astimezone(dt.UTC)


def terminal_ttl(req: Any) -> float:
    ttl = TERMINAL_DEFAULT_TTL
    expires = _parse_expires(_req_get(req, "expires_at", None))
    if expires is not None:
        now = dt.datetime.now(tz=dt.UTC)
        left = (expires - now).total_seconds() - 1.0
        if left <= 0:
            raise RuntimeError(_EXPIRED_MESSAGE)
        ttl = min(ttl, left)
    return ttl


terminalTTL = terminal_ttl


def _terminal_size_tuple(req: Any) -> tuple[int, int]:
    cols = _req_get(req, "cols", 0)
    rows = _req_get(req, "rows", 0)
    try:
        cols = int(cols or 0)
    except (TypeError, ValueError):
        cols = 0
    try:
        rows = int(rows or 0)
    except (TypeError, ValueError):
        rows = 0
    if cols < 20 or cols > 500:
        cols = 100
    if rows < 5 or rows > 200:
        rows = 30
    return cols, rows


def terminal_size(req: Any) -> dict[str, int]:
    cols, rows = _terminal_size_tuple(req)
    return {"Cols": cols, "Rows": rows, "X": 0, "Y": 0}


terminalSize = terminal_size


@dataclass
class _OpenSpec:
    argv: list[str]
    environment: list[str]
    cwd: str = ""


def _open_spec_from(value: Any) -> _OpenSpec:
    if isinstance(value, _OpenSpec):
        return value
    if isinstance(value, TerminalCommand):
        return _OpenSpec(
            argv=list(value.argv),
            environment=list(value.environment),
            cwd=str(value.cwd or ""),
        )
    if isinstance(value, dict):
        argv = value.get("argv")
        if argv is None:
            argv = value.get("args") or []
        env = value.get("env")
        if env is None:
            env = value.get("environment")
        if isinstance(env, dict):
            env_list = [f"{key}={val}" for key, val in env.items()]
        else:
            env_list = [str(item) for item in (env or [])]
        return _OpenSpec(
            argv=[str(item) for item in argv],
            environment=env_list,
            cwd=str(value.get("cwd") or value.get("dir") or ""),
        )
    argv = getattr(value, "argv", None)
    if argv is None:
        argv = getattr(value, "args", None) or []
    env = getattr(value, "environment", None)
    if env is None:
        env = getattr(value, "env", None) or []
    if isinstance(env, dict):
        env_list = [f"{key}={val}" for key, val in env.items()]
    else:
        env_list = [str(item) for item in env]
    return _OpenSpec(
        argv=[str(item) for item in argv],
        environment=env_list,
        cwd=str(getattr(value, "cwd", "") or ""),
    )


def _env_list_to_map(entries: list[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for item in entries:
        key, sep, value = str(item).partition("=")
        if sep and key != "":
            env[key] = value
    return env


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    if _fcntl is None or _termios is None:
        raise RuntimeError("terminal PTY is unavailable on this platform")
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    _fcntl.ioctl(fd, _termios.TIOCSWINSZ, winsize)


def _get_foreground_pgrp(fd: int) -> int:
    if _fcntl is None or _termios is None:
        return 0
    try:
        raw = _fcntl.ioctl(fd, _termios.TIOCGPGRP, struct.pack("i", 0))
        return int(struct.unpack("i", raw[:4])[0])
    except Exception:
        return 0


class _WorkspaceTerminal:
    def __init__(
        self,
        scope: str,
        fd: int,
        pid: int,
        home: str,
        release: Any,
    ) -> None:
        self.scope = scope
        self.fd = fd
        self.pid = pid
        self.home = home
        self.output = bytearray()
        self.exited = False
        self.timer: threading.Timer | None = None
        self.done = threading.Event()
        self.release = release
        self._mu = threading.RLock()
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._fd_closed = False
        self._released = False

    def stop_timer(self) -> None:
        timer = self.timer
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def reset_timer(self, ttl: float, pool: TerminalPool, id: str) -> None:
        timer = threading.Timer(ttl, lambda: pool.close(id))
        timer.daemon = True
        old = self.timer
        self.timer = timer
        if old is not None:
            try:
                old.cancel()
            except Exception:
                pass
        timer.start()

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            fg = 0
            if self.fd >= 0 and not self._fd_closed:
                fg = _get_foreground_pgrp(self.fd)
                try:
                    os.killpg(self.pid, signal.SIGHUP)
                except Exception:
                    pass
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self._fd_closed = True
                self.fd = -1
                time.sleep(0.1)
                if fg > 0:
                    try:
                        os.killpg(fg, signal.SIGKILL)
                    except Exception:
                        pass
                try:
                    os.killpg(self.pid, signal.SIGKILL)
                except Exception:
                    pass
            release = self.release
            if release is not None and not self._released:
                self._released = True
                try:
                    release()
                except Exception:
                    pass
            try:
                from .workspace_terminal_sandbox import remove_terminal_home

                remove_terminal_home(self.home)
            except Exception:
                pass

    def read_output(self) -> bytes:
        with self._mu:
            data = bytes(self.output)
            self.output.clear()
            return data

    def append_output(self, chunk: bytes) -> None:
        with self._mu:
            if len(self.output) + len(chunk) > TERMINAL_OUTPUT_LIMIT:
                self.output.clear()
                self.output.extend(TERMINAL_OUTPUT_TRUNCATED)
            self.output.extend(chunk)

    def write(self, data: bytes, timeout: float) -> BaseException | None:
        if self.fd < 0 or self._fd_closed:
            return RuntimeError("file already closed")
        fd = self.fd
        result: dict[str, BaseException | None] = {"err": None}
        finished = threading.Event()

        def writer() -> None:
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, bytes(view))
                    if written <= 0:
                        break
                    view = view[written:]
            except BaseException as exc:
                result["err"] = exc
            finally:
                finished.set()

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        if not finished.wait(timeout):
            return RuntimeError("timeout")
        return result["err"]

    def resize(self, cols: int, rows: int) -> BaseException | None:
        if self.fd < 0 or self._fd_closed:
            return RuntimeError("file already closed")
        try:
            _set_winsize(self.fd, cols, rows)
        except BaseException as exc:
            return exc
        return None


def _start_pty(
    spec: _OpenSpec, cols: int, rows: int
) -> tuple[int, int]:
    if _pty is None or not hasattr(os, "fork"):
        raise RuntimeError("terminal PTY is not supported on this platform")
    env_map = _env_list_to_map(spec.environment)
    pid, fd = os.forkpty()
    if pid == 0:  # pragma: no cover - child process
        try:
            if spec.cwd:
                os.chdir(spec.cwd)
            if spec.argv:
                os.execvpe(spec.argv[0], spec.argv, env_map)
        except BaseException:
            pass
        os._exit(127)
    try:
        _set_winsize(fd, cols, rows)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
        raise
    return pid, fd


class TerminalPool:
    def __init__(self) -> None:
        self.mu = threading.RLock()
        self.sessions: dict[str, _WorkspaceTerminal] = {}

    async def handle(
        self,
        root: str,
        scope: str,
        req: Any,
        release: Any = None,
    ) -> TerminalResult:
        def open_command() -> tuple[_OpenSpec, str]:
            try:
                os.stat(root)
            except OSError:
                raise RuntimeError(_WORKSPACE_UNAVAILABLE_MESSAGE) from None
            if not os.path.isdir(root):
                raise RuntimeError(_WORKSPACE_UNAVAILABLE_MESSAGE)
            home = tempfile.mkdtemp(prefix="agentflow-terminal-home-")
            spec = _OpenSpec(
                argv=["/bin/sh", "-c", TERMINAL_SHELL_LAUNCH],
                environment=terminal_base_environment(home),
                cwd=root,
            )
            return spec, home

        return await self._handle(scope, req, release, open_command)

    Handle = handle

    async def handle_sandbox(
        self,
        ctx: Any,
        sandbox: Any,
        scope: str,
        req: Any,
        release: Any = None,
    ) -> TerminalResult:
        return await self.handle_sandbox_with_git(
            ctx, sandbox, scope, req, release, TerminalGitCredentials()
        )

    HandleSandbox = handle_sandbox

    async def handle_sandbox_with_git(
        self,
        ctx: Any,
        sandbox: Any,
        scope: str,
        req: Any,
        release: Any = None,
        credentials: TerminalGitCredentials | None = None,
    ) -> TerminalResult:
        creds = credentials if credentials is not None else TerminalGitCredentials()
        operation = _req_get(req, "operation", "")
        if operation != "open":
            return await self._handle(scope, req, None, None)
        terminal_ttl(req)

        release_fn = release

        def reserve() -> Any:
            inner = unwrap_sandbox(sandbox)
            reserve_fn = getattr(inner, "reserve_terminal", None)
            if not callable(reserve_fn):
                reserve_fn = getattr(inner, "reserveTerminal", None)
            if not callable(reserve_fn):
                return None
            return reserve_fn()

        reserve_result = reserve()
        if inspect.isawaitable(reserve_result):
            reserve_result = await reserve_result
        reserve_release = reserve_result if callable(reserve_result) else None

        async def release_reservation() -> None:
            if callable(reserve_release):
                result = reserve_release()
                if inspect.isawaitable(result):
                    await result

        ssh_stops: list[Any] = []
        stopped_ssh = False

        def stop_ssh() -> None:
            nonlocal stopped_ssh
            if stopped_ssh:
                return
            stopped_ssh = True
            for stop in reversed(ssh_stops):
                if callable(stop):
                    try:
                        result = stop()
                        if inspect.isawaitable(result):
                            close = getattr(result, "close", None)
                            if callable(close):
                                close()
                    except Exception:
                        pass

        bind_cmd = None
        ssh_keys = getattr(creds, "ssh_keys", None) or {}
        if ssh_keys and sandbox is not None:
            from .git_ssh import bind_terminal_git_ssh

            async def _bind(command: Any) -> BaseException | None:
                stop, err = await bind_terminal_git_ssh(
                    ctx, sandbox, command, ssh_keys
                )
                if err is not None:
                    return err
                ssh_stops.append(stop)
                return None

            bind_cmd = _bind

        try:
            cmd, home = await sandbox_terminal_command_with_binding(
                ctx, sandbox, getattr(creds, "https", None) or {}, bind_cmd
            )
        except BaseException:
            stop_ssh()
            await release_reservation()
            raise

        released_owned = False
        owned_lock = threading.Lock()

        def owned_release() -> None:
            nonlocal released_owned
            with owned_lock:
                if released_owned:
                    return
                released_owned = True
            stop_ssh()
            sandbox_terminal_cleanup(sandbox, home)
            if callable(reserve_release):
                try:
                    result = reserve_release()
                    if inspect.isawaitable(result):
                        close = getattr(result, "close", None)
                        if callable(close):
                            close()
                except Exception:
                    pass
            try:
                result = release_fn() if callable(release_fn) else None
                if inspect.isawaitable(result):
                    close = getattr(result, "close", None)
                    if callable(close):
                        close()
            except Exception:
                pass

        def open_command() -> tuple[_OpenSpec, str]:
            return _open_spec_from(cmd), home

        try:
            result = await self._handle(scope, req, owned_release, open_command)
        except BaseException:
            stop_ssh()
            sandbox_terminal_cleanup(sandbox, home)
            try:
                from .workspace_terminal_sandbox import remove_terminal_home

                remove_terminal_home(home)
            except Exception:
                pass
            await release_reservation()
            raise
        return result

    HandleSandboxWithGit = handle_sandbox_with_git

    async def _handle(
        self,
        scope: str,
        req: Any,
        release: Any,
        open_command: Any,
    ) -> TerminalResult:
        with self.mu:
            ttl = terminal_ttl(req)
            operation = _req_get(req, "operation", "")
            req_id = str(_req_get(req, "id", "") or "")
            if operation == "open":
                count = sum(
                    1 for session in self.sessions.values() if session.scope == scope
                )
                if (
                    count >= TERMINAL_SCOPE_LIMIT
                    or len(self.sessions) >= TERMINAL_TOTAL_LIMIT
                ):
                    raise RuntimeError(_LIMIT_MESSAGE)
                opened = open_command()
                if inspect.isawaitable(opened):
                    opened = await opened
                spec_value, home = opened
                spec = _open_spec_from(spec_value)
                try:
                    random_bytes = secrets.token_bytes(24)
                except BaseException:
                    try:
                        from .workspace_terminal_sandbox import remove_terminal_home

                        remove_terminal_home(home)
                    except Exception:
                        pass
                    raise
                cols, rows = _terminal_size_tuple(req)
                try:
                    pid, fd = _start_pty(spec, cols, rows)
                except BaseException:
                    try:
                        from .workspace_terminal_sandbox import remove_terminal_home

                        remove_terminal_home(home)
                    except Exception:
                        pass
                    raise
                id_value = random_bytes.hex()
                session = _WorkspaceTerminal(scope, fd, pid, home, release)
                self.sessions[id_value] = session
                session.reset_timer(ttl, self, id_value)

                def reader() -> None:
                    try:
                        while True:
                            try:
                                chunk = os.read(fd, 8192)
                            except OSError:
                                break
                            if not chunk:
                                break
                            session.append_output(chunk)
                    finally:
                        session.done.set()

                def waiter() -> None:
                    try:
                        os.waitpid(pid, 0)
                    except OSError:
                        pass
                    with session._mu:
                        session.exited = True
                    session.stop()

                threading.Thread(target=reader, daemon=True).start()
                threading.Thread(target=waiter, daemon=True).start()
                return TerminalResult(id=id_value)

            session = self.sessions.get(req_id)
            if session is None or session.scope != scope:
                raise RuntimeError(_ACCESS_MESSAGE)
            session.reset_timer(ttl, self, req_id)
            if operation == "read":
                data = session.read_output()
                with session._mu:
                    exited = bool(session.exited)
                result = TerminalResult(id=req_id, data=data, exited=exited)
                if result.exited:
                    if session.done.is_set():
                        self.sessions.pop(req_id, None)
                        session.stop_timer()
                    else:
                        result.exited = False
                return result
            if operation == "input":
                raw_data = _req_get(req, "data", "")
                if isinstance(raw_data, bytes):
                    encoded = raw_data
                    payload_text = raw_data.decode("utf-8", errors="replace")
                else:
                    payload_text = str(raw_data or "")
                    encoded = payload_text.encode("utf-8")
                if len(encoded) > TERMINAL_INPUT_LIMIT:
                    raise RuntimeError(_INPUT_TOO_LONG_MESSAGE)
                error = session.write(encoded, TERMINAL_INPUT_TIMEOUT)
                if error is not None:
                    if isinstance(error, TimeoutError) or str(error) == "timeout":
                        session.stop()
                        raise RuntimeError(_INPUT_TIMEOUT_MESSAGE) from None
                    raise error
                del payload_text
            elif operation == "resize":
                cols, rows = _terminal_size_tuple(req)
                error = session.resize(cols, rows)
                if error is not None:
                    raise error
            elif operation == "close":
                self.sessions.pop(req_id, None)
                session.stop_timer()
                session.stop()
            else:
                raise RuntimeError(_UNKNOWN_OPERATION_MESSAGE)
            return TerminalResult(id=req_id)

    def close(self, id: str) -> None:
        with self.mu:
            session = self.sessions.pop(id, None)
            if session is not None:
                session.stop()

    def close_scope(self, scope: str) -> None:
        with self.mu:
            for key in [
                key
                for key, session in self.sessions.items()
                if session.scope == scope
            ]:
                session = self.sessions.pop(key)
                session.stop_timer()
                session.stop()

    CloseScope = close_scope

    def active(self) -> bool:
        with self.mu:
            return bool(self.sessions)

    Active = active

    def has_scope(self, scope: str) -> bool:
        with self.mu:
            return any(session.scope == scope for session in self.sessions.values())

    HasScope = has_scope

    def has_run_scope(self, run_id: str) -> bool:
        with self.mu:
            prefix = run_id + ":"
            return any(
                session.scope.startswith(prefix)
                for session in self.sessions.values()
            )

    HasRunScope = has_run_scope


__all__ = [
    "TERMINAL_DEFAULT_TTL",
    "TERMINAL_INPUT_LIMIT",
    "TERMINAL_INPUT_TIMEOUT",
    "TERMINAL_OUTPUT_LIMIT",
    "TerminalGitCredentials",
    "TerminalPool",
    "TerminalResult",
    "terminalSize",
    "terminalTTL",
    "terminal_size",
    "terminal_ttl",
]
_ = (
    asyncio,
    dataclasses,
    errno,
    sys,
    RunCredentials,
    maybe_await,
)