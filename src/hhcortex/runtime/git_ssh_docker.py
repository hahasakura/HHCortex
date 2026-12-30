"""Docker Git SSH agent relay process management."""

from __future__ import annotations

import asyncio
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .command_binding import DOCKER_GIT_TOOLS_MOUNT
from .git_credential_helper import GIT_SSH_AGENT_RELAY_COMMAND
from .git_workspace_tools import ERR_DOCKER_GIT_TOOLS_MOUNT_MISSING, install_workspace_git_helper

gitSSHAgentRelayCommand = GIT_SSH_AGENT_RELAY_COMMAND

_READY_MARKER = b"\n"
_WAIT_SECONDS = 10.0
_STOP_WAIT_SECONDS = 3.0


@dataclass
class DockerGitSSHRelay:
    dir: str = ""
    serve: Callable[[Any], Any] | None = None
    optional: bool = False


def _attr(obj: Any, *names: str) -> Any:
    for name in names:
        value = getattr(obj, name, None)
        if value is None:
            continue
        if callable(value):
            try:
                value = value()
            except Exception:
                continue
        return value
    return None


def _ctx_error(ctx: Any) -> BaseException | None:
    if ctx is None:
        return None
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return asyncio.CancelledError()
        except Exception:
            pass
    elif bool(cancelled):
        return asyncio.CancelledError()
    return None


def _join_errors(*errors: BaseException | None) -> str:
    parts: list[str] = []
    for err in errors:
        if err is None:
            continue
        text = str(err).strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


def _setup_detail(stderr_data: bytes) -> str:
    if not stderr_data:
        return ""
    try:
        from .conversation_sandbox import conversation_setup_output

        return conversation_setup_output(stderr_data)
    except Exception:
        return stderr_data[-3000:].decode("utf-8", errors="replace").strip()


class _DuplexStream:
    """Blocking duplex view over a Popen stdin/stdout pair for relay.serve."""

    def __init__(self, reader: Any, writer: Any, lock: threading.Lock) -> None:
        self._reader = reader
        self._writer = writer
        self._lock = lock
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        try:
            data = self._reader.read(size)
        except Exception:
            return b""
        return bytes(data or b"")

    def write(self, data: bytes) -> int:
        with self._lock:
            if self.closed:
                raise BrokenPipeError("relay stdin closed")
            try:
                self._writer.write(data)
                self._writer.flush()
            except Exception as exc:
                raise BrokenPipeError(str(exc)) from exc
        return len(data)

    def flush(self) -> None:
        with self._lock:
            try:
                self._writer.flush()
            except Exception:
                pass


async def start_git_ssh_relay(
    ctx: Any, sandbox: Any, relay: DockerGitSSHRelay
) -> Callable[[], None]:
    """Start the in-container SSH agent relay for one Docker sandbox."""
    root = _attr(sandbox, "git_tools_root", "_git_tools_root")
    if not root:
        raise RuntimeError(ERR_DOCKER_GIT_TOOLS_MOUNT_MISSING)
    try:
        await install_workspace_git_helper(ctx, sandbox, str(root))
    except BaseException as exc:
        raise RuntimeError(f"prepare Docker Git SSH relay: {exc}") from exc

    name = _attr(sandbox, "name")
    from .container_command import resolve_container_argv

    argv = resolve_container_argv(
        [
            "docker",
            "exec",
            "-i",
            "--workdir",
            "/",
            str(name or ""),
            DOCKER_GIT_TOOLS_MOUNT + "/bin/agentflow-helper",
            GIT_SSH_AGENT_RELAY_COMMAND,
            relay.dir,
        ]
    )
    try:
        proc = subprocess.Popen(  # noqa: ASYNC220 - relay needs the stdin pipe
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
    except OSError as exc:
        raise RuntimeError(f"start Docker Git SSH relay: {exc}") from exc

    stdin = proc.stdin
    stdout = proc.stdout
    stderr = proc.stderr
    write_lock = threading.Lock()
    stdin_closed = False

    def close_stdin() -> None:
        nonlocal stdin_closed
        with write_lock:
            if stdin_closed:
                return
            stdin_closed = True
            try:
                if stdin is not None:
                    stdin.close()
            except Exception:
                pass

    ready = threading.Event()
    done = threading.Event()
    state: dict[str, Any] = {"relay_err": None, "stderr": b""}

    def stderr_reader() -> None:
        try:
            if stderr is not None:
                state["stderr"] = stderr.read() or b""
        except Exception:
            state["stderr"] = b""

    def relay_worker() -> None:
        relay_err: BaseException | None = None
        try:
            marker = b""
            try:
                if stdout is not None:
                    marker = stdout.read(1) or b""
            except Exception as exc:
                relay_err = exc
            if relay_err is None:
                if marker == _READY_MARKER:
                    ready.set()
                    stream = _DuplexStream(stdout, stdin, write_lock)
                    serve = relay.serve
                    try:
                        if serve is not None:
                            result = serve(stream)
                            if asyncio.iscoroutine(result):
                                asyncio.run(result)
                    except BaseException as exc:
                        relay_err = exc
                else:
                    relay_err = RuntimeError("unexpected Git SSH relay response")
            close_stdin()
            try:
                if stdout is not None:
                    stdout.close()
            except Exception:
                pass
            try:
                code = proc.wait()
            except Exception as exc:
                code = -1
                relay_err = relay_err or exc
            if code != 0 and relay_err is None:
                relay_err = RuntimeError(f"exit status {code}")
            state["relay_err"] = relay_err
        finally:
            done.set()

    stderr_thread = threading.Thread(target=stderr_reader, daemon=True)
    stderr_thread.start()
    worker = threading.Thread(target=relay_worker, daemon=True)
    worker.start()

    stopped = False

    def stop() -> None:
        nonlocal stopped
        if stopped:
            return
        stopped = True
        # Deliver EOF to the helper first so it can remove its Linux socket.
        close_stdin()
        if not done.wait(_STOP_WAIT_SECONDS):
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=_STOP_WAIT_SECONDS)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        done.wait(1.0)
        worker.join(1.0)

    deadline = time.monotonic() + _WAIT_SECONDS
    while True:
        if ready.is_set():
            return stop
        ctx_err = _ctx_error(ctx)
        if ctx_err is not None:
            stop()
            raise ctx_err
        if done.is_set():
            # Ensure stderr has been read before composing the error.
            stderr_thread.join(1.0)
            relay_err = state.get("relay_err")
            err = RuntimeError(_join_errors(relay_err) or "unexpected Git SSH relay response")
            detail = _setup_detail(state.get("stderr") or b"")
            if detail:
                raise RuntimeError(f"start Docker Git SSH relay: {err}: {detail}") from err
            raise RuntimeError(f"start Docker Git SSH relay: {err}") from err
        if time.monotonic() >= deadline:
            stop()
            raise RuntimeError("start Docker Git SSH relay: waiting for the socket timed out")
        await asyncio.sleep(0.01)


startGitSSHRelay = start_git_ssh_relay

__all__ = [
    "GIT_SSH_AGENT_RELAY_COMMAND",
    "DockerGitSSHRelay",
    "gitSSHAgentRelayCommand",
    "startGitSSHRelay",
    "start_git_ssh_relay",
]