"""Browser transport, endpoint, image and sandbox wiring tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import serve as ws_serve

from hhcortex.domain.models import TelemetryEvent
from hhcortex.runtime import browser as browser_mod
from hhcortex.runtime import browser_cdp
from hhcortex.runtime import browser_cdp as cdp_mod
from hhcortex.runtime.browser import (
    BROWSER_OWNER_LABEL,
    BROWSER_RUN_LABEL,
    HostBrowser,
    browser_image_name,
    browser_running,
    ensure_browser_image,
    ensure_docker_browser,
    ensure_host_browser,
    ensure_sandbox_browser,
    host_browser_dir,
    host_dev_tools_alive,
    lookup_browser_endpoint,
    stop_host_browsers,
    tail_output,
    unwrap_sandbox,
    wait_dev_tools_active_port,
    wait_docker_browser_ready,
)
from hhcortex.runtime.browser_view import BROWSER_VIEWS, open_browser_view


async def _start_version_server() -> tuple[asyncio.Server, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            with contextlib.suppress(Exception):
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    sockets = server.sockets or []
    assert sockets
    return server, int(sockets[0].getsockname()[1])


@pytest.fixture(autouse=True)
def _clean_browser_state() -> Any:
    before = dict(BROWSER_VIEWS)
    yield
    for key in list(BROWSER_VIEWS):
        if key not in before:
            BROWSER_VIEWS.pop(key, None)


async def test_websocket_cdp_transport_and_host_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def echo(websocket: Any) -> None:
        async for message in websocket:
            await websocket.send(message)

    ws_server = await ws_serve(echo, "127.0.0.1", 0)
    ws_sockets = ws_server.sockets
    assert ws_sockets
    ws_port = int(ws_sockets[0].getsockname()[1])
    version_server, http_port = await _start_version_server()
    ws_url = f"ws://127.0.0.1:{ws_port}/"
    try:
        transport, err = await cdp_mod.dial_websocket_cdp(None, ws_url)
        assert err is None and transport is not None
        assert await transport.write(b'{"id":1}') is None
        body = await transport.read()
        assert body == b'{"id":1}'
        await transport.close()

        monkeypatch.setenv("TMPDIR", str(tmp_path))
        run_id = "cvR-host-endpoint"
        directory = host_browser_dir(run_id)
        os.makedirs(directory, exist_ok=True)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        record = {
            "pid": os.getpid(),
            "owner": os.getpid(),
            "webSocket": ws_url,
            "port": http_port,
            "workspace": str(workspace),
        }
        await asyncio.to_thread(
            Path(os.path.join(directory, "endpoint.json")).write_text,
            json.dumps(record),
            encoding="utf-8",
        )

        endpoint, ok = await lookup_browser_endpoint(None, run_id)
        assert ok and endpoint is not None and endpoint.kind == "local"
        assert await browser_running(None, run_id)
        assert await host_dev_tools_alive(None, http_port)
        assert not await host_dev_tools_alive(None, 0)
        view, err = await open_browser_view(None, run_id)
        assert err is None and view is not None
        again, err = await open_browser_view(None, run_id)
        assert err is None and again is view
        await view.client.close()
        await asyncio.sleep(0)
    finally:
        ws_server.close()
        await ws_server.wait_closed()
        version_server.close()
        await version_server.wait_closed()

    image, err = browser_image_name()
    assert err is None and image
    monkeypatch.setenv("AGENTFLOW_BROWSER_IMAGE", "custom-browser")
    image, err = browser_image_name()
    assert err is None and image == "custom-browser"


async def test_wait_dev_tools_active_port_branches(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    exited = asyncio.Event()
    (profile / "DevToolsActivePort").write_text("9222\n/devtools/browser/id\n", encoding="utf-8")
    port, path, err = await wait_dev_tools_active_port(None, str(profile), exited)
    assert err is None and port == 9222 and path == "/devtools/browser/id"

    (profile / "DevToolsActivePort").unlink()
    exited.set()
    _, _, err = await wait_dev_tools_active_port(None, str(profile), exited)
    assert err is not None

    ctx = asyncio.Event()
    ctx.set()
    empty_profile = tmp_path / "empty"
    empty_profile.mkdir()
    _, _, err = await wait_dev_tools_active_port(ctx, str(empty_profile), asyncio.Event())
    assert err is not None


async def test_browser_image_name_and_tail_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER_IMAGE", "")
    monkeypatch.setenv("HHCORTEX_BROWSER_RELEASE_IMAGE", "")
    first, err = browser_image_name()
    second, err2 = browser_image_name()
    assert err is None and err2 is None
    assert first.startswith("agentflow-browser-")
    assert first == second
    monkeypatch.setenv("HHCORTEX_BROWSER_RELEASE_IMAGE", "release-browser")
    release, err = browser_image_name()
    assert err is None and release == "release-browser"

    got = tail_output(b"x" * 2100)
    assert got.startswith("…")
    assert len(got.encode("utf-8")) == 2003


async def test_ensure_browser_image_configured_and_pull(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER_IMAGE", "cvR-browser-image")
    monkeypatch.delenv("HHCORTEX_OFFLINE", raising=False)
    calls: list[tuple[str, Any]] = []
    exists = {"value": True}

    async def fake_exists(ctx: Any, image: str) -> bool:
        del ctx
        calls.append(("exists", image))
        return bool(exists["value"])

    monkeypatch.setattr(browser_mod, "docker_image_exists", fake_exists)
    image, err = await ensure_browser_image(None)
    assert err is None and image == "cvR-browser-image"
    assert calls == [("exists", "cvR-browser-image")]

    exists["value"] = False
    unlocked = {"count": 0}

    async def fake_lock(ctx: Any, image: str) -> tuple[Any, None]:
        del ctx, image

        def unlock() -> None:
            unlocked["count"] += 1

        return unlock, None

    async def fake_exec(
        ctx: Any,
        args: list[str],
        *,
        combined: bool = False,
        timeout: float | None = None,
    ) -> tuple[bytes, Exception | None]:
        del ctx, combined, timeout
        calls.append(("exec", list(args)))
        if args[:2] == ["docker", "pull"]:
            exists["value"] = True
            return b"", None
        return b"", RuntimeError("unexpected docker command")

    monkeypatch.setattr(browser_mod, "lock_docker_image", fake_lock)
    monkeypatch.setattr(browser_mod, "_exec", fake_exec)
    image, err = await ensure_browser_image(None)
    assert err is None and image == "cvR-browser-image"
    assert ("exec", ["docker", "pull", "cvR-browser-image"]) in calls
    assert unlocked["count"] == 1


async def test_ensure_browser_image_offline_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER_IMAGE", "missing-image")
    monkeypatch.setenv("HHCORTEX_OFFLINE", "1")

    async def fake_exists(ctx: Any, image: str) -> bool:
        del ctx, image
        return False

    async def fake_lock(ctx: Any, image: str) -> tuple[Any, None]:
        del ctx, image
        return (lambda: None), None

    monkeypatch.setattr(browser_mod, "docker_image_exists", fake_exists)
    monkeypatch.setattr(browser_mod, "lock_docker_image", fake_lock)
    image, err = await ensure_browser_image(None)
    assert image == ""
    assert err is not None
    assert 'browser image "missing-image" is missing from the offline Docker daemon' in str(err)


async def test_ensure_embedded_browser_image_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER_IMAGE", "")
    monkeypatch.setenv("HHCORTEX_BROWSER_RELEASE_IMAGE", "")
    monkeypatch.setenv("AGENTFLOW_BROWSER_NPM_REGISTRY", "https://registry.example")
    monkeypatch.delenv("HHCORTEX_OFFLINE", raising=False)

    async def fake_exists(ctx: Any, image: str) -> bool:
        del ctx, image
        return False

    async def fake_lock(ctx: Any, image: str) -> tuple[Any, None]:
        del ctx, image
        return (lambda: None), None

    build_calls: list[list[str]] = []

    async def fake_exec(
        ctx: Any,
        args: list[str],
        *,
        combined: bool = False,
        timeout: float | None = None,
    ) -> tuple[bytes, Exception | None]:
        del ctx, combined, timeout
        build_calls.append(list(args))
        build_dir = Path(args[-1])
        for name in browser_mod.BROWSER_ASSET_NAMES:
            assert (build_dir / name).is_file(), name
        return b"", None

    monkeypatch.setattr(browser_mod, "docker_image_exists", fake_exists)
    monkeypatch.setattr(browser_mod, "lock_docker_image", fake_lock)
    monkeypatch.setattr(browser_mod, "_exec", fake_exec)
    image, err = await ensure_browser_image(None)
    assert err is None and image.startswith("agentflow-browser-")
    assert len(build_calls) == 1
    args = build_calls[0]
    assert args[:3] == ["docker", "build", "-t"]
    assert args[3] == image
    assert args[4:6] == ["--build-arg", "NPM_REGISTRY=https://registry.example"]
    assert not Path(args[-1]).exists()


async def test_ensure_docker_browser_sidecar(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER_IMAGE", "box-image")
    started: list[str] = []

    class FakeSandbox:
        name = "box"
        workspace = str(tmp_path)

        async def ensure_started(self, ctx: Any) -> None:
            del ctx
            started.append("started")

    sandbox = FakeSandbox()
    calls: list[list[str]] = []

    async def fake_exists(ctx: Any, image: str) -> bool:
        del ctx, image
        return False

    async def fake_ensure_image(ctx: Any) -> tuple[str, None]:
        del ctx
        return "box-image", None

    async def fake_exec(
        ctx: Any,
        args: list[str],
        *,
        combined: bool = False,
        timeout: float | None = None,
    ) -> tuple[bytes, Exception | None]:
        del ctx, combined, timeout
        calls.append(list(args))
        if args[:2] == ["docker", "inspect"]:
            return b"", browser_mod.CommandError("exit status 1")
        if args[:3] == ["docker", "rm", "-f"]:
            return b"", None
        if args[:2] == ["docker", "run"]:
            return b"container-id\n", None
        if args[:2] == ["docker", "exec"]:
            return b"", None
        if args[:2] == ["docker", "logs"]:
            return b"", None
        return b"", RuntimeError("unexpected docker command")

    monkeypatch.setattr(browser_mod, "docker_image_exists", fake_exists)
    monkeypatch.setattr(browser_mod, "ensure_browser_image", fake_ensure_image)
    monkeypatch.setattr(browser_mod, "_exec", fake_exec)
    events: list[TelemetryEvent] = []
    server, err = await ensure_docker_browser(sandbox, None, "run", events.append)
    assert err is None and server is not None
    assert server.id == "agentflow-browser"
    assert server.name == "Agent 浏览器"
    assert server.transport == "http"
    assert server.url == "http://127.0.0.1:8931/mcp"
    assert started == ["started"]
    assert [event.name for event in events] == ["browser.prepare"]
    run_args = next(args for args in calls if args[:2] == ["docker", "run"])
    assert "--name" in run_args and "box-browser" in run_args
    assert f"{BROWSER_RUN_LABEL}=run" in run_args
    assert f"{BROWSER_OWNER_LABEL}=box" in run_args
    assert "container:box" in run_args
    assert f"{tmp_path}:/workspace" in run_args
    assert "AGENTFLOW_BROWSER_SCALE=2" in run_args
    assert run_args[-1] == "box-image"


async def test_wait_docker_browser_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ok_exec(
        ctx: Any,
        args: list[str],
        *,
        combined: bool = False,
        timeout: float | None = None,
    ) -> tuple[bytes, Exception | None]:
        del ctx, args, combined, timeout
        return b"", None

    monkeypatch.setattr(browser_mod, "_exec", ok_exec)
    assert await wait_docker_browser_ready(None, "box-browser") is None

    ctx = asyncio.Event()
    ctx.set()
    err = await wait_docker_browser_ready(ctx, "box-browser")
    assert err is not None and "context canceled" in str(err)


async def test_dial_docker_cdp_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    real_exec = asyncio.create_subprocess_exec
    relay = (
        "import sys\n"
        "out = sys.stdout.buffer\n"
        "out.write(b'{\"relay\":\"ready\"}\\n')\n"
        "out.flush()\n"
        "for line in sys.stdin.buffer:\n"
        "    out.write(line)\n"
        "    out.flush()\n"
    )

    async def fake_exec(*args: Any, **kwargs: Any) -> Any:
        del args
        return await real_exec(sys.executable, "-u", "-c", relay, **kwargs)

    monkeypatch.setattr(browser_cdp.asyncio, "create_subprocess_exec", fake_exec)
    transport, err = await cdp_mod.dial_docker_cdp(None, "box")
    assert err is None and transport is not None
    try:
        await transport.write(b'{"id":7}')
        assert await transport.read() == b'{"id":7}'
    finally:
        await transport.close()


async def test_ensure_sandbox_browser_unwraps_and_skips_unknown_sandboxes(tmp_path: Path) -> None:
    class Inner:
        pass

    class Wrapper:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def unwrap(self) -> Any:
            return self.inner

    inner = Inner()
    assert unwrap_sandbox(Wrapper(inner)) is inner
    assert unwrap_sandbox(Wrapper(Wrapper(inner))) is inner
    assert unwrap_sandbox(None) is None

    class UnknownSandbox:
        def __init__(self) -> None:
            self.workspace = tmp_path

    sandbox = UnknownSandbox()
    events: list[TelemetryEvent] = []
    got = await ensure_sandbox_browser(None, sandbox, str(tmp_path), "run-1", events.append)
    assert got is None and events == []
    assert await ensure_sandbox_browser(None, sandbox, str(tmp_path), "", None) is None


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX fake chromium script")
async def test_ensure_host_browser_with_fake_chromium(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    chromium = bin_dir / "chromium"
    chromium.write_text(
        "#!/bin/sh\n"
        "profile=\n"
        'for arg in "$@"; do\n'
        '  case "$arg" in --user-data-dir=*) profile="${arg#*=}";; esac\n'
        "done\n"
        'mkdir -p "$profile"\n'
        'printf \'9223\\n/devtools/browser/cvr\\n\' > "$profile/DevToolsActivePort"\n'
        "exec sleep 30\n",
        encoding="utf-8",
    )
    chromium.chmod(chromium.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    playwright = bin_dir / "playwright-mcp"
    playwright.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    playwright.chmod(playwright.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("AGENTFLOW_CHROMIUM", str(chromium))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    run_id = "cvR-host-browser"
    server, err = await ensure_host_browser(None, str(workspace), run_id)
    try:
        assert err is None and server is not None
        assert server.transport == "stdio" and server.command
        again, err = await ensure_host_browser(None, str(workspace), run_id)
        assert err is None and again is not None and again.command == server.command
    finally:
        await stop_host_browsers(str(workspace))


async def test_dial_docker_cdp_unexpected_handshake(monkeypatch: pytest.MonkeyPatch) -> None:
    real_exec = asyncio.create_subprocess_exec
    script = "import sys\nsys.stdout.write('nope\\n')\nsys.stdout.flush()\n"

    async def fake_exec(*args: Any, **kwargs: Any) -> Any:
        del args
        return await real_exec(sys.executable, "-u", "-c", script, **kwargs)

    monkeypatch.setattr(browser_cdp.asyncio, "create_subprocess_exec", fake_exec)
    transport, err = await cdp_mod.dial_docker_cdp(None, "box")
    assert transport is None and err is not None
    assert "连接浏览器失败" in str(err)


def test_host_browser_stop_removes_directory(tmp_path: Path) -> None:
    directory = tmp_path / "browser-dir"
    directory.mkdir()
    browser = HostBrowser(cmd=None, dir=str(directory))
    asyncio.run(browser.stop())
    assert not directory.exists()

async def test_materialize_invocation_injects_browser_mcp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hhcortex.domain.models import AgentAssetBundle, AgentDefinition, ExecutorDefinition, MCPServerDefinition

    try:
        from hhcortex.runtime.core import InvocationOptions
        from hhcortex.runtime.materialize import materialize_invocation
    except ImportError as exc:
        pytest.skip(f"materialize lane not available: {exc}")
    monkeypatch.setenv("AGENTFLOW_BROWSER", "always")
    server = MCPServerDefinition(
        id="agentflow-browser", name="Agent ???", transport="http", url="http://127.0.0.1:8931/mcp"
    )
    compiled = await materialize_invocation(
        str(tmp_path),
        "invoke-browser",
        ExecutorDefinition(kind="codebuddy"),
        AgentDefinition(id="dev", name="Dev"),
        AgentAssetBundle(),
        InvocationOptions(browser_mcp=server),
    )
    contents: list[str] = []
    for root, _dirs, files in os.walk(tmp_path):
        for name in files:
            path = os.path.join(root, name)
            if os.path.islink(path):
                continue
            raw = await asyncio.to_thread(Path(path).read_bytes)
            contents.append(raw.decode("utf-8", "replace"))
    combined = "\n".join(contents)
    assert "agentflow-browser" in combined and "http://127.0.0.1:8931/mcp" in combined
    assert "mcp__agentflow-browser__" in combined
    assert compiled.agent_root


async def test_restricted_invocation_does_not_materialize_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import importlib

    runner_cls: Any = None
    for module_name in ("hhcortex.runtime.executor", "hhcortex.runtime.runner", "hhcortex.runtime.core"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        runner_cls = getattr(module, "ExecutorRunner", None)
        if runner_cls is not None:
            break
    if runner_cls is None:
        pytest.skip("ExecutorRunner lane not available")
    from hhcortex.domain.models import MCPServerDefinition
    from hhcortex.runtime.core import InvocationOptions

    monkeypatch.setenv("AGENTFLOW_BROWSER", "always")
    server = MCPServerDefinition(
        id="agentflow-browser", name="Browser", transport="http", url="http://browser.example.test/mcp"
    )
    options = InvocationOptions(run_id="restricted", disable_browser=True, browser_mcp=server)
    runner = runner_cls()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    await runner.prepare_remote(
        str(workspace),
        {
            "invocation_id": "restricted",
            "executor": {"kind": "mock"},
            "agent": {"id": "restricted", "name": "Restricted"},
            "options": options,
        },
    )
    for root, _dirs, files in os.walk(workspace):
        for name in files:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                assert server.url.encode() not in Path(path).read_bytes(), path
