"""Docker build progress, watchdog, and isolated runtime image tests.

Platform adaptations:
- Fake Docker scripts are Python dispatchers with ``docker.cmd`` launchers on Windows. ``cmd.exe`` argument handling needs a test-local quoting adapter for ``.cmd`` launchers so multi-line arguments are kept.
- The fake Docker scripts are bounded (no process is left behind if a cancellation is missed); Docker CLI responses are keyed on argument types so Windows ``cmd.exe`` quoting cannot break the fixture.
- ``AGENTFLOW_ISOLATED_IMAGE`` / ``DOCKER_CONTEXT`` state is cleaned via ``monkeypatch`` so no host Docker configuration leaks between cases.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from hhcortex import procwatch
from hhcortex.domain.models import DockerfileDefinition, WorkspaceImageBuildProgress
from hhcortex.runtime import sandbox_docker as sd
from hhcortex.runtime import sandbox_image_cache as sic
from hhcortex.runtime.core import CommandSpec
from hhcortex.runtime.docker_build_progress import (
    docker_build_step,
    with_docker_build_progress,
)
from hhcortex.runtime.sandbox_docker_limits import DockerSandboxLimits
from hhcortex.runtime.sandbox_manager import new_manager


def _quote_windows_arg(arg: str) -> str:
    if arg == "":
        return '""'
    parts = ['"']
    backslashes = 0
    for ch in arg:
        if ch == "\\":
            backslashes += 1
            continue
        if ch == '"':
            parts.append("\\" * (backslashes * 2 + 1))
            parts.append('"')
            backslashes = 0
            continue
        if backslashes:
            parts.append("\\" * backslashes)
            backslashes = 0
        parts.append(ch)
    if backslashes:
        parts.append("\\" * (backslashes * 2))
    parts.append('"')
    return "".join(parts)


def _install_fake_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> Path:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    source = textwrap.dedent(body)
    if os.name == "nt":
        script = bin_dir / "docker_fake.py"
        script.write_text(source, encoding="utf-8")
        (bin_dir / "docker.cmd").write_bytes(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n'.encode()
        )
        real_run = subprocess.run
        real_exec = asyncio.create_subprocess_exec
        real_shell = asyncio.create_subprocess_shell

        def _cmdline(args: Any) -> str | None:
            if not args or not isinstance(args[0], (str, os.PathLike)):
                return None
            exe = os.fspath(args[0])
            if not exe.lower().endswith((".cmd", ".bat")):
                return None
            return " ".join(
                _quote_windows_arg(
                    os.fspath(a) if isinstance(a, os.PathLike) else str(a)
                )
                for a in args
            )

        def run_wrapper(args: Any, *pargs: Any, **kwargs: Any) -> Any:
            if isinstance(args, (list, tuple)):
                line = _cmdline(tuple(args))
                if line is not None:
                    args = line
            return real_run(args, *pargs, **kwargs)

        async def exec_wrapper(*args: Any, **kwargs: Any) -> Any:
            line = _cmdline(args)
            if line is not None:
                return await real_shell(line, **kwargs)
            return await real_exec(*args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run_wrapper)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_wrapper)
    else:
        launcher = bin_dir / "docker"
        launcher.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    sd.reset_docker_available_cache()
    sd.reset_docker_ready_cache()
    return bin_dir


def _slow_dockerfile() -> DockerfileDefinition:
    return DockerfileDefinition(
        id="slow", name="backend", content="FROM debian:bookworm\nRUN apt-get update\n"
    )


class _MutableContext:
    def __init__(self) -> None:
        self.cancelled = False

    def check(self) -> None:
        return None


def _fake_build_body(section: str, extra_env: str = "") -> str:
    return f"""\
import os, sys, time
args = sys.argv[1:]
env = os.environ
{extra_env}
if args and args[0] == "inspect":
    sys.stderr.write("No such container\\n")
    raise SystemExit(1)
if args and args[0] == "image":
    raise SystemExit(1)
if args and args[0] == "build":
{textwrap.indent(textwrap.dedent(section), "    ")}
raise SystemExit(0)
"""


async def test_docker_build_reports_progress_and_keeps_only_the_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_docker(
        tmp_path,
        monkeypatch,
        _fake_build_body(
            """\
i = 0
while i < 80:
    i += 1
    print("#5 [2/3] RUN apt-get update: Get:%d http://deb.debian.org/debian bookworm InRelease 20.0 kB/s" % i, flush=True)
    time.sleep(0.05)
"""
        ),
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    events: list[procwatch.Event] = []
    sandbox = sd.DockerSandbox(
        id="slow-build",
        name="slow-build-box",
        workspace=str(workspace),
        dockerfile=_slow_dockerfile(),
    )
    ctx = _MutableContext()
    progress: list[WorkspaceImageBuildProgress] = []
    wrapped = with_docker_build_progress(ctx, progress.append)

    async def stop_when_visible() -> None:
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if len(progress) >= 2:
                await asyncio.sleep(0.5)
                ctx.cancelled = True
                return
            await asyncio.sleep(0.02)
        ctx.cancelled = True

    with procwatch.with_observer(events.append):
        stopper = asyncio.create_task(stop_when_visible())
        started = time.monotonic()
        _out, err = await sandbox.exec(
            wrapped, CommandSpec(argv=["true"]), None
        )
        await stopper
    assert time.monotonic() - started < 15.0
    assert err is not None and "docker build" in str(err)
    assert len(events) >= 2
    assert events[0].stage == "image" and events[0].kind == procwatch.STARTED
    assert events[1].kind == procwatch.PROGRESS
    assert "构建沙箱镜像 backend：#5 [2/3] RUN apt-get update" in events[1].message
    line_count = str(err).count("RUN apt-get update")
    assert 0 < line_count <= 20, (line_count, err)
    assert events[-1].kind == procwatch.FAILED


async def test_docker_build_stops_when_the_build_stalls_or_runs_too_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv(sd.DOCKER_BUILD_STALL_ENV, "300ms")
    monkeypatch.delenv(sd.DOCKER_BUILD_TIMEOUT_ENV, raising=False)
    _install_fake_docker(
        tmp_path / "stall",
        monkeypatch,
        _fake_build_body(
            """\
print("#5 [2/3] RUN apt-get update", flush=True)
time.sleep(4)
"""
        ),
    )
    sandbox = sd.DockerSandbox(
        id="stalled-build",
        name="stalled-build-box",
        workspace=str(workspace),
        dockerfile=_slow_dockerfile(),
    )
    started = time.monotonic()
    _out, err = await sandbox.exec(None, CommandSpec(argv=["true"]), None)
    assert time.monotonic() - started < 5.0
    assert err is not None
    assert procwatch.stopped(err)
    assert sd.DOCKER_BUILD_STALL_ENV in str(err)

    monkeypatch.delenv(sd.DOCKER_BUILD_STALL_ENV, raising=False)
    monkeypatch.setenv(sd.DOCKER_BUILD_TIMEOUT_ENV, "300ms")
    _install_fake_docker(
        tmp_path / "timeout",
        monkeypatch,
        _fake_build_body(
            """\
while True:
    print("step", flush=True)
    time.sleep(0.05)
"""
        ),
    )
    sandbox = sd.DockerSandbox(
        id="long-build",
        name="long-build-box",
        workspace=str(workspace),
        dockerfile=_slow_dockerfile(),
    )
    _out, err = await sandbox.exec(None, CommandSpec(argv=["true"]), None)
    assert err is not None
    assert procwatch.stopped(err)
    assert sd.DOCKER_BUILD_TIMEOUT_ENV in str(err)


async def test_docker_build_reports_steps_before_quiet_build_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(sd.DOCKER_BUILD_STALL_ENV, raising=False)
    monkeypatch.delenv(sd.DOCKER_BUILD_TIMEOUT_ENV, raising=False)
    watch = sd.docker_build_watch(_slow_dockerfile())
    assert watch.stall == 0.0 and watch.timeout == 0.0
    workspace = tmp_path / "ws"
    workspace.mkdir()
    gate = tmp_path / "continue"
    monkeypatch.setenv("TEST_DOCKER_BUILD_CONTINUE", str(gate))
    _install_fake_docker(
        tmp_path,
        monkeypatch,
        _fake_build_body(
            """\
for line in [
    "#1 [internal] load metadata for private-registry",
    "#4 [compile 1/2] FROM private-registry/base:latest",
    "#5 [compile 2/2] RUN hidden-arguments",
    "#5 0.1 hidden-output",
    "#6 [package 2/2] COPY --from=compile hidden-arguments",
]:
    print(line, flush=True)
while not (os.environ.get("TEST_DOCKER_BUILD_CONTINUE") and os.path.exists(os.environ["TEST_DOCKER_BUILD_CONTINUE"])):
    time.sleep(0.02)
print("#3 exporting to image", flush=True)
"""
        ),
    )
    progress: list[WorkspaceImageBuildProgress] = []
    ctx = with_docker_build_progress(None, progress.append)
    done = asyncio.Event()
    error_box: list[BaseException | None] = []

    async def build() -> None:
        try:
            _image, release, err = await sic.DockerImageCache().acquire(
                ctx, str(workspace), _slow_dockerfile()
            )
            error_box.append(err)
            if callable(release):
                release()
        finally:
            done.set()

    task = asyncio.create_task(build())
    deadline = time.monotonic() + 5.0
    while len(progress) < 5 and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert len(progress) >= 5, progress
    started = progress[0]
    assert started.id != "" and started.step == "启动构建" and started.done is False
    for index, step in enumerate(
        [
            "读取基础镜像信息",
            "准备 Dockerfile 阶段 compile 的基础镜像",
            "执行 Dockerfile 阶段 compile 的第 2/2 步",
            "执行 Dockerfile 阶段 package 的第 2/2 步",
        ],
        start=1,
    ):
        assert progress[index].id == started.id
        assert progress[index].step == step
        assert progress[index].done is False
    gate.write_text("", encoding="utf-8")
    await asyncio.wait_for(done.wait(), timeout=5.0)
    await task
    assert error_box == [None]
    assert all(
        p.step not in ("#4", "#5", "#6") and "hidden-arguments" not in p.step
        for p in progress
    )
    export = next(p for p in progress if p.step == "导出镜像")
    assert export.id == started.id and export.done is False
    assert progress[-1].id == started.id
    assert progress[-1].done is True and progress[-1].failed is False


def test_docker_build_step_ignores_hidden_arguments() -> None:
    assert docker_build_step("#4 [compile 1/2] FROM private-registry/base:latest") == (
        "准备 Dockerfile 阶段 compile 的基础镜像"
    )
    assert docker_build_step("#5 [compile 2/2] RUN hidden-arguments") == (
        "执行 Dockerfile 阶段 compile 的第 2/2 步"
    )
    assert docker_build_step("#5 0.1 hidden-output") == ""
    assert docker_build_step("#6 [package 2/2] COPY --from=compile hidden-arguments") == (
        "执行 Dockerfile 阶段 package 的第 2/2 步"
    )
    assert docker_build_step("#3 exporting to image") == "导出镜像"
    assert docker_build_step("#1 [internal] load metadata for private-registry") == (
        "读取基础镜像信息"
    )


_ISOLATED_OLD_BASE = (
    "FROM node:22-bookworm\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends "
    "git openssh-client python3 ripgrep ca-certificates curl && "
    "rm -rf /var/lib/apt/lists/*\n"
)


def _isolated_fake_docker_body(tmp_path: Path) -> str:
    workspace_holder = tmp_path / "workspace.json"
    from hhcortex.runtime import git_workspace_tools as gwt

    mount_literal = repr(gwt.DOCKER_GIT_TOOLS_MOUNT)
    return f'''\
import json, os, sys
WORKSPACE_HOLDER = {str(workspace_holder)!r}
GIT_TOOLS_MOUNT = {mount_literal}
args = sys.argv[1:]
joined = " ".join(args)
log = os.environ.get("DOCKER_TEST_LOG", "")
workspace = ""
try:
    with open(WORKSPACE_HOLDER, encoding="utf-8") as handle:
        workspace = json.load(handle)
except Exception:
    pass
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(joined + "\\n")
if args and args[0] == "image" and len(args) >= 2:
    if args[1] == "inspect":
        if "--format" in args:
            raise SystemExit(0)
        if os.environ.get("DOCKER_TEST_RUNTIME_IMAGE_MISSING") == "1":
            raise SystemExit(1)
        image = args[-1]
        if image == "hhcortex-platform:tested":
            raise SystemExit(0)
        cached = os.environ.get("DOCKER_TEST_CACHED_IMAGE", "")
        if cached and image == cached:
            raise SystemExit(0)
        raise SystemExit(1)
    raise SystemExit(0)
if args and args[0] == "images":
    sys.stdout.write(os.environ.get("DOCKER_TEST_CACHED_IMAGE", "") + "\\n")
    raise SystemExit(0)
if args and args[0] == "inspect":
    if "len .ExecIDs" in joined:
        sys.stdout.write("0\\n")
        raise SystemExit(0)
    text = os.environ.get("DOCKER_TEST_CONTAINER", "")
    if text:
        payload = json.loads(text)
        if isinstance(payload, dict) and "mounts" in payload:
            payload = dict(payload)
            mounts = []
            for mount in payload["mounts"]:
                item = dict(mount)
                if item.get("Destination") == "/workspace" and workspace:
                    item["Source"] = workspace
                mounts.append(item)
            if os.environ.get("DOCKER_TEST_DROP_GIT_TOOLS") == "1":
                mounts = [m for m in mounts if m.get("Destination") != GIT_TOOLS_MOUNT]
            payload["mounts"] = mounts
        text = json.dumps(payload)
        sys.stdout.write(text + "\\n")
        raise SystemExit(0)
    sys.stderr.write("Error: No such container\\n")
    raise SystemExit(1)
if args and args[0] == "start":
    raise SystemExit(0)
if args and args[0] == "exec":
    sys.stdout.write("/workspace\\n")
    raise SystemExit(0)
if args and args[0] in ("build", "rmi", "rm"):
    raise SystemExit(99)
raise SystemExit(0)
'''


def _write_fake_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> Path:
    return _install_fake_docker(tmp_path / "iso", monkeypatch, body)


async def test_isolated_runtime_image_reuses_installed_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "workspace.json").write_text(json.dumps(str(workspace)), encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-platform:tested")
    monkeypatch.delenv("AGENTFLOW_SKIP_CODEBUDDY_INSTALL", raising=False)
    logfile = tmp_path / "docker.log"
    monkeypatch.setenv("DOCKER_TEST_LOG", str(logfile))
    _install_fake_docker(tmp_path, monkeypatch, _isolated_fake_docker_body(tmp_path))
    manager = new_manager(str(tmp_path / "root"))
    seed = sd.ISOLATED_DOCKERFILE_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS
    for recipe in (
        (sd.ISOLATED_DOCKERFILE, sd.ISOLATED_DOCKERFILE),
        (seed, seed),
        (_ISOLATED_OLD_BASE + sd.ISOLATED_DOCKERFILE_CLIS, sd.ISOLATED_DOCKERFILE),
        (_ISOLATED_OLD_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS, seed),
    ):
        stored, current = recipe
        definition = DockerfileDefinition(content=stored)
        assert await manager.docker_image_cached(None, definition)
        image, release, err = await manager.image_cache.acquire(
            None, str(workspace), definition
        )
        assert err is None and image == "hhcortex-platform:tested"
        release()
        assert sd.effective_isolated_dockerfile(definition).content == current

    definition = DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    sandbox = sd.DockerSandbox(
        id="reuse-test",
        name="agentflow-reuse-test",
        workspace=str(workspace),
        dockerfile=definition,
    )
    assert await sandbox.ensure_started(None) is None
    commands = logfile.read_text(encoding="utf-8")
    assert "build " not in commands
    assert "--entrypoint sh hhcortex-platform:tested -lc" in commands
    for custom in (
        DockerfileDefinition(
            content=_ISOLATED_OLD_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS + "RUN echo custom\n"
        ),
        DockerfileDefinition(
            content=_ISOLATED_OLD_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS,
            files={"custom.txt": "keep"},
        ),
    ):
        assert sd.isolated_runtime_image(custom) == ""
        assert sd.effective_isolated_dockerfile(custom).content == custom.content

    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "")
    digest = sic.docker_image_digest(DockerfileDefinition(content=seed))
    legacy = sic.LEGACY_DOCKER_IMAGE_PREFIX + digest
    monkeypatch.setenv("DOCKER_TEST_CACHED_IMAGE", legacy)
    stored = DockerfileDefinition(content=_ISOLATED_OLD_BASE + sd.SEEDED_ISOLATED_DOCKERFILE_CLIS)
    assert await manager.docker_image_cached(None, stored)
    scoped = manager.image_cache.prefix + digest
    image, release, err = await manager.image_cache.acquire(None, str(workspace), stored)
    assert err is None and image == scoped
    release()
    log = logfile.read_text(encoding="utf-8")
    assert f"tag {legacy} {scoped}" in log
    monkeypatch.setenv("DOCKER_TEST_CACHED_IMAGE", scoped)
    removed, reclaim_err = await manager.reclaim_cached_docker_images(None, [stored])
    assert reclaim_err is None and removed == 0


async def test_running_sandbox_outlives_missing_runtime_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "workspace.json").write_text(json.dumps(str(workspace)), encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-platform:tested")
    monkeypatch.setenv("DOCKER_TEST_RUNTIME_IMAGE_MISSING", "1")
    name = "agentflow-missing-image-test"
    from hhcortex.runtime import git_workspace_tools as gwt

    git_tools = gwt.docker_git_tools_directory(str(workspace), name)
    container = {
        "mounts": [
            {"Destination": "/workspace", "Source": str(workspace), "RW": True},
            {"Destination": gwt.DOCKER_GIT_TOOLS_MOUNT, "Source": git_tools, "RW": False},
        ],
        "imageID": "sha256:untagged",
        "cgroupnsMode": "private",
        "limits": {"NanoCpus": 0, "Memory": 0},
    }
    logfile = tmp_path / "docker.log"
    monkeypatch.setenv("DOCKER_TEST_LOG", str(logfile))
    monkeypatch.setenv("DOCKER_TEST_CONTAINER", json.dumps(container))
    _install_fake_docker(tmp_path, monkeypatch, _isolated_fake_docker_body(tmp_path))
    definition = DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    running = sd.DockerSandbox(
        id="missing-image-test",
        name=name,
        workspace=str(workspace),
        dockerfile=definition,
    )
    assert await sd.refresh_workspace_git_tools(None, running) is None
    assert await running.bind_workspace(None) is None
    commands = logfile.read_text(encoding="utf-8")
    assert "image inspect" not in commands
    assert "run " not in commands

    monkeypatch.setenv("DOCKER_TEST_CONTAINER", "")
    fresh = sd.DockerSandbox(
        id="missing-image-test",
        name=name,
        workspace=str(workspace),
        dockerfile=definition,
    )
    err = await fresh.bind_workspace(None)
    assert err is not None
    assert "hhcortex-platform:tested" in str(err)
    assert "AGENTFLOW_ISOLATED_IMAGE" in str(err)


async def test_stopped_sandbox_starts_without_runtime_image_when_rebuild_is_optional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "workspace.json").write_text(json.dumps(str(workspace)), encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_ISOLATED_IMAGE", "hhcortex-platform:tested")
    monkeypatch.setenv("DOCKER_TEST_RUNTIME_IMAGE_MISSING", "1")
    name = "agentflow-missing-image-rebuild-test"

    def inspection(privileged: bool) -> str:
        return json.dumps(
            {
                "mounts": [{"Destination": "/workspace", "Source": str(workspace), "RW": True}],
                "imageID": "sha256:untagged",
                "cgroupnsMode": "private",
                "privileged": privileged,
                "limits": {"NanoCpus": 0, "Memory": 0},
            }
        )

    logfile = tmp_path / "docker.log"
    monkeypatch.setenv("DOCKER_TEST_LOG", str(logfile))
    _install_fake_docker(tmp_path, monkeypatch, _isolated_fake_docker_body(tmp_path))
    definition = DockerfileDefinition(content=sd.ISOLATED_DOCKERFILE)
    monkeypatch.setenv("DOCKER_TEST_CONTAINER", inspection(False))
    stopped = sd.DockerSandbox(
        id="missing-image-rebuild-test",
        name=name,
        workspace=str(workspace),
        dockerfile=definition,
    )
    assert await sd.refresh_workspace_git_tools(None, stopped) is None
    commands = logfile.read_text(encoding="utf-8")
    assert f"start {name}" in commands
    assert "\nrun " not in commands

    limited = sd.DockerSandbox(
        id="missing-image-rebuild-test",
        name=name,
        workspace=str(workspace),
        dockerfile=definition,
        limits=DockerSandboxLimits(memory_bytes=1 << 30),
    )
    err = await limited.bind_workspace(None)
    assert err is not None and "AGENTFLOW_ISOLATED_IMAGE" in str(err)

    monkeypatch.setenv("DOCKER_TEST_CONTAINER", inspection(True))
    privileged = sd.DockerSandbox(
        id="missing-image-rebuild-test",
        name=name,
        workspace=str(workspace),
        dockerfile=definition,
    )
    err = await privileged.bind_workspace(None)
    assert err is not None and "AGENTFLOW_ISOLATED_IMAGE" in str(err)


def _inherits_entrypoint_body() -> str:
    return '''\
import os, sys
args = sys.argv[1:]
if args[:1] == ["image"] and args[1:3] == ["inspect", "--format"] and len(args) >= 4:
    image = args[-1]
    if image == "derived":
        sys.stdout.write('["/app/bin/agentflow"]\\n')
        raise SystemExit(0)
    if image == "wrapped":
        sys.stdout.write('["/usr/local/bin/init-workspace"]\\n')
        raise SystemExit(0)
raise SystemExit(1)
'''


async def test_inherits_platform_entrypoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_docker(tmp_path, monkeypatch, _inherits_entrypoint_body())
    assert await sd.inherits_platform_entrypoint(None, "derived")
    assert not await sd.inherits_platform_entrypoint(None, "wrapped")