"""Workspace reclamation and restricted-tree removal tests.

The Unix-only mode and symlink-swap race tests are skipped on Windows. The Docker preview integration test is omitted because it requires a real Docker daemon; existing preview validation/error coverage lives in test_runtime_workspace_misc.py and the remaining Docker overlap is recorded in docs/proposals/python-test-migration-gap.md.
"""

from __future__ import annotations

import os
import shutil
import stat
import threading
import time
from pathlib import Path

import pytest

from hhcortex.runtime.sandbox_manager import Manager
from hhcortex.runtime.workspace_remove import (
    RECLAIMED_WORKSPACE_PREFIX,
    remove_workspace_tree,
)

POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX-only removal behavior")


@pytest.mark.asyncio
async def test_reclaim_except_removes_detached_files_and_keeps_restored_checkout(
    tmp_path: Path,
) -> None:
    manager = Manager(str(tmp_path))
    restored = Path(manager.run_workspace("run-restored"))
    detached = tmp_path / (RECLAIMED_WORKSPACE_PREFIX + "earlier-failure")
    for directory in (restored, detached):
        directory.mkdir(mode=0o700)
        (directory / "notes.txt").write_bytes(b"content")

    removed, err = await manager.reclaim_except(["run-restored"])
    assert err is None
    assert removed == 1
    assert not detached.exists()
    assert (restored / "notes.txt").read_bytes() == b"content"


def _symlink(target: str | Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


@POSIX
def test_remove_workspace_tree_removes_restricted_directories_only(tmp_path: Path) -> None:
    parent = tmp_path
    outside = parent / "outside"
    (outside / "child").mkdir(parents=True)
    os.chmod(outside, 0o555)
    workspace = parent / "workspace"
    nested = workspace / "pkg" / "mod" / "example.org" / "fixture@v1.0.0"
    locked = workspace / "locked"
    nested.mkdir(parents=True)
    locked.mkdir(parents=True)
    for file_path in (nested / "go.mod", locked / "secret"):
        file_path.write_bytes(b"x")
        os.chmod(file_path, 0o444)
    _symlink(outside, workspace / "pkg" / "outside-link")
    modes = [
        (nested, 0o555),
        (nested.parent, 0o555),
        (workspace / "pkg" / "mod", 0o500),
        (workspace / "pkg", 0o555),
        (locked, 0o000),
        (workspace, 0o555),
    ]
    for directory, mode in modes:
        os.chmod(directory, mode)
    try:
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            with pytest.raises(PermissionError):
                shutil.rmtree(workspace)
        remove_workspace_tree(str(workspace))
        assert not os.path.lexists(workspace)
        info = os.stat(outside)
        assert stat.S_IMODE(info.st_mode) == 0o555
        assert (outside / "child").exists()
        remove_workspace_tree(str(workspace))
    finally:
        for directory in (
            nested,
            nested.parent,
            workspace / "pkg" / "mod",
            workspace / "pkg",
            locked,
            workspace,
        ):
            if directory.exists():
                os.chmod(directory, 0o700)
        for file_path in (nested / "go.mod", locked / "secret"):
            if file_path.exists():
                os.chmod(file_path, 0o600)
        if workspace.exists():
            shutil.rmtree(workspace, ignore_errors=True)
        if outside.exists():
            os.chmod(outside, 0o700)
            os.chmod(outside / "child", 0o700)


@POSIX
def test_remove_workspace_tree_keeps_outside_directory_when_root_is_swapped(
    tmp_path: Path,
) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    parent = tmp_path
    outside = parent / "outside"
    (outside / "sub").mkdir(parents=True)
    os.chmod(outside / "sub", 0o555)
    os.chmod(outside, 0o555)
    workspace = parent / "ws"
    moved = parent / "ws-moved"
    link = parent / "ws-link"
    _symlink(outside, link)

    def make_workspace() -> None:
        locked = workspace / "locked"
        locked.mkdir(parents=True)
        (locked / "f").write_bytes(b"x")
        os.chmod(locked / "f", 0o444)
        os.chmod(locked, 0o555)

    def outside_changed() -> str:
        for directory in (outside, outside / "sub"):
            try:
                info = os.stat(directory)
            except OSError:
                return str(directory)
            if stat.S_IMODE(info.st_mode) != 0o555:
                return str(directory)
        return ""

    try:
        deadline = time.monotonic() + 3
        iteration = 0
        while time.monotonic() < deadline:
            make_workspace()
            stop = threading.Event()

            def swap(stopped: threading.Event = stop) -> None:
                while not stopped.is_set():
                    try:
                        os.rename(workspace, moved)
                    except OSError:
                        continue
                    try:
                        os.rename(link, workspace)
                    except OSError:
                        pass
                    try:
                        os.rename(workspace, link)
                    except OSError:
                        pass
                    try:
                        os.rename(moved, workspace)
                    except OSError:
                        pass

            worker = threading.Thread(target=swap, daemon=True)
            worker.start()
            try:
                remove_workspace_tree(str(workspace))
            finally:
                stop.set()
                worker.join()
            changed = outside_changed()
            if changed:
                pytest.fail(f"iteration {iteration}: directory outside workspace changed: {changed}")
            if not os.path.lexists(link):
                try:
                    info = os.lstat(workspace)
                except FileNotFoundError:
                    info = None
                if info is not None and stat.S_ISLNK(info.st_mode):
                    os.rename(workspace, link)
                else:
                    _symlink(outside, link)
            if os.path.lexists(moved):
                remove_workspace_tree(str(workspace))
                if os.path.lexists(moved) and not os.path.lexists(workspace):
                    os.rename(moved, workspace)
            remove_workspace_tree(str(workspace))
            iteration += 1
    finally:
        for candidate in (workspace, moved):
            if os.path.lexists(candidate) and not os.path.islink(candidate):
                os.chmod(candidate, 0o700)
                shutil.rmtree(candidate, ignore_errors=True)
            elif os.path.lexists(candidate):
                os.unlink(candidate)
        if os.path.lexists(link):
            os.unlink(link)
        for directory in (outside / "sub", outside):
            if directory.exists():
                os.chmod(directory, 0o700)
