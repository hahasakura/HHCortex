"""Workspace file preview for the Agent browser."""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
import os
import posixpath
import stat
from collections.abc import Callable
from typing import Any

from hhcortex.domain.models import BrowserHTTPResponse, BrowserState

from . import browser_devserver
from .browser_cdp import ctx_cancelled, ctx_error, maybe_await, wait_ctx
from .browser_devserver import DEV_SERVER_BODY_LIMIT

DOCKER_WORKSPACE_ROOT = "/workspace"

WORKSPACE_FILE_OK = 0
WORKSPACE_FILE_MISSING = 44
WORKSPACE_FILE_OUTSIDE = 45
WORKSPACE_FILE_DIRECTORY = 46
WORKSPACE_FILE_TOO_LARGE = 47
WORKSPACE_FILE_NO_INDEX_HTML = 48

# workspaceFileScript prints a workspace file inside the sidecar:
# node -e script ROOT PATH LIMIT. Symlinks are resolved before the
# containment check, and a directory serves its index.html.
WORKSPACE_FILE_SCRIPT = (
    'const fs=require("fs"),path=require("path");const[root0,p,limit]=process.argv.slice(1);'
    'const real=f=>{try{return fs.realpathSync(f)}catch(e){process.exit(44)}};const root=real(root0);'
    'const inside=r=>r===root||r.startsWith(root.endsWith("/")?root:root+"/");'
    'let r=real(p);if(!inside(r))process.exit(45);let st=fs.statSync(r);'
    'if(st.isDirectory()){if(!p.endsWith("/"))process.exit(46);const i=path.join(r,"index.html");if(!fs.existsSync(i))process.exit(48);'
    'r=real(i);if(!inside(r))process.exit(45);st=fs.statSync(r);}'
    'if(!st.isFile())process.exit(44);if(st.size>+limit)process.exit(47);process.stdout.write(fs.readFileSync(r),()=>process.exit(0));'
)

WORKSPACE_FILE_EXEC: Callable[..., Any] | None = None

_MIME_BY_EXT = {
    ".avif": "image/avif",
    ".css": "text/css; charset=utf-8",
    ".gif": "image/gif",
    ".htm": "text/html; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".mjs": "text/javascript; charset=utf-8",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
    ".webp": "image/webp",
    ".xml": "text/xml; charset=utf-8",
}


async def _workspace_file_exec(
    ctx: Any, container: str, file: str
) -> tuple[bytes, int, Exception | None]:
    hook = WORKSPACE_FILE_EXEC
    if hook is not None:
        try:
            outcome = await maybe_await(hook(ctx, container, file))
        except Exception as exc:
            return b"", 0, exc
        if isinstance(outcome, tuple):
            if len(outcome) == 2:
                body, code = outcome
                return _as_bytes(body), int(code or 0), None
            if len(outcome) >= 3:
                body, code, err = outcome[0], outcome[1], outcome[2]
                if err is not None and not isinstance(err, Exception):
                    err = RuntimeError(str(err))
                return _as_bytes(body), int(code or 0), err
        if outcome is None:
            return b"", 0, RuntimeError("workspace file exec returned no result")
        return _as_bytes(outcome), WORKSPACE_FILE_OK, None
    if ctx_cancelled(ctx):
        return b"", 0, ctx_error(ctx)
    args = [
        "docker",
        "exec",
        container,
        "node",
        "-e",
        WORKSPACE_FILE_SCRIPT,
        DOCKER_WORKSPACE_ROOT,
        file,
        str(DEV_SERVER_BODY_LIMIT),
    ]
    from .container_command import resolve_container_argv

    args = resolve_container_argv(args)
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as exc:
        return b"", 0, exc
    communicate = proc.communicate()
    try:
        if ctx is None:
            out, _ = await communicate
        else:
            comm_task = asyncio.ensure_future(communicate)
            ctx_task = asyncio.ensure_future(wait_ctx(ctx))
            done, _ = await asyncio.wait(
                {comm_task, ctx_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if ctx_task in done and comm_task not in done:
                comm_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await comm_task
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
                return b"", 0, ctx_error(ctx)
            if not ctx_task.done():
                ctx_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await ctx_task
            out, _ = comm_task.result()
    except Exception as exc:
        with contextlib.suppress(Exception):
            proc.kill()
        return b"", 0, exc
    code = proc.returncode or 0
    if WORKSPACE_FILE_MISSING <= code <= WORKSPACE_FILE_NO_INDEX_HTML:
        return b"", code, None
    if code != 0:
        return b"", 0, RuntimeError(f"exit status {code}")
    return _as_bytes(out), WORKSPACE_FILE_OK, None


def _as_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return bytes(value)


def _endpoint_field(endpoint: Any, name: str, default: str = "") -> str:
    if endpoint is None:
        return default
    if isinstance(endpoint, dict):
        value = endpoint.get(name, default)
    else:
        value = getattr(endpoint, name, default)
    if value is None:
        return default
    return str(value)


async def _lookup_endpoint(ctx: Any, run_id: str) -> tuple[Any, bool]:
    hook = browser_devserver.DEV_SERVER_LOOKUP
    try:
        if hook is None:
            from .browser import lookup_browser_endpoint

            outcome = await maybe_await(lookup_browser_endpoint(ctx, run_id))
        else:
            outcome = await maybe_await(hook(ctx, run_id))
    except Exception:
        return None, False
    if outcome is None:
        return None, False
    if isinstance(outcome, tuple) and len(outcome) >= 2:
        return outcome[0], bool(outcome[1])
    return outcome, True


def _eval_symlinks(path: str) -> str | None:
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        return None


def _inside(real_root: str, candidate: str) -> bool:
    try:
        rel = os.path.relpath(candidate, real_root)
    except ValueError:
        return False
    return rel != ".." and not rel.startswith(".." + os.sep)


def serve_workspace_file(root: str, file: str, limit: int) -> tuple[bytes, int]:
    real_root = _eval_symlinks(root)
    if real_root is None:
        return b"", WORKSPACE_FILE_MISSING
    real = _eval_symlinks(file)
    if real is None:
        return b"", WORKSPACE_FILE_MISSING
    if not _inside(real_root, real):
        return b"", WORKSPACE_FILE_OUTSIDE
    try:
        info = os.stat(real)
    except OSError:
        return b"", WORKSPACE_FILE_MISSING
    if stat.S_ISDIR(info.st_mode):
        if not file.endswith("/"):
            return b"", WORKSPACE_FILE_DIRECTORY
        index = _eval_symlinks(os.path.join(real, "index.html"))
        if index is None:
            return b"", WORKSPACE_FILE_NO_INDEX_HTML
        if not _inside(real_root, index):
            return b"", WORKSPACE_FILE_OUTSIDE
        try:
            info = os.stat(index)
        except OSError:
            return b"", WORKSPACE_FILE_NO_INDEX_HTML
        real = index
    if not stat.S_ISREG(info.st_mode):
        return b"", WORKSPACE_FILE_MISSING
    if info.st_size > limit:
        return b"", WORKSPACE_FILE_TOO_LARGE
    try:
        with open(real, "rb") as handle:
            body = handle.read()
    except OSError:
        return b"", WORKSPACE_FILE_MISSING
    return body, WORKSPACE_FILE_OK


def _mime_type_by_extension(ext: str) -> str:
    if not ext:
        return ""
    if ext in _MIME_BY_EXT:
        return _MIME_BY_EXT[ext]
    lowered = ext.lower()
    if lowered in _MIME_BY_EXT:
        return _MIME_BY_EXT[lowered]
    guessed, _ = mimetypes.guess_type("file" + lowered)
    if not guessed:
        return ""
    if guessed.startswith("text/") and "charset" not in guessed.lower():
        guessed += "; charset=utf-8"
    return guessed


def _detect_content_type(body: bytes) -> str:
    sample = body[:512]
    if not sample:
        return "text/plain; charset=utf-8"
    if sample.startswith(b"\xef\xbb\xbf"):
        text = sample[3:]
        stripped = text.lstrip().lower()
        if stripped.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
            return "text/html; charset=utf-8"
        return "text/plain; charset=utf-8"
    stripped = sample.lstrip().lower()
    html_prefixes = (
        b"<!doctype html",
        b"<html",
        b"<head",
        b"<body",
        b"<script",
        b"<iframe",
        b"<h1",
        b"<div",
        b"<p",
        b"<font",
        b"<table",
        b"<a",
        b"<style",
        b"<title",
        b"<b",
        b"<br",
        b"<form",
        b"<!--",
    )
    if stripped.startswith(html_prefixes):
        return "text/html; charset=utf-8"
    if sample.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if sample.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if sample.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if sample.startswith(b"%PDF-"):
        return "application/pdf"
    if b"\x00" in sample:
        return "application/octet-stream"
    return "text/plain; charset=utf-8"


async def handle_workspace_file(
    ctx: Any, run_id: str, file: str
) -> tuple[BrowserState, Exception | None]:
    if not file.startswith("/") or "\x00" in file:
        return BrowserState(), ValueError("无效的工作区文件路径")
    endpoint, ok = await _lookup_endpoint(ctx, run_id)
    if not ok:
        return (
            BrowserState(
                available=False,
                reason="Agent 浏览器尚未启动：工作区文件预览需要它所在的执行环境",
            ),
            None,
        )
    kind = _endpoint_field(endpoint, "kind")
    body: bytes | bytearray | str = b""
    code = 0
    err: Exception | None = None
    if kind == "docker":
        body, code, err = await _workspace_file_exec(
            ctx, _endpoint_field(endpoint, "container"), file
        )
    elif _endpoint_field(endpoint, "workspace") == "":
        return (
            BrowserState(
                available=True,
                kind=kind,
                reason="无法确定 Agent 浏览器的工作区目录",
            ),
            None,
        )
    else:
        body, code = serve_workspace_file(
            _endpoint_field(endpoint, "workspace"), file, DEV_SERVER_BODY_LIMIT
        )
    if err is not None:
        return (
            BrowserState(
                available=True,
                kind=kind,
                reason="读取工作区文件失败：" + str(err),
            ),
            None,
        )

    def text(status: int, message: str) -> tuple[BrowserState, Exception | None]:
        return (
            BrowserState(
                available=True,
                kind=kind,
                http=BrowserHTTPResponse(
                    status=status,
                    header={"Content-Type": ["text/plain; charset=utf-8"]},
                    body=message.encode("utf-8"),
                ),
            ),
            None,
        )

    if code == WORKSPACE_FILE_OK:
        pass
    elif code == WORKSPACE_FILE_MISSING:
        return text(404, "文件不存在：" + file)
    elif code == WORKSPACE_FILE_OUTSIDE:
        return text(403, "只能预览工作区内的文件")
    elif code == WORKSPACE_FILE_DIRECTORY:
        # The gateway adds the slash, so relative links resolve in the directory.
        return (
            BrowserState(
                available=True,
                kind=kind,
                http=BrowserHTTPResponse(status=301),
            ),
            None,
        )
    elif code == WORKSPACE_FILE_NO_INDEX_HTML:
        return text(404, "目录下没有 index.html：" + file)
    elif code == WORKSPACE_FILE_TOO_LARGE:
        return (
            BrowserState(
                available=True,
                kind=kind,
                reason=f"文件超过 {DEV_SERVER_BODY_LIMIT >> 20} MB，预览暂不支持",
            ),
            None,
        )
    name = file
    if name.endswith("/"):
        name += "index.html"
    ext = posixpath.splitext(name)[1]
    content_type = _mime_type_by_extension(ext)
    raw_body = _as_bytes(body)
    if content_type == "":
        content_type = _detect_content_type(raw_body)
    return (
        BrowserState(
            available=True,
            kind=kind,
            http=BrowserHTTPResponse(
                status=200,
                header={"Content-Type": [content_type]},
                body=raw_body,
            ),
        ),
        None,
    )


__all__ = [
    "DEV_SERVER_BODY_LIMIT",
    "DOCKER_WORKSPACE_ROOT",
    "WORKSPACE_FILE_DIRECTORY",
    "WORKSPACE_FILE_EXEC",
    "WORKSPACE_FILE_MISSING",
    "WORKSPACE_FILE_NO_INDEX_HTML",
    "WORKSPACE_FILE_OK",
    "WORKSPACE_FILE_OUTSIDE",
    "WORKSPACE_FILE_SCRIPT",
    "WORKSPACE_FILE_TOO_LARGE",
    "handle_workspace_file",
    "serve_workspace_file",
]