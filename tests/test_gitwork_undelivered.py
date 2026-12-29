"""Undelivered work detection tests for gitwork."""

from __future__ import annotations

import pathlib

from test_gitwork_support import run_git, undelivered_fixture, write_file

import hhcortex.gitwork as gw


def undelivered_statuses(work: gw.UndeliveredWork) -> dict[str, str]:
    return {item.path: item.status for item in work.files}


async def test_detect_undelivered_work_clean_checkout(tmp_path: pathlib.Path) -> None:
    _remote, work = undelivered_fixture(tmp_path)
    got = await gw.DetectUndeliveredWork(str(work))
    assert got.empty()
    assert len(got.diff) == 0


async def test_detect_undelivered_work_uncommitted_changes_apply_to_fresh_clone(
    tmp_path: pathlib.Path,
) -> None:
    remote, work = undelivered_fixture(tmp_path)
    write_file(work, "src/app.js", "export const a = 2\n")
    write_file(work, "src/new.js", "export const b = 1\n")
    write_file(work, ".agentflow/result.md", "LOOP report\n")
    write_file(work, "node_modules/x/index.js", "dep\n")
    write_file(work, ".env", "TOKEN=secret\n")

    got = await gw.DetectUndeliveredWork(str(work))
    statuses = undelivered_statuses(got)
    assert statuses == {"src/app.js": "M", "src/new.js": "A"}
    assert got.unpushed_commits == 0
    assert b"secret" not in got.diff
    assert b"LOOP report" not in got.diff

    clone_root = tmp_path / "clones"
    clone_root.mkdir()
    clone = clone_root / "clone"
    run_git(clone_root, "clone", remote, str(clone))
    patch = tmp_path / "undelivered.patch"
    patch.write_bytes(got.diff)
    run_git(clone, "apply", str(patch))
    assert (pathlib.Path(clone) / "src/app.js").read_text(encoding="utf-8") == "export const a = 2\n"
    assert (pathlib.Path(clone) / "src/new.js").read_text(encoding="utf-8") == "export const b = 1\n"


async def test_detect_undelivered_work_unpushed_commits(tmp_path: pathlib.Path) -> None:
    _remote, work = undelivered_fixture(tmp_path)
    run_git(work, "checkout", "-b", "agentflow/issue-7")
    write_file(work, "src/app.js", "export const a = 3\n")
    run_git(work, "commit", "-am", "local only")
    write_file(work, "src/later.js", "later\n")

    got = await gw.DetectUndeliveredWork(str(work))
    assert got.unpushed_commits == 1
    statuses = undelivered_statuses(got)
    assert statuses["src/app.js"] == "M"
    assert statuses["src/later.js"] == "A"

    run_git(work, "add", ".")
    run_git(work, "commit", "-m", "rest")
    run_git(work, "push", "-u", "origin", "agentflow/issue-7")
    got = await gw.DetectUndeliveredWork(str(work))
    assert got.empty()


async def test_detect_undelivered_work_after_merging_newer_remote_applies_to_fresh_clone(
    tmp_path: pathlib.Path,
) -> None:
    remote, work = undelivered_fixture(tmp_path)
    run_git(work, "checkout", "-b", "agentflow/issue-8")
    write_file(work, "src/app.js", "export const a = 4\n")
    run_git(work, "commit", "-am", "local only")

    upstream_root = tmp_path / "upstreams"
    upstream_root.mkdir()
    upstream = upstream_root / "upstream"
    run_git(upstream_root, "clone", remote, str(upstream))
    write_file(upstream, "src/pushed.js", "export const p = 1\n")
    run_git(upstream, "add", ".")
    run_git(upstream, "commit", "-m", "remote moved on")
    run_git(upstream, "push", "origin", "main")
    run_git(work, "fetch", "origin")
    run_git(work, "merge", "--no-edit", "origin/main")

    got = await gw.DetectUndeliveredWork(str(work))
    statuses = undelivered_statuses(got)
    assert statuses == {"src/app.js": "M"}

    clone_root = tmp_path / "clones"
    clone_root.mkdir()
    clone = clone_root / "clone"
    run_git(clone_root, "clone", remote, str(clone))
    patch = tmp_path / "undelivered.patch"
    patch.write_bytes(got.diff)
    run_git(clone, "apply", "--check", str(patch))


async def test_detect_undelivered_work_after_both_remote_branches_moved_names_its_base(
    tmp_path: pathlib.Path,
) -> None:
    remote, work = undelivered_fixture(tmp_path)
    run_git(work, "checkout", "-b", "agentflow/issue-9")
    write_file(work, "src/branch.js", "export const w = 1\n")
    run_git(work, "add", ".")
    run_git(work, "commit", "-m", "pushed work")
    run_git(work, "push", "-u", "origin", "agentflow/issue-9")

    upstream_root = tmp_path / "upstreams"
    upstream_root.mkdir()
    upstream = upstream_root / "upstream"
    run_git(upstream_root, "clone", remote, str(upstream))
    write_file(upstream, "src/main-new.js", "export const m = 1\n")
    run_git(upstream, "add", ".")
    run_git(upstream, "commit", "-m", "main moved on")
    run_git(upstream, "push", "origin", "main")
    run_git(upstream, "checkout", "-b", "agentflow/issue-9", "origin/agentflow/issue-9")
    write_file(upstream, "src/branch-new.js", "export const w2 = 1\n")
    run_git(upstream, "add", ".")
    run_git(upstream, "commit", "-m", "work branch moved on")
    run_git(upstream, "push", "origin", "agentflow/issue-9")

    pushed_work = run_git(work, "rev-parse", "HEAD")
    write_file(work, "src/app.js", "export const a = 9\n")
    run_git(work, "commit", "-am", "local only")
    run_git(work, "fetch", "origin")
    run_git(work, "merge", "--no-edit", "origin/main")

    got = await gw.DetectUndeliveredWork(str(work))
    assert got.base_commit == pushed_work
    assert got.base == pushed_work
    assert got.base_ref == "origin/agentflow/issue-9"
    statuses = undelivered_statuses(got)
    assert statuses.get("src/branch.js", "") == ""
    assert statuses["src/app.js"] == "M"

    clone_root = tmp_path / "clones"
    clone_root.mkdir()
    clone = clone_root / "clone"
    run_git(clone_root, "clone", remote, str(clone))
    run_git(clone, "checkout", "--detach", got.base_commit)
    patch = tmp_path / "undelivered.patch"
    patch.write_bytes(got.diff)
    run_git(clone, "apply", "--check", str(patch))


async def test_detect_undelivered_work_without_remote_history(tmp_path: pathlib.Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    run_git(work, "init", "-b", "main")
    write_file(work, "main.go", "package main\n")
    got = await gw.DetectUndeliveredWork(str(work))
    assert undelivered_statuses(got)["main.go"] == "A"

    run_git(work, "add", ".")
    run_git(work, "commit", "-m", "local root")
    got = await gw.DetectUndeliveredWork(str(work))
    assert got.unpushed_commits == 1
    assert undelivered_statuses(got)["main.go"] == "A"


async def test_detect_undelivered_work_skips_non_checkout(tmp_path: pathlib.Path) -> None:
    work = tmp_path / "dir"
    work.mkdir()
    write_file(work, "notes.txt", "x\n")
    got = await gw.DetectUndeliveredWork(str(work))
    assert got.empty()