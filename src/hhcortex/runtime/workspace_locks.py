"""Workspace-wide control write locking and shared control directory refresh."""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import threading
from collections.abc import Callable

from .managed_files import go_quote

_workspace_locks: dict[str, threading.Lock] = {}
_workspace_locks_guard = threading.Lock()


def lock_workspace(workspace: str) -> Callable[[], None]:
    """Lock a workspace path; returns the unlock callback."""
    key = os.path.normpath(workspace)
    key = os.path.abspath(key)
    with _workspace_locks_guard:
        lock = _workspace_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _workspace_locks[key] = lock
    lock.acquire()

    def unlock() -> None:
        lock.release()

    return unlock


def refresh_shared_control_directory(
    workspace: str,
    build: Callable[[str], None],
    *elements: str,
) -> str:
    from .materialize import ensure_control_directory

    if not elements:
        raise ValueError("missing AgentFlow control directory")
    name = elements[-1]
    if name == "" or name == "." or name == ".." or os.path.basename(name) != name:
        raise ValueError(f"invalid AgentFlow control path segment {go_quote(name)}")
    parent = ensure_control_directory(workspace, *elements[:-1])
    target = os.path.join(parent, name)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISDIR(info.st_mode):
        raise RuntimeError(f"managed path is not a real directory: {target}")
    staging = os.path.join(parent, "." + name + ".new-" + secrets.token_hex(13).upper())
    os.mkdir(staging, 0o700)
    try:
        build(staging)
        try:
            same = same_directory_tree(staging, target)
        except OSError:
            same = False
        if same:
            return target
        retired = ""
        try:
            os.lstat(target)
            retired = os.path.join(parent, "." + name + ".old-" + secrets.token_hex(13).upper())
            os.rename(target, retired)
        except FileNotFoundError:
            retired = ""
        try:
            os.rename(staging, target)
        except OSError:
            if retired:
                try:
                    os.rename(retired, target)
                except OSError:
                    pass
            raise
        if retired:
            try:
                shutil.rmtree(retired)
            except OSError:
                try:
                    os.unlink(retired)
                except OSError:
                    pass
        return target
    finally:
        if os.path.lexists(staging):
            try:
                shutil.rmtree(staging)
            except OSError:
                try:
                    os.unlink(staging)
                except OSError:
                    pass


def _collect_tree(root: str) -> dict[str, os.stat_result]:
    entries: dict[str, os.stat_result] = {}
    base_abs = os.path.abspath(root)

    def walk(current: str, rel: str) -> None:
        info = os.lstat(current)
        entries[rel] = info
        if not stat.S_ISDIR(info.st_mode):
            return
        for name in sorted(os.listdir(current)):
            child_abs = os.path.join(current, name)
            child_rel = os.path.join(rel, name) if rel != "." else name
            walk(child_abs, child_rel)

    walk(base_abs, ".")
    return entries


def same_directory_tree(a: str, b: str) -> bool:
    left = _collect_tree(a)
    right = _collect_tree(b)
    if len(left) != len(right):
        return False
    for rel, li in left.items():
        ri = right.get(rel)
        if ri is None:
            return False
        if stat.S_IFMT(li.st_mode) != stat.S_IFMT(ri.st_mode):
            return False
        if rel != "." and stat.S_IMODE(li.st_mode) != stat.S_IMODE(ri.st_mode):
            return False
        if stat.S_ISREG(li.st_mode):
            if li.st_size != ri.st_size:
                return False
            with open(os.path.join(a, rel), "rb") as lf:
                lb = lf.read()
            with open(os.path.join(b, rel), "rb") as rf:
                rb = rf.read()
            if lb != rb:
                return False
        elif stat.S_ISLNK(li.st_mode):
            if os.readlink(os.path.join(a, rel)) != os.readlink(os.path.join(b, rel)):
                return False
    return True


__all__ = ["lock_workspace", "refresh_shared_control_directory", "same_directory_tree"]