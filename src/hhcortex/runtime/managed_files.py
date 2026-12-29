"""Workspace-confined file helpers.

Every operation rejects symlink components and paths that escape
the workspace root.
"""

from __future__ import annotations

import errno
import inspect
import os
import re
import secrets
import stat
import time
from collections.abc import Iterable
from typing import Any


def from_slash(path: str) -> str:
    """Convert slashes to the native separator without cleaning."""
    if os.sep == "\\":
        return path.replace("/", "\\")
    return path


def to_slash(path: str) -> str:
    """Convert native separators to forward slashes."""
    if os.sep == "\\":
        return path.replace("\\", "/")
    return path


def clean_native(path: str) -> str:
    """Clean a path after converting slashes."""
    return os.path.normpath(from_slash(path))


def is_local_path(rel: str) -> bool:
    """Check whether a native path is local to the workspace root."""
    if rel == "" or os.path.isabs(rel) or rel[0] in ("/", "\\"):
        return False
    if len(rel) >= 2 and rel[1] == ":":
        return False
    parts = re.split(r"[\\/]", rel)
    return all(part != ".." for part in parts)


def go_quote(value: str) -> str:
    """Format a double-quoted string literal for error messages."""
    out = ['"']
    for ch in value:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _split_native(rel: str) -> list[str]:
    return [part for part in re.split(r"[\\/]", rel) if part != ""]


def reject_workspace_symlinks(root: str, rel: str) -> None:
    """Reject any existing symlink component below root."""
    current = ""
    for part in _split_native(rel):
        current = os.path.join(current, part) if current else part
        try:
            info = os.lstat(os.path.join(root, current))
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"workspace path is a symlink: {current}")


def open_workspace_path(workspace: str, target: str) -> tuple[str, str]:
    """Validate target under workspace and return (absolute root, relative path)."""
    base = os.path.abspath(workspace)
    target_abs = os.path.abspath(target)
    try:
        rel = os.path.relpath(target_abs, base)
    except ValueError as exc:
        raise ValueError(f"invalid workspace file path {go_quote(target_abs)}") from exc
    if not is_local_path(rel) or rel == ".":
        raise ValueError(f"invalid workspace file path {go_quote(target_abs)}")
    reject_workspace_symlinks(base, rel)
    return base, rel


def read_workspace_file(workspace: str, target: str) -> bytes:
    base, rel = open_workspace_path(workspace, target)
    with open(os.path.join(base, rel), "rb") as handle:
        return handle.read()


def _rand_text() -> str:
    return secrets.token_hex(13).upper()


def write_managed_file(workspace: str, target: str, content: bytes | str, mode: int) -> None:
    write_managed_reader(workspace, target, content, mode)


def _as_bytes_chunks(content: Any) -> Iterable[bytes]:
    if hasattr(content, "read"):
        while True:
            chunk = content.read(65536)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            yield chunk
        return
    if isinstance(content, str):
        content = content.encode("utf-8")
    yield bytes(content)


def write_managed_reader(workspace: str, target: str, content: Any, mode: int) -> None:
    base, rel = open_workspace_path(workspace, target)
    target_abs = os.path.join(base, rel)
    try:
        info = os.lstat(target_abs)
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"managed path is not a regular file: {target}")
    parent_rel = os.path.dirname(rel)
    parent = os.path.join(base, parent_rel) if parent_rel else base
    temp_rel = os.path.join(parent_rel, ".agentflow-write-" + _rand_text()) if parent_rel else (
        ".agentflow-write-" + _rand_text()
    )
    temp_abs = os.path.join(base, temp_rel)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(temp_abs, flags, mode)
    try:
        handle = os.fdopen(fd, "wb")
        try:
            for chunk in _as_bytes_chunks(content):
                handle.write(chunk)
            handle.flush()
            handle.close()
        except BaseException:
            try:
                handle.close()
            except OSError:
                pass
            raise
        for attempt in range(5):
            try:
                os.replace(temp_abs, target_abs)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 4:
                    raise
                try:
                    os.chmod(target_abs, stat.S_IWRITE)
                except OSError:
                    pass
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(temp_abs)
        except OSError:
            pass
        raise
    _ = parent, errno


__all__ = [
    "clean_native",
    "from_slash",
    "go_quote",
    "is_local_path",
    "maybe_await",
    "open_workspace_path",
    "read_workspace_file",
    "reject_workspace_symlinks",
    "to_slash",
    "write_managed_file",
    "write_managed_reader",
]