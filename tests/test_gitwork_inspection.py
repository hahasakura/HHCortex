"""Git workspace inspection tests."""

from __future__ import annotations

import pathlib

import pytest
from test_gitwork_support import run_git, run_git_args, work_branch_fixture, write_file

import hhcortex.gitwork as gw


async def test_offline_workspace_git_overrides_fsmonitor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "repo"
    directory.mkdir()
    run_git_args(tmp_path, "init", "-q", str(directory))
    run_git(directory, "config", "core.fsmonitor", "true")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "unused.git"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")

    out = await gw.RunOfflineWorkspaceGit(None, str(directory), "config", "--get", "core.fsmonitor")
    assert out == b"\n"


async def test_workspace_inspection_supports_linked_checkout(tmp_path: pathlib.Path) -> None:
    _remote, main_checkout = work_branch_fixture(tmp_path)
    root = str(pathlib.Path(main_checkout).parent)
    linked = str(pathlib.Path(root) / "linked-inspection")
    run_git(main_checkout, "worktree", "add", "-q", "-b", "linked-inspection", linked, "origin/main")
    ctx = gw.WithWorkspaceCheckoutRoot(None, root)
    await gw.RecordBaselineContext(ctx, linked, "main")
    assert not await gw.WorkspaceHasRepoWork(ctx, linked)
    write_file(linked, "notes.txt", "notes\n")
    assert await gw.WorkspaceHasRepoWork(ctx, linked)
    inventory = await gw.PatchInventoryContext(ctx, linked)
    assert inventory is not None
    assert b"notes.txt" in inventory


async def test_workspace_inspection_rejects_metadata_outside_run(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "root"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    run_git(other, "init", "-q")
    (root / ".git").write_text("gitdir: " + str(other / ".git") + "\n", encoding="utf-8")
    with pytest.raises((gw.WorkspaceMetadataError, ValueError, OSError)):
        await gw.RunOfflineWorkspaceGit(None, str(root), "status", "--porcelain")