"""Run browser orchestration: docker sidecar image, host Chromium, endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import glob
import hashlib
import json
import math
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hhcortex import locale
from hhcortex.domain.models import MCPServerDefinition, TelemetryEvent

from .browser_cdp import (
    ctx_cancelled,
    ctx_error,
    dial_docker_cdp,
    dial_websocket_cdp,
    maybe_await,
    wait_ctx,
)

BROWSER_MCP_SERVER_ID = "agentflow-browser"
PLAYWRIGHT_MCP_PACKAGE = "@playwright/mcp@0.0.83"
BROWSER_MCP_PORT = 8931
BROWSER_RUN_LABEL = "agentflow.browser.run"
BROWSER_OWNER_LABEL = "agentflow.browser.owner"
BROWSER_ASSET_NAMES = ("Dockerfile", "entrypoint.sh", "cdp-relay.mjs")

_UNSAFE_BROWSER_KEY = re.compile(r"[^A-Za-z0-9_.-]")


def browser_enabled() -> bool:
    value = (os.environ.get("AGENTFLOW_BROWSER") or "").strip().lower()
    return value not in ("off", "0", "false", "no")


def _testing_active() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) or "pytest" in sys.modules


def _is_mock_provider(kind: str) -> bool:
    try:
        from .provider import provider_for_kind

        provider = provider_for_kind(kind)
        name = type(provider).__name__.lower()
        return "mock" in name
    except Exception:
        return (kind or "").strip() == "mock"


def browser_wanted_for_executor(kind: str) -> bool:
    if not browser_enabled():
        return False
    if _is_mock_provider(kind) or _testing_active():
        return (os.environ.get("AGENTFLOW_BROWSER") or "").strip().lower() == "always"
    return True


@dataclass
class BrowserEndpoint:
    kind: str = ""
    container: str = ""
    websocket: str = ""
    workspace: str = ""

    async def dial(self, ctx: Any) -> tuple[Any, Exception | None]:
        if self.kind == "docker":
            return await dial_docker_cdp(ctx, self.container)
        return await dial_websocket_cdp(ctx, self.websocket)


@dataclass
class HostBrowserRecord:
    pid: int = 0
    owner: int = 0
    websocket: str = ""
    port: int = 0
    workspace: str = ""


@dataclass
class HostBrowser:
    cmd: Any
    port: int = 0
    workspace: str = ""
    dir: str = ""
    exited: asyncio.Event | None = None

    async def stop(self) -> None:
        proc = self.cmd
        if proc is not None and getattr(proc, "pid", None):
            exited = self.exited
            if sys.platform != "win32":
                with contextlib.suppress(Exception):
                    os.killpg(proc.pid, signal.SIGTERM)
                if exited is not None:
                    with contextlib.suppress(asyncio.TimeoutError, Exception):
                        await asyncio.wait_for(exited.wait(), timeout=3.0)
                if exited is None or not exited.is_set():
                    with contextlib.suppress(Exception):
                        os.killpg(proc.pid, signal.SIGKILL)
            else:
                with contextlib.suppress(Exception):
                    proc.terminate()
                if exited is not None:
                    with contextlib.suppress(asyncio.TimeoutError, Exception):
                        await asyncio.wait_for(exited.wait(), timeout=3.0)
                if exited is None or not exited.is_set():
                    with contextlib.suppress(Exception):
                        proc.kill()
        with contextlib.suppress(Exception):
            if getattr(proc, "returncode", None) is None:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
        with contextlib.suppress(Exception):
            shutil.rmtree(self.dir, ignore_errors=True)


HOST_BROWSERS: dict[str, HostBrowser] = {}
_DOCKER_LOCKS: dict[str, asyncio.Lock] = {}
_SANDBOX_BROWSER_LOCKS: dict[int, asyncio.Lock] = {}


class CommandError(RuntimeError):
    """A subprocess exited non-zero."""


async def _exec(
    ctx: Any, args: list[str], *, combined: bool = False, timeout: float | None = None
) -> tuple[bytes, Exception | None]:
    if ctx_cancelled(ctx):
        return b"", ctx_error(ctx)
    if args and args[0] == "docker":
        from .container_command import resolve_container_argv

        args = resolve_container_argv(list(args))
    stderr = asyncio.subprocess.STDOUT if combined else asyncio.subprocess.PIPE
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr,
        )
    except Exception as exc:
        return b"", exc
    try:
        communicate = proc.communicate()
        if timeout is None:
            out, _ = await communicate
        else:
            out, _ = await asyncio.wait_for(communicate, timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return b"", RuntimeError("context deadline exceeded")
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise
    if proc.returncode:
        return out or b"", CommandError(f"exit status {proc.returncode}")
    return out or b"", None


def docker_available() -> bool:
    try:
        from .sandbox_docker import docker_available as shared

        return bool(shared())
    except Exception:
        from .container_command import container_available

        return container_available()


async def docker_image_exists(ctx: Any, image: str) -> bool:
    try:
        from .sandbox_docker import docker_image_exists as shared
    except Exception:
        shared = None
    if shared is not None:
        return bool(await maybe_await(shared(ctx, image)))
    if not image.strip() or not docker_available():
        return False
    _, err = await _exec(ctx, ["docker", "image", "inspect", image])
    return err is None


async def lock_docker_image(ctx: Any, image: str) -> tuple[Callable[[], None] | None, Exception | None]:
    try:
        from .sandbox_docker import lock_docker_image as shared
    except Exception:
        shared = None
    if shared is not None:
        outcome = await maybe_await(shared(ctx, image))
        if isinstance(outcome, tuple):
            unlock, err = outcome
            return unlock, err
        return outcome, None
    return await _local_lock_docker_image(ctx, image)


async def _local_lock_docker_image(
    ctx: Any, image: str
) -> tuple[Callable[[], None] | None, Exception | None]:
    while True:
        if ctx_cancelled(ctx):
            return None, ctx_error(ctx)
        lock = _DOCKER_LOCKS.get(image)
        if lock is None:
            lock = asyncio.Lock()
            _DOCKER_LOCKS[image] = lock
        acquire_task = asyncio.ensure_future(lock.acquire())
        if ctx is None:
            await acquire_task
            break
        ctx_task = asyncio.ensure_future(wait_ctx(ctx))
        done, _ = await asyncio.wait({acquire_task, ctx_task}, return_when=asyncio.FIRST_COMPLETED)
        if ctx_task in done and acquire_task not in done:
            acquire_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await acquire_task
            return None, ctx_error(ctx)
        if not ctx_task.done():
            ctx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ctx_task
        break
    released = False

    def unlock() -> None:
        nonlocal released
        if released:
            return
        released = True
        with contextlib.suppress(Exception):
            lock.release()

    return unlock, None


def configured_browser_image() -> str:
    image = (os.environ.get("AGENTFLOW_BROWSER_IMAGE") or "").strip()
    if image:
        return image
    return (os.environ.get("HHCORTEX_BROWSER_RELEASE_IMAGE") or "").strip()


def _browser_assets_dir() -> Path:
    return Path(__file__).resolve().parent / "browser_assets"


def browser_image_name() -> tuple[str, Exception | None]:
    image = configured_browser_image()
    if image:
        return image, None
    root = _browser_assets_dir()
    try:
        entries: list[tuple[str, Path]] = []
        for path in root.rglob("*"):
            if path.is_file():
                rel = "browser_assets/" + path.relative_to(root).as_posix()
                entries.append((rel, path))
        entries.sort(key=lambda item: item[0])
        digest = hashlib.sha256()
        for rel, path in entries:
            raw = path.read_bytes()
            digest.update(f"{rel}\x00{len(raw)}\x00".encode())
            digest.update(raw)
    except Exception as exc:
        return "", exc
    return "agentflow-browser-" + digest.hexdigest()[:16], None


def tail_output(out: bytes | bytearray | str) -> str:
    if isinstance(out, str):
        raw = out.encode("utf-8")
    else:
        raw = bytes(out)
    trimmed = raw.strip()
    if len(trimmed) > 2000:
        trimmed = "…".encode() + trimmed[-2000:]
    return trimmed.decode("utf-8", errors="replace")


async def ensure_browser_image(ctx: Any) -> tuple[str, Exception | None]:
    image, err = browser_image_name()
    if err is not None:
        return "", err
    exists, err = await docker_image_exists(ctx, image), None
    if exists:
        return image, None
    unlock, err = await lock_docker_image(ctx, image)
    if err is not None:
        return "", err
    try:
        if await docker_image_exists(ctx, image):
            return image, None
        if os.environ.get("HHCORTEX_OFFLINE") == "1":
            return "", RuntimeError(f'browser image "{image}" is missing from the offline Docker daemon')
        if configured_browser_image():
            out, err = await _exec(ctx, ["docker", "pull", image], combined=True)
            if err is not None:
                return "", RuntimeError(f"docker pull {image}: {err}: {tail_output(out)}")
            return image, None
        build_dir = tempfile.mkdtemp(prefix="agentflow-browser-build-")
        try:
            root = _browser_assets_dir()
            for name in BROWSER_ASSET_NAMES:
                raw = (root / name).read_bytes()
                dest = Path(build_dir) / name
                dest.write_bytes(raw)
                with contextlib.suppress(Exception):
                    os.chmod(dest, 0o644)
            args = ["build", "-t", image]
            registry = (os.environ.get("AGENTFLOW_BROWSER_NPM_REGISTRY") or "").strip()
            if registry:
                args.extend(["--build-arg", "NPM_REGISTRY=" + registry])
            out, err = await _exec(ctx, ["docker", *args, build_dir], combined=True)
            if err is not None:
                return "", RuntimeError(f"docker build browser image: {err}: {tail_output(out)}")
            return image, None
        finally:
            shutil.rmtree(build_dir, ignore_errors=True)
    finally:
        if unlock is not None:
            unlock()


def browser_device_scale() -> str:
    raw = (os.environ.get("AGENTFLOW_BROWSER_SCALE") or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return "2"
    if raw and math.isfinite(value) and 1 <= value <= 3:
        if value == int(value):
            return str(int(value))
        return repr(value)
    return "2"


def docker_browser_container_name(base: str) -> str:
    return base + "-browser"


def _emit(sink: Callable[[TelemetryEvent], Any] | None, event: TelemetryEvent) -> None:
    if sink is None:
        return
    with contextlib.suppress(Exception):
        sink(event)


async def ensure_docker_browser(
    sandbox: Any,
    ctx: Any,
    run_id: str,
    sink: Callable[[TelemetryEvent], Any] | None,
) -> tuple[MCPServerDefinition | None, Exception | None]:
    ensure_started = getattr(sandbox, "ensure_started", None)
    if callable(ensure_started):
        try:
            outcome = await maybe_await(ensure_started(ctx))
        except Exception as exc:
            return None, exc
        if isinstance(outcome, Exception):
            return None, outcome
    lock = _SANDBOX_BROWSER_LOCKS.setdefault(id(sandbox), asyncio.Lock())
    async with lock:
        image, err = browser_image_name()
        if err is not None:
            return None, err
        if not await docker_image_exists(ctx, image) and sink is not None:
            _emit(
                sink,
                TelemetryEvent(
                    category="sandbox",
                    name="browser.prepare",
                    phase="start",
                    message="首次准备 Agent 浏览器镜像（Chromium + Playwright MCP），可能需要几分钟",
                ),
            )
        try:
            image, err = await asyncio.wait_for(ensure_browser_image(ctx), timeout=15 * 60)
        except TimeoutError:
            return None, RuntimeError("context deadline exceeded")
        if err is not None:
            return None, err
        name = getattr(sandbox, "name", "") or ""
        if callable(name):
            name = name()
        name = docker_browser_container_name(str(name))
        inspect_fmt = (
            '{{.State.Running}}|{{.Config.Image}}|{{index .Config.Labels "'
            + BROWSER_RUN_LABEL
            + '"}}'
        )
        out, inspect_err = await _exec(
            ctx,
            ["docker", "inspect", "-f", inspect_fmt, name],
        )
        if inspect_err is not None or out.strip() != f"true|{image}|{run_id}".encode():
            await _exec(ctx, ["docker", "rm", "-f", name])
            workspace = _sandbox_workspace(sandbox)
            args = [
                "run",
                "-d",
                "--name",
                name,
                "--init",
                "--label",
                f"{BROWSER_RUN_LABEL}={run_id}",
                "--label",
                f"{BROWSER_OWNER_LABEL}={sandbox.name}",
                "--network",
                f"container:{sandbox.name}",
                "--cap-drop=ALL",
                "--security-opt",
                "no-new-privileges",
                "--shm-size",
                "512m",
                "-v",
                f"{workspace}:/workspace",
                "-w",
                "/workspace",
                "-e",
                "AGENTFLOW_BROWSER_OUTPUT=/workspace/.agentflow/browser",
                "-e",
                "AGENTFLOW_BROWSER_SCALE=" + browser_device_scale(),
                image,
            ]
            run_out, run_err = await _exec(ctx, ["docker", *args], combined=True)
            if run_err is not None:
                return None, RuntimeError(
                    f"启动浏览器容器失败: {run_err}: {tail_output(run_out)}"
                )
        ready_err = await wait_docker_browser_ready(ctx, name)
        if ready_err is not None:
            logs, _ = await _exec(
                ctx,
                ["docker", "logs", "--tail", "20", name],
                combined=True,
            )
            return None, RuntimeError(f"{ready_err}: {tail_output(logs)}")
        return (
            MCPServerDefinition(
                id=BROWSER_MCP_SERVER_ID,
                name="Agent 浏览器",
                transport="http",
                url=f"http://127.0.0.1:{BROWSER_MCP_PORT}/mcp",
            ),
            None,
        )


async def wait_docker_browser_ready(ctx: Any, name: str) -> Exception | None:
    probe = (
        f"fetch('http://127.0.0.1:{BROWSER_MCP_PORT}/mcp')"
        ".then(()=>process.exit(0),()=>process.exit(1))"
    )
    deadline = time.monotonic() + 60.0
    while True:
        if ctx_cancelled(ctx):
            return ctx_error(ctx)
        _, err = await _exec(ctx, ["docker", "exec", name, "node", "-e", probe])
        if err is None:
            return None
        if time.monotonic() > deadline:
            return RuntimeError("浏览器 MCP 未在 60s 内就绪")
        if ctx_cancelled(ctx):
            return ctx_error(ctx)
        if not await _sleep_or_ctx(ctx, 0.5):
            return ctx_error(ctx)


async def remove_docker_browser(ctx: Any, base: str) -> None:
    await _exec(ctx, ["docker", "rm", "-f", docker_browser_container_name(base)])


def _go_temp_dir() -> str:
    for key in ("TMPDIR", "TMP", "TEMP"):
        value = os.environ.get(key)
        if value:
            return value
    return tempfile.gettempdir()


def host_browser_dir(run_id: str) -> str:
    return os.path.join(_go_temp_dir(), "agentflow-browser", _UNSAFE_BROWSER_KEY.sub("_", run_id))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        process_query_limited_information = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def process_alive(pid: int) -> bool:
    return _pid_alive(pid)


def _host_browser_record_raw(record: HostBrowserRecord) -> str:
    data: dict[str, Any] = {"pid": record.pid}
    if record.owner:
        data["owner"] = record.owner
    data["webSocket"] = record.websocket
    data["port"] = record.port
    data["workspace"] = record.workspace
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _read_host_record(path: str) -> HostBrowserRecord | None:
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        return HostBrowserRecord(
            pid=int(data.get("pid") or 0),
            owner=int(data.get("owner") or 0),
            websocket=str(data.get("webSocket") or ""),
            port=int(data.get("port") or 0),
            workspace=str(data.get("workspace") or ""),
        )
    except (TypeError, ValueError):
        return None


async def ensure_host_browser(
    ctx: Any, workspace: str, run_id: str
) -> tuple[MCPServerDefinition | None, Exception | None]:
    b = HOST_BROWSERS.get(run_id)
    if b is not None and b.exited is not None and b.exited.is_set():
        b = None
    if b is None:
        binary, err = find_chromium()
        if err is not None:
            return None, err
        directory = host_browser_dir(run_id)
        profile = os.path.join(directory, "profile")
        try:
            os.makedirs(profile, mode=0o700, exist_ok=True)
        except Exception as exc:
            return None, exc
        with contextlib.suppress(Exception):
            os.remove(os.path.join(profile, "DevToolsActivePort"))
        args = [
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            "--user-data-dir=" + profile,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--window-size=1280,800",
            "--lang=zh-CN",
            "--force-device-scale-factor=" + browser_device_scale(),
        ]
        if sys.platform == "linux" and hasattr(os, "geteuid") and os.geteuid() == 0:
            args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
        args.append("about:blank")
        try:
            kwargs: dict[str, Any] = {
                "stdin": asyncio.subprocess.DEVNULL,
                "stdout": asyncio.subprocess.DEVNULL,
                "stderr": asyncio.subprocess.DEVNULL,
            }
            if sys.platform != "win32":
                kwargs["start_new_session"] = True
            proc = await asyncio.create_subprocess_exec(binary, *args, **kwargs)
        except Exception as exc:
            return None, RuntimeError(f"启动 Chromium 失败: {exc}")
        exited = asyncio.Event()
        b = HostBrowser(cmd=proc, workspace=workspace, dir=directory, exited=exited)
        loop = asyncio.get_running_loop()
        loop.create_task(_watch_host_process(proc, exited))
        port, path, err = await wait_dev_tools_active_port(ctx, profile, exited)
        if err is not None:
            await b.stop()
            return None, err
        b.port = port
        record = HostBrowserRecord(
            pid=getattr(proc, "pid", 0) or 0,
            owner=os.getpid(),
            websocket=f"ws://127.0.0.1:{port}{path}",
            port=port,
            workspace=workspace,
        )
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            endpoint_path = os.path.join(directory, "endpoint.json")
            Path(endpoint_path).write_text(_host_browser_record_raw(record), encoding="utf-8")
            with contextlib.suppress(Exception):
                os.chmod(endpoint_path, 0o600)
        except Exception as exc:
            await b.stop()
            return None, exc
        HOST_BROWSERS[run_id] = b
    command = "npx"
    args = ["-y", PLAYWRIGHT_MCP_PACKAGE]
    bin_path = shutil.which("playwright-mcp")
    if bin_path:
        command, args = bin_path, []
    args.extend(
        [
            "--cdp-endpoint",
            f"http://127.0.0.1:{b.port}",
            "--shared-browser-context",
            "--output-dir",
            os.path.join(workspace, ".agentflow", "browser"),
        ]
    )
    return (
        MCPServerDefinition(
            id=BROWSER_MCP_SERVER_ID,
            name="Agent 浏览器",
            transport="stdio",
            command=command,
            args=args,
        ),
        None,
    )


async def _watch_host_process(proc: Any, exited: asyncio.Event) -> None:
    try:
        await proc.wait()
    except Exception:
        pass
    finally:
        exited.set()


async def _sleep_or_exited(exited: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(exited.wait(), timeout=seconds)


async def _sleep_or_ctx(ctx: Any, seconds: float) -> bool:
    if ctx_cancelled(ctx):
        return False
    if ctx is None:
        await asyncio.sleep(seconds)
        return True
    ctx_task = asyncio.ensure_future(wait_ctx(ctx))
    try:
        done, _ = await asyncio.wait({ctx_task}, timeout=seconds)
        return ctx_task not in done
    finally:
        if not ctx_task.done():
            ctx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ctx_task


async def wait_dev_tools_active_port(
    ctx: Any, profile: str, exited: asyncio.Event
) -> tuple[int, str, Exception | None]:
    deadline = time.monotonic() + 20.0
    port_file = os.path.join(profile, "DevToolsActivePort")
    while True:
        try:
            raw = Path(port_file).read_text(encoding="utf-8")
        except Exception:
            raw = ""
        if raw:
            lines = [line.strip() for line in raw.splitlines()]
            if len(lines) >= 2 and re.fullmatch(r"[+-]?[0-9]+", lines[0] or ""):
                port = int(lines[0])
                if port > 0:
                    return port, lines[1], None
        if time.monotonic() > deadline:
            return 0, "", RuntimeError("Chromium 未在 20s 内开放调试端口")
        if exited.is_set():
            return 0, "", RuntimeError("Chromium 启动后立即退出")
        if ctx_cancelled(ctx):
            return 0, "", ctx_error(ctx)
        waiters: set[asyncio.Future[Any]] = {asyncio.ensure_future(exited.wait())}
        ctx_task: asyncio.Future[Any] | None = None
        if ctx is not None:
            ctx_task = asyncio.ensure_future(wait_ctx(ctx))
            waiters.add(ctx_task)
        try:
            done, _ = await asyncio.wait(waiters, timeout=0.2, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in waiters:
                if not task.done():
                    task.cancel()
            for task in waiters:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if ctx_task is not None and ctx_task in done:
            return 0, "", ctx_error(ctx)
        if exited.is_set():
            return 0, "", RuntimeError("Chromium 启动后立即退出")


async def stop_host_browsers(workspace: str) -> None:
    stopping: list[HostBrowser] = []
    for run_id, browser in list(HOST_BROWSERS.items()):
        if browser.workspace == workspace:
            stopping.append(browser)
            HOST_BROWSERS.pop(run_id, None)
    for browser in stopping:
        await browser.stop()


async def reap_host_browsers() -> None:
    reap_orphan_host_browsers()
    while True:
        await asyncio.sleep(60.0)
        reap_orphan_host_browsers()
        stopping: list[HostBrowser] = []
        for run_id, browser in list(HOST_BROWSERS.items()):
            exited = browser.exited is not None and browser.exited.is_set()
            if exited or not os.path.exists(browser.workspace):
                stopping.append(browser)
                HOST_BROWSERS.pop(run_id, None)
        for browser in stopping:
            await browser.stop()


def reap_orphan_host_browsers() -> None:
    root = os.path.join(_go_temp_dir(), "agentflow-browser")
    try:
        names = os.listdir(root)
    except OSError:
        return
    for entry in names:
        directory = os.path.join(root, entry)
        record = _read_host_record(os.path.join(directory, "endpoint.json"))
        if record is None:
            continue
        if record.owner <= 0 or record.owner == os.getpid() or process_alive(record.owner):
            continue
        if record.pid > 0 and process_alive(record.pid):
            with contextlib.suppress(Exception):
                if sys.platform != "win32":
                    os.killpg(record.pid, signal.SIGKILL)
                else:
                    os.kill(record.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            shutil.rmtree(directory, ignore_errors=True)


def find_chromium() -> tuple[str, Exception | None]:
    configured = (os.environ.get("AGENTFLOW_CHROMIUM") or "").strip()
    if configured:
        try:
            os.stat(configured)
        except Exception as exc:
            return "", RuntimeError(f"AGENTFLOW_CHROMIUM={configured} 不可用: {exc}")
        return configured, None
    for name in (
        "chromium",
        "chromium-browser",
        "google-chrome-stable",
        "google-chrome",
        "chrome",
        "microsoft-edge",
    ):
        path = shutil.which(name)
        if path:
            return path, None
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    home = os.path.expanduser("~")
    if home and home != "~":
        for pattern in (
            ".cache/ms-playwright/chromium-*/chrome-linux*/chrome",
            "Library/Caches/ms-playwright/chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
            "Library/Caches/ms-playwright/chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        ):
            candidates.extend(glob.glob(os.path.join(home, pattern)))
    for path in candidates:
        try:
            if not os.path.isdir(path):
                os.stat(path)
                return path, None
        except OSError:
            continue
    return "", RuntimeError(
        "本机未找到 Chromium/Chrome；运行 .ci/ensure-chromium.sh 安装，或设置 AGENTFLOW_CHROMIUM"
    )


async def host_dev_tools_alive(ctx: Any, port: int) -> bool:
    if port <= 0 or ctx_cancelled(ctx):
        return False
    try:
        import httpx
    except ImportError:  # pragma: no cover
        return False
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            response = await client.get(f"http://127.0.0.1:{port}/json/version")
            return response.status_code == 200
    except Exception:
        return False


async def lookup_browser_endpoint(
    ctx: Any, run_id: str
) -> tuple[BrowserEndpoint | None, bool]:
    record = _read_host_record(os.path.join(host_browser_dir(run_id), "endpoint.json"))
    if (
        record is not None
        and record.pid > 0
        and _pid_alive(record.pid)
        and await host_dev_tools_alive(ctx, record.port)
    ):
        return (
            BrowserEndpoint(
                kind="local",
                websocket=record.websocket,
                workspace=record.workspace,
            ),
            True,
        )
    if not docker_available():
        return None, False
    out, err = await _exec(
        ctx,
        [
            "docker",
            "ps",
            "--filter",
            f"label={BROWSER_RUN_LABEL}={run_id}",
            "--format",
            "{{.Names}}",
        ],
    )
    if err is not None:
        return None, False
    for name in str(out.decode("utf-8", errors="replace")).split():
        return BrowserEndpoint(kind="docker", container=name), True
    return None, False


async def browser_running(ctx: Any, run_id: str) -> bool:
    _, ok = await lookup_browser_endpoint(ctx, run_id)
    return ok


def unwrap_sandbox(sb: Any) -> Any:
    while sb is not None:
        unwrapper = getattr(sb, "unwrap", None)
        if not callable(unwrapper):
            return sb
        next_sb = unwrapper()
        if next_sb is sb:
            return sb
        sb = next_sb
    return None


def _sandbox_workspace(sandbox: Any) -> str:
    if sandbox is None:
        return ""
    value = getattr(sandbox, "workspace", "")
    if callable(value):
        try:
            value = value()
        except Exception:
            value = ""
    return str(value or "")


def _sandbox_driver_name(sandbox: Any) -> str:
    driver = getattr(sandbox, "driver", "")
    if callable(driver):
        try:
            driver = driver()
        except Exception:
            driver = ""
    return str(driver or "").strip().lower()


def _sandbox_kind(sandbox: Any) -> str:
    if sandbox is None:
        return "host"
    for module_name, class_name, kind in (
        ("sandbox_docker", "DockerSandbox", "docker"),
        ("sandbox_local", "LocalSandbox", "host"),
        ("sandbox_process", "ProcessSandbox", "host"),
    ):
        try:
            module = __import__(f"{__package__}.{module_name}", fromlist=[class_name])
            cls = getattr(module, class_name, None)
            if isinstance(cls, type) and isinstance(sandbox, cls):
                return kind
        except Exception:
            continue
    name = type(sandbox).__name__.lower()
    if "docker" in name:
        return "docker"
    if "local" in name or "process" in name:
        return "host"
    driver = _sandbox_driver_name(sandbox)
    if driver == "docker":
        return "docker"
    if driver in ("local", "process", "bwrap", "seatbelt"):
        return "host"
    if hasattr(sandbox, "ensure_started") and getattr(sandbox, "name", ""):
        return "docker"
    return "unknown"


async def ensure_sandbox_browser(
    ctx: Any,
    sb: Any,
    workspace: str,
    run_id: str,
    sink: Callable[[TelemetryEvent], Any] | None,
) -> MCPServerDefinition | None:
    if not browser_enabled() or not (run_id or "").strip():
        return None
    inner = unwrap_sandbox(sb)
    if inner is None:
        server, err = await ensure_host_browser(ctx, workspace, run_id)
    else:
        kind = _sandbox_kind(inner)
        if kind == "docker":
            server, err = await ensure_docker_browser(inner, ctx, run_id, sink)
        elif kind == "host":
            inner_workspace = _sandbox_workspace(inner) or workspace
            server, err = await ensure_host_browser(ctx, inner_workspace, run_id)
        else:
            return None
    if err is not None:
        if sink is not None:
            _emit(
                sink,
                TelemetryEvent(
                    category="sandbox",
                    name="browser.unavailable",
                    level="warn",
                    message="Agent 浏览器未就绪，本节点不提供浏览器工具：" + str(err),
                ),
            )
        return None
    return server


def browser_usage_hint(servers: list[MCPServerDefinition], lang: str) -> str:
    for server in servers:
        if server.id == BROWSER_MCP_SERVER_ID:
            if lang == locale.ENGLISH:
                return (
                    "\n### Agent browser\nThis run has a shared Chromium browser (mcp__"
                    + BROWSER_MCP_SERVER_ID
                    + "__* via Playwright). Use it to open pages, click, fill forms, and take screenshots. "
                    "The user can watch and take control from the run panel. Use a fresh snapshot if they "
                    "change the page. Put screenshots and related output in `.agentflow/browser/`.\n"
                )
            return (
                "\n### Agent 浏览器\n本运行自带一个真实 Chromium（mcp__"
                + BROWSER_MCP_SERVER_ID
                + "__*，Playwright MCP）。打开网页、点击、填表、截图都用它，不要自己安装或启动浏览器。用户能在任务面板实时看到并接管同一个浏览器；看到页面被用户改动时以当前快照为准。截图等输出写在 `.agentflow/browser/`。\n"
            )
    return ""


__all__ = [
    "BROWSER_ASSET_NAMES",
    "BROWSER_MCP_PORT",
    "BROWSER_MCP_SERVER_ID",
    "BROWSER_OWNER_LABEL",
    "BROWSER_RUN_LABEL",
    "HOST_BROWSERS",
    "PLAYWRIGHT_MCP_PACKAGE",
    "BrowserEndpoint",
    "HostBrowser",
    "HostBrowserRecord",
    "browser_device_scale",
    "browser_enabled",
    "browser_image_name",
    "browser_running",
    "browser_usage_hint",
    "browser_wanted_for_executor",
    "configured_browser_image",
    "docker_available",
    "docker_browser_container_name",
    "docker_image_exists",
    "ensure_browser_image",
    "ensure_docker_browser",
    "ensure_host_browser",
    "ensure_sandbox_browser",
    "find_chromium",
    "host_browser_dir",
    "host_dev_tools_alive",
    "lock_docker_image",
    "lookup_browser_endpoint",
    "process_alive",
    "reap_host_browsers",
    "reap_orphan_host_browsers",
    "remove_docker_browser",
    "stop_host_browsers",
    "tail_output",
    "unwrap_sandbox",
    "wait_dev_tools_active_port",
    "wait_docker_browser_ready",
]