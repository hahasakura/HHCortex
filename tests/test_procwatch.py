"""Tests use the current Python interpreter so they run on every platform without a POSIX ``sh``."""

from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

from hhcortex import procwatch


def py(script: str):
    return procwatch.command_builder([sys.executable, "-c", script])


class Recorder:
    def __init__(self) -> None:
        self.events: list[procwatch.Event] = []

    def observe(self, event: procwatch.Event) -> None:
        self.events.append(event)

    def kinds(self) -> list[str]:
        return [event.kind for event in self.events]

    def last(self) -> procwatch.Event:
        return self.events[-1]


COUNTERS = r"""
import sys
sys.stderr.write('Cloning into .\n')
for i in (10, 50, 100):
    sys.stderr.write('Receiving objects: %s%% (1/1)\r' % i)
sys.stderr.write('\nResolving deltas: 100%\n')"""


async def test_run_reports_lifecycle_and_collapses_redrawn_counters():
    rec = Recorder()
    with procwatch.with_observer(rec.observe):
        tail = await procwatch.run(
            py(COUNTERS), procwatch.Options(stage="clone", label="克隆仓库 web", stall=60)
        )
    assert tail == "Cloning into .\nReceiving objects: 100% (1/1)\nResolving deltas: 100%"
    assert rec.kinds() == [procwatch.STARTED, procwatch.PROGRESS, procwatch.COMPLETED]
    event = rec.events[1]
    assert event.stage == "clone"
    assert event.message == "克隆仓库 web：Cloning into ."


async def test_run_keeps_only_the_tail_of_failing_output():
    rec = Recorder()
    script = (
        "import sys\n"
        "for i in range(1, 501):\n"
        "    print('line %d secret-token' % i)\n"
        "sys.stdout.flush()\n"
        "raise SystemExit(3)\n"
    )
    with procwatch.with_observer(rec.observe), pytest.raises(procwatch.ProcessError) as excinfo:
        await procwatch.run(
            py(script),
            procwatch.Options(
                stage="image",
                label="构建沙箱镜像",
                redact=lambda line: line.replace("secret-token", "***"),
            ),
        )
    err = excinfo.value
    assert "exit status 3" in str(err)
    assert not procwatch.stopped(err)
    lines = err.tail.split("\n")
    assert len(lines) == procwatch.TAIL_LINES
    assert lines[0] == "line 481 ***"
    assert lines[-1] == "line 500 ***"
    assert "secret-token" not in err.tail
    last = rec.last()
    assert last.kind == procwatch.FAILED
    assert "构建沙箱镜像 失败" in last.message
    assert last.message.endswith("line 500 ***")


async def test_run_kills_a_command_that_stops_printing():
    rec = Recorder()
    script = "import sys, time\nprint('connecting', flush=True)\ntime.sleep(60)\n"
    started = time.monotonic()
    with procwatch.with_observer(rec.observe), pytest.raises(procwatch.StoppedError) as excinfo:
        await procwatch.run(
            py(script),
            procwatch.Options(
                stage="clone",
                label="克隆仓库 web",
                stall=0.3,
                stall_env="AGENTFLOW_GIT_CLONE_STALL_TIMEOUT",
            ),
        )
    assert time.monotonic() - started < 5
    err = excinfo.value
    assert "没有任何输出" in str(err) and "AGENTFLOW_GIT_CLONE_STALL_TIMEOUT" in str(err)
    assert procwatch.stopped(err)
    last = rec.last()
    assert last.kind == procwatch.FAILED and "connecting" in last.message


async def test_run_keeps_a_slow_command_that_keeps_printing():
    script = (
        "import time\n"
        "for i in range(1, 9):\n"
        "    print('Receiving objects: %d%%' % (i * 10), flush=True)\n"
        "    time.sleep(0.1)\n"
    )
    tail = await procwatch.run(py(script), procwatch.Options(label="克隆仓库", stall=0.3))
    assert tail == "Receiving objects: 80%"


async def test_run_stops_at_the_total_timeout():
    script = "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.05)\n"
    with pytest.raises(procwatch.StoppedError) as excinfo:
        await procwatch.run(
            py(script),
            procwatch.Options(
                label="构建沙箱镜像", stall=60, timeout=0.3, timeout_env="AGENTFLOW_DOCKER_BUILD_TIMEOUT"
            ),
        )
    err = excinfo.value
    assert "超过 300ms 仍未完成" in str(err)
    assert "AGENTFLOW_DOCKER_BUILD_TIMEOUT" in str(err)
    assert procwatch.stopped(err)


async def test_run_names_the_callers_deadline():
    script = "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.05)\n"
    deadline = asyncio.get_running_loop().time() + 0.3
    with pytest.raises(procwatch.StoppedError) as excinfo:
        await procwatch.run(
            py(script), procwatch.Options(label="克隆仓库 web", stall=60), deadline=deadline
        )
    assert "克隆仓库 web 在调用方时限内没有完成" in str(excinfo.value)

    # A caller that cancels rather than running out of time is not a stop.
    task = asyncio.create_task(
        procwatch.run(py("import time\ntime.sleep(60)\n"), procwatch.Options(label="克隆仓库"))
    )
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_run_without_observer_still_works():
    assert await procwatch.run(py("print('ok')"), procwatch.Options()) == "ok"


async def test_within_timeout_shares_budget_and_classifies():
    opts = procwatch.Options(label="克隆仓库", timeout=60)

    async def ok(deadline):
        assert deadline is not None
        return "done"

    assert await procwatch.within_timeout(ok, opts) == "done"

    async def slow(deadline):
        await asyncio.sleep(0.2)
        raise procwatch.ProcessError("signal: killed")

    with pytest.raises(procwatch.StoppedError) as excinfo:
        await procwatch.within_timeout(slow, procwatch.Options(label="克隆仓库", timeout=0.05))
    assert "超过 50ms 仍未完成" in str(excinfo.value)


def test_duration_env(monkeypatch):
    name = "PROCWATCH_TEST_DURATION"
    for raw, want in [("", 300.0), ("0", 0.0), ("90s", 90.0), ("bogus", 300.0), ("-1m", 300.0)]:
        monkeypatch.setenv(name, raw)
        assert procwatch.duration_env(name, 300.0) == want, raw


def test_duration_formatting():
    assert procwatch.round_duration(0.3) == "300ms"
    assert procwatch.round_duration(90) == "1m30s"
    assert procwatch.round_duration(600) == "10m0s"
    assert procwatch.round_duration(3) == "3s"
    assert procwatch.round_duration(2) == "2s"
    assert procwatch.format_duration(0) == "0s"
    assert procwatch.parse_duration("1m30s") == 90_000_000_000
    assert procwatch.parse_duration("bogus") is None


def test_stop_error_classifies_cause():
    base = RuntimeError("signal: killed")
    opts = procwatch.Options(
        label="克隆仓库 web", stall=90, stall_env="STALL_ENV", timeout=600
    )
    cases = [
        (
            procwatch.ERR_STALLED,
            True,
            "克隆仓库 web 已 1m30s 没有任何输出，判定卡住并停止（可用 STALL_ENV 调整）: signal: killed",
        ),
        (procwatch.ERR_TIMEOUT, True, "克隆仓库 web 超过 10m0s 仍未完成，已停止: signal: killed"),
        (
            procwatch.DEADLINE_EXCEEDED,
            True,
            "克隆仓库 web 在调用方时限内没有完成（已运行 3s），已停止: signal: killed",
        ),
        (None, False, "signal: killed"),
        (object(), False, "signal: killed"),
    ]
    for cause, want_stopped, want in cases:
        got = procwatch.stop_error(cause, opts, 3.0, base)
        assert procwatch.stopped(got) is want_stopped
        if want_stopped:
            assert got.__cause__ is base
        else:
            assert got is base
        assert str(got) == want


def test_failure_message_appends_last_lines():
    err = RuntimeError("exit status 128")
    assert procwatch.failure_message("构建镜像", 2.0, err, "") == "构建镜像 失败（耗时 2s）：exit status 128"
    assert (
        procwatch.failure_message("构建镜像", 2.0, err, "a\nb\nc\nd")
        == "构建镜像 失败（耗时 2s）：exit status 128\nb\nc\nd"
    )


async def test_run_kills_the_whole_process_tree(tmp_path):
    pid_file = tmp_path / "child.pid"
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "while True:\n"
        "    print('downloading', flush=True)\n"
        "    time.sleep(0.05)\n"
    )
    started = time.monotonic()
    with pytest.raises(procwatch.StoppedError):
        await procwatch.run(py(script), procwatch.Options(label="克隆仓库", timeout=0.4))
    if sys.platform == "win32":
        # Windows only kills the direct child.
        return
    assert time.monotonic() - started < procwatch.WAIT_DELAY
    pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        stat = f"/proc/{pid}/stat"
        try:
            with open(stat, encoding="ascii") as handle:
                if handle.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return
        except OSError:
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"helper {pid} still running after the step was stopped")