"""Handover, worker-handler, and entrypoint tests for hhcortex.cli.agentflow."""

from __future__ import annotations

import asyncio
import datetime
import io
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hhcortex.cli import agentflow

ENV_KEYS = (
    "AGENTFLOW_AUTH_REQUIRED",
    "AGENTFLOW_CREDENTIAL_KEYS",
    "AGENTFLOW_DRAIN_TIMEOUT",
    "AGENTFLOW_LISTEN_FD",
    "AGENTFLOW_READY_FD",
    "AGENTFLOW_SESSION_SECRET",
    "NOTIFY_SOCKET",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


class FakeHandle:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.closed = False
        self.close_count = 0

    def fileno(self) -> int:
        return self.fd

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


class FakeProcess:
    def __init__(
        self,
        pid: int = 4242,
        *,
        wait_event: threading.Event | None = None,
        wait_error: BaseException | None = None,
        wait_result: int = 0,
    ) -> None:
        self.pid = pid
        self.wait_event = wait_event
        self.wait_error = wait_error
        self.wait_result = wait_result
        self.kill_count = 0
        self.killed = threading.Event()

    def kill(self) -> None:
        self.kill_count += 1
        self.killed.set()

    def wait(self) -> int:
        if self.wait_event is not None:
            self.wait_event.wait(5.0)
        if self.wait_error is not None:
            raise self.wait_error
        return self.wait_result


class ProcessNoWait:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.kill_count = 0

    def kill(self) -> None:
        self.kill_count += 1


class ListenerWithFile:
    def __init__(self, handle: FakeHandle, *, fail: Exception | None = None) -> None:
        self._handle = handle
        self._fail = fail
        self.file_calls = 0

    def File(self) -> FakeHandle:
        self.file_calls += 1
        if self._fail is not None:
            raise self._fail
        return self._handle


class ListenerWithoutFile:
    pass


class ListenerNoFD:
    def File(self) -> Any:
        return object()


def _pair_factory(
    ready_r: FakeHandle,
    ready_w: FakeHandle,
) -> Callable[[], tuple[FakeHandle, FakeHandle]]:
    return lambda: (ready_r, ready_w)


def _make_success_hooks(
    *,
    listener_handle: FakeHandle | None = None,
    proc: ProcessNoWait | None = None,
) -> dict[str, Any]:
    listener_handle = listener_handle if listener_handle is not None else FakeHandle(100)
    ready_r = FakeHandle(101)
    ready_w = FakeHandle(102)
    started: list[ProcessNoWait] = []
    recorded: dict[str, Any] = {}

    def pipe_factory() -> tuple[FakeHandle, FakeHandle]:
        return ready_r, ready_w

    def start_process(
        argv: list[str],
        *,
        env: dict[str, str],
        pass_fds: tuple[int, ...],
        stdout: Any,
        stderr: Any,
    ) -> ProcessNoWait:
        recorded["argv"] = list(argv)
        recorded["env"] = dict(env)
        recorded["pass_fds"] = tuple(pass_fds)
        recorded["stdout"] = stdout
        recorded["stderr"] = stderr
        process = proc or ProcessNoWait()
        started.append(process)
        return process

    return {
        "pipe_factory": pipe_factory,
        "start_process": start_process,
        "recorded": recorded,
        "listener_handle": listener_handle,
        "ready_r": ready_r,
        "ready_w": ready_w,
        "started": started,
    }


def test_handover_success_passes_listener_and_readiness() -> None:
    listener_handle = FakeHandle(100)
    listener = ListenerWithFile(listener_handle)
    proc = ProcessNoWait(pid=77)
    hooks = _make_success_hooks(listener_handle=listener_handle, proc=proc)
    env = {
        "AGENTFLOW_LISTEN_FD": "9",
        "AGENTFLOW_READY_FD": "10",
        "PRESERVED": "yes",
    }
    out = io.StringIO()
    err = io.StringIO()
    result = agentflow.handover(
        listener,
        datetime.timedelta(seconds=5),
        pipe_factory=hooks["pipe_factory"],
        start_process=lambda argv, **kw: hooks["start_process"](argv, **kw),
        executable="/opt/agentflow",
        read_ready=lambda _handle: b"ready\n",
        stdout=out,
        stderr=err,
        env=env,
        argv=["/old/agentflow", "-role=api"],
    )

    assert isinstance(result, ProcessNoWait)
    assert result is proc
    recorded = hooks["recorded"]
    assert recorded["argv"] == ["/opt/agentflow", "-role=api"]
    assert recorded["env"]["AGENTFLOW_LISTEN_FD"] == "100"
    assert recorded["env"]["AGENTFLOW_READY_FD"] == "102"
    assert recorded["env"]["PRESERVED"] == "yes"
    assert recorded["pass_fds"] == (100, 102)
    assert recorded["stdout"] is out
    assert recorded["stderr"] is err
    assert listener_handle.closed
    assert hooks["ready_r"].closed
    assert hooks["ready_w"].closed
    assert proc.kill_count == 0


def test_handover_argv_variants_and_sys_argv_default(monkeypatch: pytest.MonkeyPatch) -> None:
    argv_seen: list[list[str]] = []

    def start_process(argv: list[str], **_kwargs: Any) -> ProcessNoWait:
        argv_seen.append(list(argv))
        return ProcessNoWait()

    for supplied, expected in (
        (None, ["/opt/agentflow", "-role=api"]),
        ([], ["/opt/agentflow"]),
        (["-role=worker"], ["/opt/agentflow", "-role=worker"]),
        (["/usr/bin/old", "-role=all"], ["/opt/agentflow", "-role=all"]),
    ):
        ready_r = FakeHandle(101)
        ready_w = FakeHandle(102)
        if supplied is None:
            monkeypatch.setattr(sys, "argv", ["/old/agentflow", "-role=api"])
        result = agentflow.handover(
            ListenerWithFile(FakeHandle(100)),
            "50ms",
            pipe_factory=_pair_factory(ready_r, ready_w),
            start_process=start_process,
            executable="/opt/agentflow",
            read_ready=lambda: b"ready\n",
            argv=supplied,
        )
        assert result is not None
        assert argv_seen[-1] == expected


def test_handover_listener_errors() -> None:
    with pytest.raises(agentflow.HandoverError, match="cannot be inherited"):
        agentflow.handover(ListenerWithoutFile(), 1.0)
    with pytest.raises(agentflow.HandoverError, match="dup listener: dup failed"):
        agentflow.handover(ListenerWithFile(FakeHandle(1), fail=OSError("dup failed")), 1.0)
    with pytest.raises(agentflow.HandoverError, match="cannot be inherited"):
        agentflow.handover(ListenerNoFD(), 1.0)


def test_handover_resolve_executable_and_pipe_and_start_errors() -> None:
    listener_handle = FakeHandle(100)
    listener = ListenerWithFile(listener_handle)
    with pytest.raises(agentflow.HandoverError, match="resolve executable: executable path is empty"):
        agentflow.handover(listener, 1.0, executable="")
    assert listener_handle.closed

    listener_handle = FakeHandle(100)
    listener = ListenerWithFile(listener_handle)

    def broken_pipe() -> Any:
        raise OSError("pipe failed")

    with pytest.raises(agentflow.HandoverError, match="pipe failed"):
        agentflow.handover(listener, 1.0, executable="/bin/x", pipe_factory=broken_pipe)
    assert listener_handle.closed

    listener_handle = FakeHandle(100)
    ready_r = FakeHandle(101)
    ready_w = FakeHandle(102)

    def broken_start(_argv: list[str], **_kwargs: Any) -> Any:
        raise OSError("exec denied")

    with pytest.raises(agentflow.HandoverError, match="start successor /bin/x: exec denied"):
        agentflow.handover(
            ListenerWithFile(listener_handle),
            "1s",
            pipe_factory=_pair_factory(ready_r, ready_w),
            start_process=broken_start,
            executable="/bin/x",
        )
    assert listener_handle.closed
    assert ready_r.closed
    assert ready_w.closed


def test_handover_readiness_failures_kill_successor() -> None:
    class _Exit(Exception):
        pass

    def run_case(data: Any, *, timeout: Any = "2s") -> tuple[agentflow.HandoverError, FakeProcess]:
        wait_event = threading.Event()
        proc = FakeProcess(pid=555, wait_event=wait_event)
        ready_r = FakeHandle(101)
        ready_w = FakeHandle(102)
        try:
            with pytest.raises(agentflow.HandoverError) as excinfo:
                agentflow.handover(
                    ListenerWithFile(FakeHandle(100)),
                    timeout,
                    pipe_factory=_pair_factory(ready_r, ready_w),
                    start_process=lambda _argv, **_kwargs: proc,
                    executable="/bin/x",
                    read_ready=data,
                )
            return excinfo.value, proc
        finally:
            wait_event.set()

    error, proc = run_case(lambda _handle: b"")
    assert "successor pid 555 did not report ready: empty readiness signal" in str(error)
    assert proc.kill_count == 1

    def read_error(_handle: Any) -> bytes:
        raise OSError("pipe broke")

    error, proc = run_case(read_error)
    assert "successor pid 555 did not report ready: pipe broke" in str(error)
    assert proc.kill_count == 1

    def read_raised() -> bytes:
        raise _Exit("exit status 1")

    error, proc = run_case(read_raised)
    assert "successor pid 555 did not report ready: exit status 1" in str(error)
    assert proc.kill_count == 1


def test_handover_successor_exits_before_ready() -> None:
    read_release = threading.Event()
    wait_event = threading.Event()
    wait_event.set()

    class _Exited(Exception):
        pass

    proc = FakeProcess(pid=88, wait_event=wait_event, wait_error=_Exited("exit status 1"))
    ready_r = FakeHandle(101)
    ready_w = FakeHandle(102)

    def blocking_ready() -> bytes:
        read_release.wait(5.0)
        return b""

    try:
        with pytest.raises(agentflow.HandoverError, match="successor exited before ready: exit status 1"):
            agentflow.handover(
                ListenerWithFile(FakeHandle(100)),
                "2s",
                pipe_factory=_pair_factory(ready_r, ready_w),
                start_process=lambda _argv, **_kwargs: proc,
                executable="/bin/x",
                read_ready=blocking_ready,
            )
    finally:
        read_release.set()
    assert proc.kill_count == 0


def test_handover_timeout_kills_successor_and_formats_duration() -> None:
    read_release = threading.Event()
    wait_event = threading.Event()
    proc = FakeProcess(pid=99, wait_event=wait_event)
    ready_r = FakeHandle(101)
    ready_w = FakeHandle(102)

    def blocking_ready() -> bytes:
        read_release.wait(5.0)
        return b"ready\n"

    try:
        with pytest.raises(agentflow.HandoverError) as excinfo:
            agentflow.handover(
                ListenerWithFile(FakeHandle(100)),
                "25ms",
                pipe_factory=_pair_factory(ready_r, ready_w),
                start_process=lambda _argv, **_kwargs: proc,
                executable="/bin/x",
                read_ready=blocking_ready,
            )
    finally:
        read_release.set()
        wait_event.set()
    assert "successor pid 99 not ready within 25ms" in str(excinfo.value)
    assert proc.kill_count == 1

    read_release.clear()
    wait_event.clear()
    proc = FakeProcess(pid=98, wait_event=wait_event)
    ready_r = FakeHandle(101)
    ready_w = FakeHandle(102)
    try:
        with pytest.raises(agentflow.HandoverError, match="not ready within 0s"):
            agentflow.handover(
                ListenerWithFile(FakeHandle(100)),
                datetime.timedelta(0),
                pipe_factory=_pair_factory(ready_r, ready_w),
                start_process=lambda _argv, **_kwargs: proc,
                executable="/bin/x",
                read_ready=blocking_ready,
            )
    finally:
        read_release.set()
        wait_event.set()


def test_without_handover_env_variants() -> None:
    env = {"AGENTFLOW_LISTEN_FD": "3", "AGENTFLOW_READY_FD": "4", "A": "1"}
    assert agentflow.without_handover_env(env) == {"A": "1"}
    entries = [
        "AGENTFLOW_LISTEN_FD=3",
        "AGENTFLOW_READY_FD=4",
        "AGENTFLOW_LISTEN_FD_EXTRA=5",
        "PATH=/bin",
    ]
    assert agentflow.without_handover_env(entries) == [
        "AGENTFLOW_LISTEN_FD_EXTRA=5",
        "PATH=/bin",
    ]
    assert agentflow.without_handover_env(tuple(entries)) == (
        "AGENTFLOW_LISTEN_FD_EXTRA=5",
        "PATH=/bin",
    )


def test_predecessor_gate_tracks_ppid() -> None:
    state = {"ppid": 500}

    def getter() -> int:
        return state["ppid"]

    gate = agentflow.predecessor_exited(getter, interval=0.01)
    assert isinstance(gate, agentflow.PredecessorGate)
    assert gate.done() is False
    assert gate.is_set() is False

    async def scenario() -> None:
        with pytest.raises(TimeoutError):
            await gate.wait(timeout=0.03)
        state["ppid"] = 600
        assert gate.done() is True
        await gate.wait(timeout=0.5)

    asyncio.run(scenario())

    explicit = agentflow.PredecessorGate(getter, interval=0.01, initial_ppid=999)
    assert explicit.done() is True


def test_main_browser_image_branch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    def fake_image(ctx: Any) -> str:
        assert isinstance(ctx, agentflow.SignalCancelContext)
        assert agentflow.ctx_cancelled(ctx) is False
        return "agentflow-browser:latest"

    monkeypatch.setattr(agentflow, "ensure_browser_image", fake_image)
    assert agentflow.main(["-browser-image"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "agentflow-browser:latest\n"

    def failing_image(_ctx: Any) -> Any:
        raise RuntimeError("docker unavailable")

    monkeypatch.setattr(agentflow, "ensure_browser_image", failing_image)
    assert agentflow.main(["-browser-image"]) == 1
    assert "docker unavailable" in capsys.readouterr().err


def test_main_credential_action_skips_session_secret(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    captured_options: list[agentflow.AgentflowOptions] = []

    def fake_run(options: agentflow.AgentflowOptions) -> int:
        captured_options.append(options)
        return 0

    monkeypatch.setattr(agentflow, "run", fake_run)
    assert agentflow.main(["-credential-action=status"]) == 0
    assert captured_options[-1].credential_action == "status"
    assert capsys.readouterr().err == ""