"""Workspace tree reclamation helpers."""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import stat

RECLAIMED_WORKSPACE_PREFIX = ".workspace-reclaim-"


def reclaim_workspace_tree(path: str) -> None:
    reclaimed = os.path.join(os.path.dirname(path), RECLAIMED_WORKSPACE_PREFIX + secrets.token_hex(13).upper())
    try:
        os.rename(path, reclaimed)
    except FileNotFoundError:
        return
    try:
        remove_workspace_tree(reclaimed)
    except Exception as exc:
        logging.getLogger(__name__).warning("remove detached workspace %s: %s", reclaimed, exc)


def remove_workspace_tree(path: str) -> None:
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        except PermissionError:
            os.chmod(path, 0o700)
            os.unlink(path)
        return
    try:
        shutil.rmtree(path)
    except PermissionError:
        try:
            make_directories_owner_writable(path)
        except OSError:
            make_directories_owner_writable_win(path)
        try:
            shutil.rmtree(path)
        except PermissionError:
            # Read-only files (for example module cache files) block Windows removal.
            if os.name == "nt":
                _make_files_writable(path)
                shutil.rmtree(path)
            else:
                raise


def _make_files_writable(path: str) -> None:
    for root, dirs, files in os.walk(path):
        for name in files:
            target = os.path.join(root, name)
            if not os.path.islink(target):
                try:
                    os.chmod(target, stat.S_IMODE(os.lstat(target).st_mode) | stat.S_IWRITE)
                except OSError:
                    pass
        for name in dirs:
            target = os.path.join(root, name)
            if not os.path.islink(target):
                try:
                    os.chmod(target, stat.S_IMODE(os.lstat(target).st_mode) | 0o700)
                except OSError:
                    pass


def make_directories_owner_writable_win(path: str) -> None:
    if os.name != "nt":
        raise PermissionError(path)
    _make_files_writable(path)


def make_directories_owner_writable(path: str) -> None:
    try:
        info = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    opened = os.stat(path)
    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
        raise RuntimeError(f"{path} was replaced while it was being removed")
    _make_dir_writable_under(path, "")


def _make_dir_writable_under(base: str, rel: str) -> None:
    target = os.path.join(base, rel) if rel else base
    try:
        info = os.lstat(target)
    except OSError:
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o700 != 0o700:
        try:
            os.chmod(target, mode | 0o700)
        except OSError:
            pass
    try:
        entries = list(os.scandir(target))
    except OSError:
        return
    for entry in entries:
        try:
            child_info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(child_info.st_mode):
            child_rel = os.path.join(rel, entry.name) if rel else entry.name
            _make_dir_writable_under(base, child_rel)


__all__ = [
    "RECLAIMED_WORKSPACE_PREFIX",
    "make_directories_owner_writable",
    "reclaim_workspace_tree",
    "remove_workspace_tree",
]