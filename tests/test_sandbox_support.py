"""Reusable fake sandbox manager/sandbox for engine tests on any platform.

The engine tests exercise real workflows through the sandbox contract.  On
Windows there is no POSIX sandbox tooling, so these fakes emulate the tiny
subset of the manager and sandbox surfaces the engine relies on while keeping
the workspace on the host filesystem.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from typing import Any

from hhcortex.runtime.sandbox_manager import safe_id


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, asyncio.Event):
        return ctx.is_set()
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            if cancelled():
                return True
        except TypeError:
            pass
    elif cancelled is True:
        return True
    for name in ("is_set", "is_cancelled"):
        fn = getattr(ctx, name, None)
        if callable(fn):
            try:
                if fn():
                    return True
            except TypeError:
                pass
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            if done():
                return True
        except TypeError:
            pass
    err = getattr(ctx, "err", None)
    if callable(err):
        try:
            if err() is not None:
                return True
        except Exception:
            pass
    return False


def _decode_printf(text: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == "r":
                out.append("\r")
            elif nxt == "\\":
                out.append("\\")
            else:
                out.append("\\" + nxt)
            i += 2
            continue
        if ch == "%" and i + 1 < len(text) and text[i + 1] == "%":
            out.append("%")
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


_WHILE_RE = re.compile(
    r"^while\s+\[\s*!\s*-e\s+(.+?)\s*\];\s*do\s+sleep\s+([0-9.]+);\s*done$"
)


class FakeSandbox:
    def __init__(self, manager: FakeSandboxManager, run_id: str, workspace: str) -> None:
        self.manager = manager
        self._run_id = run_id
        self._workspace = workspace
        self._credentials: Any = None
        self.closed = False

    def id(self) -> str:
        return self._run_id

    def workspace(self) -> str:
        return self._workspace

    def driver(self) -> str:
        return "local"

    def unwrap(self) -> FakeSandbox:
        return self

    def set_credentials(self, credentials: Any) -> None:
        self._credentials = credentials

    def detach(self) -> None:
        return None

    async def close(self, ctx: Any = None) -> None:
        del ctx
        self.closed = True

    def _resolve(self, path: str) -> str:
        path = _strip_quotes(path)
        if os.path.isabs(path):
            return path
        return os.path.join(self._workspace, *path.replace("\\", "/").split("/"))

    async def _wait_for_file(self, ctx: Any, path: str) -> tuple[str, BaseException | None]:
        target = self._resolve(path)
        while True:
            if _ctx_cancelled(ctx):
                return "", RuntimeError("context canceled")
            if os.path.exists(target):
                return "", None
            await asyncio.sleep(0.02)

    async def exec(self, ctx: Any, spec: Any, sink: Any = None) -> tuple[str, BaseException | None]:
        del sink
        argv = getattr(spec, "argv", None)
        if argv is None and isinstance(spec, dict):
            argv = spec.get("argv")
        if not argv:
            argv = []
        if len(argv) >= 3 and argv[0] in ("sh", "bash") and argv[1] in ("-c", "-lc"):
            bound = str(argv[2])
        else:
            bound = " ".join(str(part) for part in argv)
        lines: list[str] = []
        for raw in bound.split("\n"):
            stripped = raw.strip()
            if stripped == "":
                continue
            if stripped.startswith("export "):
                continue
            if stripped.startswith("cd -- ") or stripped.startswith("cd "):
                continue
            lines.append(stripped)
        command = "\n".join(lines).strip()
        if _ctx_cancelled(ctx):
            return "", RuntimeError("context canceled")
        if command in ("", ":", "true"):
            return "", None
        if command == "false":
            return "", RuntimeError("exit status 1")
        match = re.match(r"^exit\s+([0-9]+)$", command)
        if match:
            code = int(match.group(1))
            if code == 0:
                return "", None
            return "", RuntimeError(f"exit status {code}")
        match = _WHILE_RE.match(command)
        if match:
            return await self._wait_for_file(ctx, match.group(1))
        match = re.match(r"^test\s+-(e|f|d)\s+(.+)$", command)
        if match:
            flag, target = match.group(1), self._resolve(match.group(2))
            if flag == "e":
                ok = os.path.exists(target)
            elif flag == "f":
                ok = os.path.isfile(target)
            else:
                ok = os.path.isdir(target)
            if ok:
                return "", None
            return "", RuntimeError("exit status 1")
        match = re.match(r"^mkdir\s+-p\s+(.+)$", command)
        if match:
            os.makedirs(self._resolve(match.group(1)), exist_ok=True)
            return "", None
        match = re.match(r"^printf\s+(.*?)(?:\s*>\s*(.+))?$", command)
        if match:
            raw_text = _strip_quotes(match.group(1))
            text = _decode_printf(raw_text)
            target = match.group(2)
            if target:
                full = self._resolve(target)
                parent = os.path.dirname(full)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(full, "w", encoding="utf-8", newline="") as handle:
                    handle.write(text)
                return "", None
            return text, None
        match = re.match(r"^echo\s+(.+?)(?:\s*>\s*(.+))?$", command)
        if match:
            text = _decode_printf(_strip_quotes(match.group(1))) + "\n"
            target = match.group(2)
            if target:
                full = self._resolve(target)
                parent = os.path.dirname(full)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(full, "w", encoding="utf-8", newline="") as handle:
                    handle.write(text)
                return "", None
            return text, None
        return "", RuntimeError(f"fake sandbox: unsupported command: {command}")


class FakeSandboxManager:
    def __init__(self, root: str) -> None:
        self.root = root
        os.makedirs(root, exist_ok=True)

    def get_root(self) -> str:
        return self.root

    Root = get_root

    def run_workspace(self, run_id: str) -> str:
        return os.path.join(self.root, safe_id(run_id))

    RunWorkspace = run_workspace

    async def acquire_run_in(
        self,
        ctx: Any,
        run_id: str,
        workspace_run_id: str,
        profile: Any,
        requirements: Any,
        credentials: Any,
        resources: Any,
    ) -> tuple[FakeSandbox | None, BaseException | None]:
        del ctx, profile, requirements, resources
        if (workspace_run_id or "").strip() == "":
            workspace_run_id = run_id
        workspace = self.run_workspace(workspace_run_id)
        os.makedirs(workspace, mode=0o700, exist_ok=True)
        sandbox = FakeSandbox(self, safe_id(run_id), workspace)
        sandbox.set_credentials(credentials)
        return sandbox, None

    AcquireRunIn = acquire_run_in

    async def destroy_run(self, run_id: str) -> BaseException | None:
        shutil.rmtree(self.run_workspace(run_id), ignore_errors=True)
        return None

    DestroyRun = destroy_run

    async def recycle_run(self, run_id: str) -> BaseException | None:
        shutil.rmtree(self.run_workspace(run_id), ignore_errors=True)
        return None

    RecycleRun = recycle_run

    async def discard_run_dependency_cache(self, run_id: str) -> None:
        del run_id

    async def discard_run_container(self, ctx: Any, run_id: str) -> None:
        del ctx, run_id

    async def discard_idle_run_container(self, ctx: Any, run_id: str) -> bool:
        del ctx, run_id
        return False

    async def runs_with_idle_docker_sandbox(
        self, ctx: Any, run_ids: Any
    ) -> tuple[list[str], BaseException | None]:
        del ctx, run_ids
        return [], None

    async def reclaim_dependency_caches(self, live: Any, now: Any = None) -> None:
        del live, now

    async def reclaim_except(self, live: Any) -> tuple[int, BaseException | None]:
        del live
        return 0, None

    async def reclaim_docker_sandboxes(
        self, ctx: Any, live: Any
    ) -> tuple[int, BaseException | None]:
        del ctx, live
        return 0, None

    async def reclaim_cached_docker_images(
        self, ctx: Any, dockerfiles: Any
    ) -> tuple[int, BaseException | None]:
        del ctx, dockerfiles
        return 0, None

    async def docker_image_cached(self, ctx: Any, dockerfile: Any) -> bool:
        del ctx, dockerfile
        return False


__all__ = ["FakeSandbox", "FakeSandboxManager"]
