"""Git repository cache tests."""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import sys

import pytest
from test_gitwork_support import cache_test_commit, run_git

import hhcortex.gitwork as gw
from hhcortex import procwatch
from hhcortex.gitwork import repository_cache


def test_repository_cache_path_rejects_unsafe_ids(tmp_path: pathlib.Path) -> None:
    root = str(tmp_path)
    assert gw.RepositoryCachePath(root, "service") == os.path.join(root, "service.git")
    for ident in ("", "../escape", "a/b", ".hidden", "a..b", "-flag"):
        assert gw.RepositoryCachePath(root, ident) == ""
    assert gw.RepositoryCachePath("", "service") == ""


async def test_clone_from_repository_cache_keeps_an_independent_checkout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[safe]\n\tbareRepository = explicit\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    origin = tmp_path / "origin"
    origin.mkdir()
    run_git(origin, "init", "-q", "-b", "main")
    first = cache_test_commit(origin, "a.txt")
    run_git(origin, "checkout", "-q", "-b", "feature")
    feature = cache_test_commit(origin, "b.txt")
    run_git(origin, "checkout", "-q", "main")
    remote = origin.as_uri()
    root = tmp_path / "cache"

    workspace = tmp_path / "ws1"
    workspace.mkdir()
    await gw.CloneFromRepositoryCache(
        None,
        str(root),
        "service",
        remote,
        "main",
        str(workspace),
        gw.CloneOptions(single_branch=True),
        procwatch.Options(),
    )
    cache = root / "service.git"
    assert run_git(cache, "--git-dir=.", "config", "gc.auto") == "0"
    assert run_git(workspace, "rev-parse", "HEAD") == first
    assert run_git(workspace, "remote", "get-url", "origin") == remote
    assert not (workspace / ".git" / "objects" / "info" / "alternates").exists()

    next_head = cache_test_commit(origin, "c.txt")
    branch_workspace = tmp_path / "ws2"
    branch_workspace.mkdir()
    await gw.CloneFromRepositoryCache(
        None,
        str(root),
        "service",
        remote,
        "feature",
        str(branch_workspace),
        gw.CloneOptions(shallow=True),
        procwatch.Options(),
    )
    assert run_git(branch_workspace, "rev-parse", "HEAD") == feature
    assert run_git(branch_workspace, "rev-list", "--count", "HEAD") == "1"
    assert run_git(cache, "--git-dir=.", "rev-list", "--count", "refs/heads/feature") == "2"
    assert run_git(cache, "--git-dir=.", "rev-parse", "refs/heads/main") == next_head

    # Cancellation cancels the awaiting task while it waits on the cache lock;
    # the cache must stay untouched.
    cancelled_workspace = tmp_path / "ws-cancelled"
    cancelled_workspace.mkdir()
    unlock = await gw.lock_repository_cache(None, str(cache))
    try:
        task = asyncio.create_task(
            gw.CloneFromRepositoryCache(
                None,
                str(root),
                "service",
                remote,
                "main",
                str(cancelled_workspace),
                gw.CloneOptions(),
                procwatch.Options(),
            )
        )
        await asyncio.sleep(0.15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        unlock()
    assert run_git(cache, "--git-dir=.", "rev-parse", "refs/heads/main") == next_head

    def _rmtree_force(path: pathlib.Path) -> None:
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    item.chmod(0o600)
                except OSError:
                    pass
        shutil.rmtree(path)

    _rmtree_force(cache)
    run_git(workspace, "fsck", "--full")
    run_git(branch_workspace, "fsck", "--full")


async def test_clone_from_repository_cache_replaces_a_broken_cache(tmp_path: pathlib.Path) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    run_git(origin, "init", "-q", "-b", "main")
    head = cache_test_commit(origin, "a.txt")
    root = tmp_path / "cache"
    broken = root / "service.git"
    broken.mkdir(parents=True)
    (broken / "junk").write_text("x", encoding="utf-8")
    directory = gw.RepositoryCachePath(str(root), "service")
    remote = origin.as_uri()
    workspace = tmp_path / "ws1"
    workspace.mkdir()
    await gw.CloneFromRepositoryCache(
        None, str(root), "service", remote, "main", str(workspace), gw.CloneOptions(), procwatch.Options()
    )
    assert run_git(directory, "--git-dir=.", "rev-parse", "refs/heads/main") == head
    assert not (pathlib.Path(directory) / "junk").exists()

    nonempty = tmp_path / "ws2"
    nonempty.mkdir()
    notes = nonempty / "notes"
    notes.write_text("keep", encoding="utf-8")
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.CloneFromRepositoryCache(
            None, str(root), "service", remote, "main", str(nonempty), gw.CloneOptions(), procwatch.Options()
        )
    assert notes.read_text(encoding="utf-8") == "keep"


async def test_repository_cache_refresh_follows_remote_default_branch(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "cache"
    origin = tmp_path / "origin"
    origin.mkdir()
    run_git(origin, "init", "-q", "-b", "previous")
    cache_test_commit(origin, "a.txt")
    remote = origin.as_uri()

    async def clone(workspace: pathlib.Path) -> None:
        workspace.mkdir()
        await gw.CloneFromRepositoryCache(
            None, str(root), "service", remote, "previous", str(workspace), gw.CloneOptions(), procwatch.Options()
        )

    first_workspace = tmp_path / "ws1"
    await clone(first_workspace)
    run_git(origin, "checkout", "-q", "-b", "new-default")
    workspace = tmp_path / "ws2"
    await clone(workspace)
    assert run_git(workspace, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/new-default"


async def test_repository_cache_checkout_uses_one_timeout(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "cache"
    origin = tmp_path / "origin"
    origin.mkdir()
    run_git(origin, "init", "-q", "-b", "main")
    cache_test_commit(origin, "a.txt")
    remote = origin.as_uri()
    first_workspace = tmp_path / "ws0"
    first_workspace.mkdir()
    await gw.CloneFromRepositoryCache(
        None, str(root), "service", remote, "main", str(first_workspace), gw.CloneOptions(), procwatch.Options()
    )

    # Waiting for the lock spends the same clone budget.
    unlock = await gw.lock_repository_cache(None, gw.RepositoryCachePath(str(root), "service"))
    try:
        timed_ws = tmp_path / "ws-timed"
        timed_ws.mkdir()
        with pytest.raises(procwatch.StoppedError) as excinfo:
            await gw.CloneFromRepositoryCache(
                None,
                str(root),
                "service",
                remote,
                "main",
                str(timed_ws),
                gw.CloneOptions(),
                procwatch.Options(timeout=0.2, timeout_env=gw.CLONE_TIMEOUT_ENV),
            )
        assert procwatch.stopped(excinfo.value)
        assert gw.CLONE_TIMEOUT_ENV in str(excinfo.value)
    finally:
        unlock()

    # Copying from the cache is bounded by the same budget. Use a Python
    # wrapper around real git so the timeout path also runs on Windows.
    real_git = shutil.which("git")
    assert real_git is not None
    marker = tmp_path / "local-clone"
    wrapper = tmp_path / "git-wrapper.py"
    wrapper.write_text(
        "import pathlib, subprocess, sys, time\n"
        "marker, real, *args = sys.argv[1:]\n"
        "if 'clone --progress --no-local --branch' in ' '.join(args):\n"
        "    pathlib.Path(marker).write_text('started', encoding='utf-8')\n"
        "    time.sleep(8)\n"
        "raise SystemExit(subprocess.call([real, *args]))\n",
        encoding="utf-8",
    )
    original = repository_cache.local_git_command

    def wrapped(ctx, dir_option, directory, *args):
        argv, environment = original(ctx, dir_option, directory, *args)
        return [sys.executable, str(wrapper), str(marker), real_git, *argv[1:]], environment

    repository_cache.local_git_command = wrapped
    try:
        slow_ws = tmp_path / "ws-slow"
        slow_ws.mkdir()
        with pytest.raises(procwatch.StoppedError) as excinfo:
            await gw.CloneFromRepositoryCache(
                None,
                str(root),
                "service",
                remote,
                "main",
                str(slow_ws),
                gw.CloneOptions(),
                procwatch.Options(timeout=5, timeout_env=gw.CLONE_TIMEOUT_ENV),
            )
        assert procwatch.stopped(excinfo.value)
        assert gw.CLONE_TIMEOUT_ENV in str(excinfo.value)
        assert marker.exists()
    finally:
        repository_cache.local_git_command = original