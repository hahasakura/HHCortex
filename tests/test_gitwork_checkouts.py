"""Git worktree checkout and ghost branch cleanup tests."""

from __future__ import annotations

import os
import pathlib

import pytest
from test_gitwork_support import run_git, run_git_args, write_file

import hhcortex.gitwork as gw


def test_unbound_workspace_repositories_keep_relative_clone_paths(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "root"
    for rel in ("receipts/.git", "teams/ledger/.git", ".agentflow/cache/.git", "drafts"):
        (root / rel).mkdir(parents=True)
    paths = [repo.workspace_dir for repo in gw.UnboundWorkspaceRepositories(str(root))]
    assert paths == ["receipts", "teams/ledger"]
    (root / ".git").mkdir()
    roots = gw.UnboundWorkspaceRepositories(str(root))
    assert not roots


async def test_checkouts_finds_clones_below_the_workspace(tmp_path: pathlib.Path) -> None:
    root = tmp_path

    def clone(rel: str, remote: str) -> str:
        directory = root / rel
        directory.mkdir(parents=True)
        run_git(directory, "init", "-q")
        run_git(directory, "commit", "-q", "--allow-empty", "-m", "x")
        if remote:
            run_git(directory, "remote", "add", "origin", remote)
        return run_git(directory, "rev-parse", "HEAD")

    web = clone("web", "https://github.com/acme/web.git")
    run_git(root / "web", "checkout", "-q", "-b", "fix")
    run_git(root / "web", "commit", "-q", "--allow-empty", "-m", "y")
    fix = run_git(root / "web", "rev-parse", "HEAD")
    nested = clone("src/api", "git@github.com:acme/api.git")
    clone(".cache/hidden", "https://github.com/acme/hidden.git")
    clone("a/b/too-deep", "https://github.com/acme/deep.git")

    got = {c.dir: c for c in await gw.Checkouts(None, str(root))}
    assert len(got) == 2
    c = got["web"]
    assert c.remotes == ["https://github.com/acme/web.git"]
    assert len(c.heads) == 2
    assert web in c.heads
    assert fix in c.heads
    c = got["src/api"]
    assert c.remotes == ["git@github.com:acme/api.git"]
    assert c.heads == [nested]


async def test_checkouts_does_not_run_repository_configured_programs(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    marker = outside / "ran"
    script = outside / "evil.sh"
    script.write_text(f'#!/bin/sh\necho ran >> {marker.as_posix()}\nexit 0\n', encoding="utf-8")
    script.chmod(0o755)

    repo = root / "web"
    repo.mkdir()
    run_git(repo, "init", "-q")
    run_git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    run_git(repo, "remote", "add", "origin", "https://github.com/acme/web.git")
    hooks = repo / "hooks"
    hooks.mkdir()
    for hook in ("reference-transaction", "post-index-change", "pre-commit"):
        link = hooks / hook
        try:
            os.symlink(script, link)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks are not available on this platform")
    for key, value in {
        "core.fsmonitor": str(script),
        "core.hooksPath": str(hooks),
        "core.pager": str(script),
        "core.askPass": str(script),
        "credential.helper": "!" + str(script),
    }.items():
        run_git(repo, "config", key, value)

    elsewhere = outside / "host-repo"
    elsewhere.mkdir()
    run_git(elsewhere, "init", "-q")
    run_git(elsewhere, "commit", "-q", "--allow-empty", "-m", "host")
    linked = root / "linked"
    linked.mkdir()
    write_file(linked, ".git", "gitdir: " + str(elsewhere / ".git") + "\n")

    got = await gw.Checkouts(None, str(root))
    assert len(got) == 1
    assert got[0].dir == "web"
    assert len(got[0].remotes) == 1
    assert len(got[0].heads) == 1
    assert not marker.exists()


# --- Ghost branch cleanup ---


async def test_delete_remote_work_branch_and_cleanup_local_sop_branch(tmp_path: pathlib.Path) -> None:
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    remote.mkdir()
    run_git_args(remote, "init", "--bare", "-b", "main")
    work.mkdir()
    run_git_args(work, "init", "-b", "main")
    run_git(work, "remote", "add", "origin", str(remote))
    write_file(work, "README.md", "hello\n")
    run_git(work, "add", "README.md")
    run_git(work, "commit", "-m", "init")
    run_git(work, "push", "-u", "origin", "main")

    ghost_branch = "agentflow/issue-99-ghost"
    await gw.ContinueSOPCheckout(None, str(work), ghost_branch)
    run_git(work, "push", "-u", "origin", ghost_branch)
    write_file(work, "draft.txt", "user edit\n")

    deleted_local = await gw.CleanupLocalSOPBranch(None, str(work), ghost_branch, "main")
    assert deleted_local is True
    assert run_git(work, "symbolic-ref", "--short", "HEAD") == "main"
    assert run_git(work, "branch", "--list", ghost_branch) == ""
    assert (work / "draft.txt").read_text(encoding="utf-8") == "user edit\n"

    deleted_remote = await gw.DeleteRemoteWorkBranch(None, str(remote), ghost_branch)
    assert deleted_remote is True
    deleted_again = await gw.DeleteRemoteWorkBranch(None, str(remote), ghost_branch)
    assert deleted_again is False