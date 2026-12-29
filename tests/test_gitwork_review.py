"""Git review helper tests."""

from __future__ import annotations

import os
import pathlib
import shutil

from test_gitwork_support import run_git, work_branch_fixture, write_file

import hhcortex.gitwork as gw
from hhcortex.domain.models import RepositoryContext


async def test_workspace_review_diff_shows_committed_changes_against_frozen_baseline(
    tmp_path: pathlib.Path,
) -> None:
    _remote, checkout = work_branch_fixture(tmp_path)
    await gw.RecordBaseline(checkout, "main")
    write_file(checkout, "code.txt", "committed change\n")
    write_file(checkout, "mcporter.json", "local credential fixture\n")
    run_git(checkout, "add", "code.txt", "mcporter.json")
    run_git(checkout, "commit", "-qm", "Deliver code")
    write_file(checkout, "code.txt", "working tree draft\n")
    repositories = [
        RepositoryContext(name="Application"),
        RepositoryContext(name="Outside workspace", workspace_dir="../source"),
    ]
    got = await gw.WorkspaceReviewDiff(None, checkout, repositories)
    assert len(got) == 2
    assert got[0].problem == ""
    assert got[1].problem == "checkout_unavailable"
    assert "+committed change" in got[0].diff
    assert "credential fixture" not in got[0].diff
    assert "working tree draft" not in got[0].diff
    run_git(checkout, "gc")
    for detached in (False, True):
        if detached:
            run_git(checkout, "checkout", "--detach")
        packed = await gw.WorkspaceReviewDiff(
            None, checkout, [RepositoryContext(name="Application")]
        )
        assert len(packed) == 1
        assert packed[0].problem == ""
        assert packed[0].diff == got[0].diff


async def test_review_snapshot_uses_only_git_object_files_and_fresh_metadata(
    tmp_path: pathlib.Path,
) -> None:
    _remote, checkout = work_branch_fixture(tmp_path)
    workspace = gw.WorkspaceRoot(checkout)
    try:
        metadata = gw.workspace_checkout_metadata(workspace, ".")
        await gw.RecordBaseline(checkout, "main")
        baseline = gw.reviewBaseline(workspace, metadata.dir)
        snapshot, head = await gw.reviewSnapshot(None, workspace, metadata, baseline)
        assert head == baseline
        try:
            names = sorted(os.listdir(snapshot))
            assert names == ["HEAD", "config", "objects", "refs"]
            config = (pathlib.Path(snapshot) / "config").read_text(encoding="utf-8")
            assert config == "[core]\nattributesFile = " + os.devnull + "\n"
        finally:
            shutil.rmtree(snapshot, ignore_errors=True)
    finally:
        workspace.close()


async def test_workspace_review_diff_uses_linked_worktree_frozen_baseline(
    tmp_path: pathlib.Path,
) -> None:
    remote, main_checkout = work_branch_fixture(tmp_path)
    workspace = str(pathlib.Path(main_checkout).parent)
    linked = str(pathlib.Path(workspace) / "linked")
    run_git(main_checkout, "worktree", "add", "-q", "-b", "work", linked, "origin/main")
    await gw.RecordBaseline(main_checkout, "main")
    bound = gw.WithWorkspaceCheckoutRoot(None, workspace)
    exists = await gw.ExistingSOPCheckout(bound, linked, remote)
    assert exists is True
    repositories = [RepositoryContext(name="Application", workspace_dir="linked")]
    got = await gw.WorkspaceReviewDiff(None, workspace, repositories)
    assert len(got) == 1
    assert got[0].problem == "baseline_unavailable"
    await gw.RecordBaselineContext(bound, linked, "main")
    write_file(linked, "code.txt", "linked change\n")
    run_git(linked, "add", "code.txt")
    run_git(linked, "commit", "-qm", "Deliver code")
    run_git(linked, "update-ref", "refs/remotes/origin/main", "HEAD")
    await gw.RecordBaselineContext(bound, linked, "main")
    run_git(main_checkout, "gc")
    got = await gw.WorkspaceReviewDiff(None, workspace, repositories)
    assert len(got) == 1
    assert got[0].problem == ""
    assert "+linked change" in got[0].diff
    got = await gw.WorkspaceReviewDiff(
        None, linked, [RepositoryContext(name="Application")]
    )
    assert len(got) == 1
    assert got[0].problem == "checkout_unavailable"