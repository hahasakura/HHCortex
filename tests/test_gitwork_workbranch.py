"""Git work-branch, baseline and shared-branch tests."""

from __future__ import annotations

import pathlib
import sys

import pytest
from test_gitwork_support import cache_test_commit, run_git, work_branch_fixture, write_file

import hhcortex.gitwork as gw

# --- Work branches ---


@pytest.mark.parametrize("tracked", [False, True])
async def test_stage_changes_empty_and_excluded_checkouts(tmp_path: pathlib.Path, tracked: bool) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    await gw.C(None, str(workspace), "init", "-q")
    path = workspace / "config" / "mcporter.json"
    path.parent.mkdir(parents=True)
    path.write_text("original", encoding="utf-8")
    if tracked:
        await gw.C(None, str(workspace), "add", "config/mcporter.json")
    await gw.C(
        None,
        str(workspace),
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-qm",
        "baseline",
    )
    path.write_text("changed", encoding="utf-8")
    await gw.stage_changes(None, str(workspace))
    staged = await gw.C(None, str(workspace), "diff", "--cached", "--name-only")
    assert staged.strip() == ""
    write_file(workspace, "source.txt", "source")
    await gw.stage_changes(None, str(workspace))
    await gw.C(
        None,
        str(workspace),
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "source",
    )
    write_file(workspace, "source.txt", "updated")
    await gw.stage_changes(None, str(workspace))
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.C(None, str(workspace), "diff", "--cached", "--exit-code")
    (workspace / "source.txt").unlink()
    await gw.stage_changes(None, str(workspace))
    deleted = await gw.C(None, str(workspace), "diff", "--cached", "--name-status")
    assert deleted.strip() == "D\tsource.txt"


async def test_existing_work_branch_push_and_pull(tmp_path: pathlib.Path) -> None:
    remote, checkout = work_branch_fixture(tmp_path)
    write_file(checkout, "feature.txt", "continued\n")
    head = await gw.PushExistingWorkBranch(None, checkout, "feature/existing", "continue existing work")
    assert head
    assert run_git(remote, "rev-parse", "refs/heads/feature/existing") == head
    branches = run_git(remote, "for-each-ref", "--format=%(refname)", "refs/heads/")
    assert branches.count("\n") == 1
    assert await gw.PullExistingWorkBranch(None, checkout, "feature/existing") == ""


async def test_pull_work_branch_keeps_shallow_checkout_with_known_history(tmp_path: pathlib.Path) -> None:
    branch = "feature/existing"
    remote, peer = work_branch_fixture(tmp_path)
    cache_test_commit(peer, "shared.txt")
    run_git(peer, "push", "-q", "origin", branch)
    checkout = tmp_path / "shallow"
    checkout.mkdir()
    run_git(checkout, "clone", "-q", "--no-local", "--depth=1", "--branch", branch, remote, ".")

    async def pull() -> str:
        head = await gw.PullWorkBranch(None, str(checkout), branch)
        shallow = run_git(checkout, "rev-parse", "--is-shallow-repository")
        assert shallow == "true"
        return head

    assert await pull() == ""
    advanced = cache_test_commit(peer, "advanced.txt")
    run_git(peer, "push", "-q", "origin", branch)
    assert await pull() == advanced
    local = cache_test_commit(checkout, "local.txt")
    assert await pull() == ""
    diverged = cache_test_commit(peer, "peer.txt")
    run_git(peer, "push", "-q", "origin", branch)
    head = await pull()
    assert head and head != local
    assert run_git(checkout, "rev-parse", "HEAD^") == diverged
    assert run_git(checkout, "show", "HEAD:local.txt") == "local.txt"


async def test_pull_work_branch_restores_history_for_older_fork(tmp_path: pathlib.Path) -> None:
    branch = "feature/existing"
    remote, peer = work_branch_fixture(tmp_path)
    remote_head = cache_test_commit(peer, "peer.txt")
    run_git(peer, "push", "-q", "origin", branch)
    run_git(peer, "checkout", "-q", "main")
    cache_test_commit(peer, "new-base.txt")
    run_git(peer, "push", "-q", "origin", "main")
    checkout = tmp_path / "shallow2"
    checkout.mkdir()
    run_git(checkout, "clone", "-q", "--no-local", "--depth=1", "--branch", "main", remote, ".")
    run_git(checkout, "checkout", "-qb", branch)
    cache_test_commit(checkout, "local.txt")
    head = await gw.PullExistingWorkBranch(None, str(checkout), branch)
    assert head
    assert run_git(checkout, "rev-parse", "--is-shallow-repository") == "false"
    run_git(checkout, "merge-base", "--is-ancestor", remote_head, "HEAD")
    assert run_git(checkout, "show", "HEAD:local.txt") == "local.txt"


@pytest.mark.parametrize("tag_only", [False, True])
async def test_existing_work_branch_never_recreates_missing_remote(tmp_path: pathlib.Path, tag_only: bool) -> None:
    remote, checkout = work_branch_fixture(tmp_path)
    sha = run_git(remote, "rev-parse", "refs/heads/feature/existing")
    run_git(remote, "update-ref", "-d", "refs/heads/feature/existing")
    if tag_only:
        run_git(remote, "update-ref", "refs/tags/feature/existing", sha)
    write_file(checkout, "feature.txt", "local work\n")
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.PullExistingWorkBranch(None, checkout, "feature/existing")
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.PushExistingWorkBranch(None, checkout, "feature/existing", "must fail")
    _sha, ok = await gw.RevParse(None, remote, "refs/heads/feature/existing")
    assert not ok
    assert (pathlib.Path(checkout) / "feature.txt").exists()


async def test_existing_work_branch_rejects_non_fast_forward(tmp_path: pathlib.Path) -> None:
    remote, checkout = work_branch_fixture(tmp_path)
    peer = tmp_path / "peer" / "repo"
    peer.parent.mkdir()
    run_git(peer.parent, "clone", "-q", "--branch", "feature/existing", remote, str(peer))
    run_git(peer, "config", "user.name", "Peer")
    run_git(peer, "config", "user.email", "peer@example.com")
    write_file(peer, "peer.txt", "peer work\n")
    run_git(peer, "add", "peer.txt")
    run_git(peer, "commit", "-qm", "peer work")
    run_git(peer, "push", "-q", "origin", "feature/existing")
    remote_head = run_git(remote, "rev-parse", "refs/heads/feature/existing")
    write_file(checkout, "local.txt", "local work\n")
    with pytest.raises((gw.GitError, ValueError, OSError), match="拒绝覆盖"):
        await gw.PushExistingWorkBranch(None, checkout, "feature/existing", "local work")
    assert run_git(remote, "rev-parse", "refs/heads/feature/existing") == remote_head
    await gw.PullExistingWorkBranch(None, checkout, "feature/existing")
    await gw.PushExistingWorkBranch(None, checkout, "feature/existing", "after pull")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell pre-push hook")
async def test_existing_work_branch_lease_rejects_concurrent_deletion(tmp_path: pathlib.Path) -> None:
    remote, checkout = work_branch_fixture(tmp_path)
    write_file(checkout, "local.txt", "local work\n")
    hook = (
        "#!/bin/sh\ngit --git-dir='"
        + remote.replace("'", "'\\''")
        + "' update-ref -d refs/heads/feature/existing\n"
    )
    hook_path = pathlib.Path(checkout) / ".git" / "hooks" / "pre-push"
    hook_path.write_text(hook, encoding="utf-8")
    hook_path.chmod(0o700)
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.PushExistingWorkBranch(None, checkout, "feature/existing", "local work")
    _sha, ok = await gw.RevParse(None, remote, "refs/heads/feature/existing")
    assert not ok


async def test_default_work_branch_may_still_be_created(tmp_path: pathlib.Path) -> None:
    remote, checkout = work_branch_fixture(tmp_path)
    run_git(remote, "update-ref", "-d", "refs/heads/feature/existing")
    await gw.PullWorkBranch(None, checkout, "feature/existing")
    write_file(checkout, "generated.txt", "new issue work\n")
    await gw.PushWorkBranch(None, checkout, "feature/existing", "publish generated branch")
    _sha, ok = await gw.RevParse(None, remote, "refs/heads/feature/existing")
    assert ok


# --- Baseline resolution ---


async def test_resolve_commit_sha_rejects_multi_line_ref(tmp_path: pathlib.Path) -> None:
    _remote, checkout = work_branch_fixture(tmp_path)
    for ref in ["main\n", "main\rHEAD"]:
        with pytest.raises((gw.GitError, ValueError, OSError), match="invalid ref"):
            await gw.resolve_commit_sha(None, checkout, ref)


async def test_resolve_commit_sha_resolves_commit(tmp_path: pathlib.Path) -> None:
    _remote, checkout = work_branch_fixture(tmp_path)
    got = await gw.resolve_commit_sha(None, checkout, "HEAD")
    assert got == run_git(checkout, "rev-parse", "HEAD")


async def test_resolve_baseline_sha_fallback_order(tmp_path: pathlib.Path) -> None:
    _remote, checkout = work_branch_fixture(tmp_path)
    origin_main = run_git(checkout, "rev-parse", "origin/main")
    for base in ["", "  ", "missing-branch"]:
        assert await gw.resolve_baseline_sha(None, checkout, base) == origin_main


async def test_resolve_baseline_sha_falls_back_to_head(tmp_path: pathlib.Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    run_git(workspace, "init", "-q", "-b", "trunk")
    run_git(workspace, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "init")
    got = await gw.resolve_baseline_sha(None, str(workspace), "trunk")
    assert got == run_git(workspace, "rev-parse", "HEAD")


async def test_resolve_baseline_sha_reports_last_candidate_error(tmp_path: pathlib.Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    run_git(workspace, "init", "-q", "-b", "master")
    with pytest.raises((gw.GitError, ValueError, OSError), match="HEAD"):
        await gw.resolve_baseline_sha(None, str(workspace), "master")


# --- Baseline security ---


async def test_record_baseline_reports_git_diagnostic(tmp_path: pathlib.Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    run_git(workspace, "init", "-q", "-b", "master")
    with pytest.raises((gw.GitError, ValueError, OSError), match="missing"):
        await gw.RecordBaseline(str(workspace), "master")


@pytest.mark.parametrize("rel", [".git", ".git/agentflow-baseline"])
@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires privileges")
async def test_record_baseline_rejects_symlinks(tmp_path: pathlib.Path, rel: str) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    victim = outside if rel == ".git" else outside / "keep"
    if rel != ".git":
        victim.write_text("keep", encoding="utf-8")
    target.symlink_to(victim, target_is_directory=rel == ".git")
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.RecordBaseline(str(workspace), "master")
    if rel != ".git":
        assert victim.read_text(encoding="utf-8") == "keep"


async def test_record_baseline_keeps_frozen_checkout(tmp_path: pathlib.Path) -> None:
    _remote, workspace = work_branch_fixture(tmp_path)
    want = run_git(workspace, "rev-parse", "origin/main")
    await gw.RecordBaseline(workspace, "main")
    path = pathlib.Path(gw.BaselinePath(workspace))
    assert path.read_text(encoding="utf-8") == want
    write_file(workspace, "new.txt", "new")
    run_git(workspace, "add", "new.txt")
    run_git(workspace, "commit", "-qm", "advance HEAD")
    await gw.RecordBaseline(workspace, "missing")
    assert path.read_text(encoding="utf-8") == want


async def test_record_baseline_resolves_the_remote_base_branch(tmp_path: pathlib.Path) -> None:
    _remote, checkout = work_branch_fixture(tmp_path)
    write_file(checkout, "feature.txt", "ahead\n")
    run_git(checkout, "add", "feature.txt")
    run_git(checkout, "commit", "-qm", "ahead of main")
    run_git(checkout, "push", "-q", "origin", "feature/existing")
    await gw.RecordBaseline(checkout, " feature/existing ")
    got = pathlib.Path(gw.BaselinePath(checkout)).read_text(encoding="utf-8")
    assert got == run_git(checkout, "rev-parse", "origin/feature/existing")


async def test_record_baseline_never_treats_a_branch_as_an_option(tmp_path: pathlib.Path) -> None:
    for index, branch in enumerate(["--output=pwned", "x\n--batch", "missing-branch"]):
        _remote, checkout = work_branch_fixture(tmp_path / f"case{index}")
        await gw.RecordBaseline(checkout, branch)
        got = pathlib.Path(gw.BaselinePath(checkout)).read_text(encoding="utf-8")
        assert got == run_git(checkout, "rev-parse", "origin/main")
        assert not (pathlib.Path(checkout) / "pwned").exists()


# --- Work branch checkout ---


async def test_verify_off_work_branch(tmp_path: pathlib.Path) -> None:
    _remote, checkout = work_branch_fixture(tmp_path / "a")
    await gw.verify_off_work_branch(None, checkout, "feature/missing", False)
    with pytest.raises((gw.GitError, ValueError, OSError), match="无法读取已有远端分支 feature/missing"):
        await gw.verify_off_work_branch(None, checkout, "feature/missing", True)
    _remote, checkout2 = work_branch_fixture(tmp_path / "b")
    run_git(checkout2, "checkout", "-q", "main")
    with pytest.raises((gw.GitError, ValueError, OSError)) as info:
        await gw.verify_off_work_branch(None, checkout2, "feature/existing", True)
    assert str(info.value) == "工作区未检出已有工作分支 feature/existing"
    _remote, checkout3 = work_branch_fixture(tmp_path / "c")
    await gw.verify_off_work_branch(None, checkout3, "feature/existing", True)


async def test_work_branch_sync_off_branch_parity(tmp_path: pathlib.Path) -> None:
    _remote, checkout = work_branch_fixture(tmp_path)
    run_git(checkout, "checkout", "-q", "main")
    want = "工作区未检出已有工作分支 feature/existing"
    with pytest.raises((gw.GitError, ValueError, OSError)) as info:
        await gw.PushExistingWorkBranch(None, checkout, "feature/existing", "must fail")
    assert str(info.value) == want
    with pytest.raises((gw.GitError, ValueError, OSError)) as info:
        await gw.PullExistingWorkBranch(None, checkout, "feature/existing")
    assert str(info.value) == want
    assert await gw.PushWorkBranch(None, checkout, "feature/existing", "skip") == ""
    assert await gw.PullWorkBranch(None, checkout, "feature/existing") == ""


# --- Shared fixtures ---


async def test_merge_work_into_shared_branch_pushes_merge_commit(tmp_path: pathlib.Path) -> None:
    remote, seed = work_branch_fixture(tmp_path / "fixture")
    run_git(remote, "branch", "preview", "main")
    run_git(seed, "checkout", "-q", "main")
    run_git(seed, "commit", "--allow-empty", "-qm", "advance base past the fork")
    run_git(seed, "push", "-q", "origin", "main")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    run_git(checkout, "clone", "-q", "--depth=1", "--no-local", "-b", "main", remote, ".")
    run_git(checkout, "checkout", "-qb", "feature/existing")
    run_git(checkout, "config", "user.name", "Test")
    run_git(checkout, "config", "user.email", "test@example.com")
    write_file(checkout, "feature.txt", "work\n")
    run_git(checkout, "add", "feature.txt")
    run_git(checkout, "commit", "-qm", "work commit")
    work_head = run_git(checkout, "rev-parse", "HEAD")
    base = run_git(remote, "rev-parse", "refs/heads/preview")
    head, conflicts = await gw.MergeWorkIntoSharedBranch(None, str(checkout), "feature/existing", "preview")
    assert head
    assert conflicts == []
    assert run_git(checkout, "rev-parse", "--is-shallow-repository") == "false"
    assert run_git(remote, "rev-parse", "refs/heads/preview") == head
    assert run_git(remote, "log", "-1", "--format=%s", "preview") == "Merge branch 'feature/existing' into preview"
    parents = run_git(remote, "log", "-1", "--format=%P", "preview").split()
    assert parents == [base, work_head]
    assert run_git(checkout, "branch", "--show-current") == "feature/existing"
    assert run_git(checkout, "status", "--porcelain") == ""
    assert run_git(checkout, "worktree", "list").count("\n") == 0
    again, conflicts2 = await gw.MergeWorkIntoSharedBranch(None, str(checkout), "feature/existing", "preview")
    assert again == ""
    assert conflicts2 == []


async def test_merge_work_into_shared_branch_reports_conflicts(tmp_path: pathlib.Path) -> None:
    remote, checkout = work_branch_fixture(tmp_path / "fixture")
    run_git(remote, "branch", "preview", "main")
    write_file(checkout, "README.md", "work side\n")
    run_git(checkout, "add", "README.md")
    run_git(checkout, "commit", "-qm", "work side")
    preview = tmp_path / "preview"
    run_git(tmp_path, "clone", "-q", "-b", "preview", remote, str(preview))
    run_git(preview, "config", "user.name", "Test")
    run_git(preview, "config", "user.email", "test@example.com")
    write_file(preview, "README.md", "preview side\n")
    run_git(preview, "commit", "-qam", "preview side")
    run_git(preview, "push", "-q", "origin", "preview")
    before = run_git(remote, "rev-parse", "refs/heads/preview")
    head, conflicts = await gw.MergeWorkIntoSharedBranch(None, checkout, "feature/existing", "preview")
    assert head == ""
    assert conflicts == ["README.md"]
    assert run_git(remote, "rev-parse", "refs/heads/preview") == before
    assert run_git(checkout, "branch", "--show-current") == "feature/existing"
    assert run_git(checkout, "status", "--porcelain") == ""
    assert not (pathlib.Path(checkout) / ".git" / "MERGE_HEAD").exists()


async def test_merge_work_into_shared_branch_needs_existing_target(tmp_path: pathlib.Path) -> None:
    remote, checkout = work_branch_fixture(tmp_path)
    run_git(remote, "branch", "preview", "main")
    with pytest.raises((gw.GitError, ValueError, OSError), match="拉取共享分支"):
        await gw.MergeWorkIntoSharedBranch(None, checkout, "feature/existing", "nope")
    with pytest.raises((gw.GitError, ValueError, OSError), match="不能直推"):
        await gw.MergeWorkIntoSharedBranch(None, checkout, "feature/existing", "feature/existing")


# --- Merge happy path ---


async def test_merge_latest_happy_paths(tmp_path: pathlib.Path) -> None:
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    work = tmp_path / "work"
    run_git(tmp_path, "init", "--bare", "-q", str(remote))
    run_git(tmp_path, "init", "-q", str(seed))
    run_git(seed, "config", "user.name", "Test")
    run_git(seed, "config", "user.email", "test@example.com")
    write_file(seed, "file.txt", "base\n")
    run_git(seed, "add", "file.txt")
    run_git(seed, "commit", "-q", "-m", "base")
    run_git(seed, "branch", "-M", "main")
    run_git(seed, "remote", "add", "origin", str(remote))
    run_git(seed, "push", "-q", "-u", "origin", "main")
    run_git(tmp_path, "clone", "-q", "--branch", "main", str(remote), str(work))
    run_git(work, "checkout", "-q", "-b", "work")
    await gw.EnsureIdentity(None, str(work))
    assert await gw.MergeLatestRemoteBranch(None, str(work), "") == []
    assert await gw.MergeLatestRemoteBranch(None, str(work), "main") == []
    assert await gw.MergeLatestIntegration(None, str(work), "work", "main", "test") == []
    assert await gw.FinishMergeAfterExcludedConflicts(None, str(work), "none") == []
    write_file(work, "pushed.txt", "pushed\n")
    sha = await gw.PushWorkBranch(None, str(work), "work", "push work")
    assert sha
    assert await gw.PushExistingWorkBranch(None, str(work), "work", "no changes") == ""
    assert await gw.PullExistingWorkBranch(None, str(work), "work") == ""
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.PullExistingWorkBranch(None, str(work), "missing")
    write_file(seed, "file.txt", "main update\n")
    run_git(seed, "add", "file.txt")
    run_git(seed, "commit", "-q", "-m", "main update")
    run_git(seed, "push", "-q", "origin", "main")
    write_file(work, "file.txt", "work update\n")
    run_git(work, "add", "file.txt")
    run_git(work, "commit", "-q", "-m", "work update")
    conflicts = await gw.MergeLatestRemoteBranch(None, str(work), "main")
    assert conflicts == ["file.txt"]


# --- Identity, stage and classifiers ---


async def test_git_identity_and_stage_untracked(tmp_path: pathlib.Path) -> None:
    directory = tmp_path / "ws"
    directory.mkdir()
    run_git(directory, "init", "-q")
    run_git(directory, "config", "user.name", "")
    run_git(directory, "config", "user.email", "")
    await gw.EnsureIdentity(None, str(directory))
    assert run_git(directory, "config", "user.name") == "HHCortex"
    write_file(directory, "keep.go", "package keep")
    write_file(directory, ".env", "secret")
    await gw.StageUntracked(str(directory))
    out = run_git(directory, "diff", "--name-only")
    assert "keep.go" in out
    assert ".env" not in out
    await gw.CommitStaged(None, str(directory), "empty")


def test_git_path_classifiers() -> None:
    for path in [".env", ".env.prod", ".npmrc"]:
        assert gw.IsCredentialFile(path)
    for path in [".env.example", ".env.sample", "normal"]:
        assert not gw.IsCredentialFile(path)
    assert gw.UnquoteLsFilesPath(r'"hello\040world"') == "hello world"
    assert gw.labelled("msg", "label") == "msg (label)"
    assert gw.labelled("msg", "") == "msg"


async def test_git_auth_and_patch_helpers(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.review.test")
    for raw, user, token in [
        ("", gw.HTTPUser, ""),
        ("oauth2: tok ", gw.OAuthHTTPUser, "tok"),
        ("private:x", gw.HTTPUser, "x"),
        ("raw", gw.HTTPUser, "raw"),
    ]:
        assert gw.SplitToken(raw) == (user, token)
    ctx = gw.WithToken(None, " x ")
    assert gw.TokenFrom(ctx) == "x"
    assert gw.TokenFrom(None) == ""
    assert len(gw.AuthConfigArgs("")) == 0
    assert len(gw.AuthConfigArgs("x")) > 0
    for remote in ["", "ssh://other/x", "git@bad", "https://user@host/x"]:
        assert gw.RewriteRemoteForToken(remote, "token") == remote
    assert "oauth2:tok@" in gw.RewriteRemoteForToken("git@git.example.com:group/repo.git", "oauth2:tok")
    env = gw.WithEnvValue(["A=1", "A=2", "B=3"], "A", "x")
    assert "\n".join(env).count("A=") == 1
    files = gw.ParseNameStatusNumstat(
        b"R100\told.go\tnew.go\nM\tbin\nbad\n", b"2\t3\tnew.go\n-\t-\tbin\n"
    )
    assert len(files) == 2
    assert files[0].binary is True
    assert files[1].rename_from == "old.go"
    summary = gw.RenderPatchInventory(files)
    assert "binary" in summary
    assert "old.go -> new.go" in summary
    assert gw.SandboxEnv("")["GIT_TERMINAL_PROMPT"] == "0"
    pass_env = "AGENTFLOW_GIT_HTTP_PASSWORD"
    assert gw.SandboxEnv("oauth2:secret")[pass_env] == "secret"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "99")
    monkeypatch.setenv(pass_env, "leaked")
    clean = "\n".join(gw.Env("private:token"))
    assert "GIT_CONFIG_COUNT=99" not in clean
    assert "leaked" not in clean
    assert pass_env + "=token" in clean
    directory = tmp_path / "dir"
    directory.mkdir()
    assert gw.CommandDir(str(directory)) == str(directory)
    assert gw.CommandDir(str(directory / "missing")) == str(directory)
    for message in ["non-fast-forward", "fetch first", "[rejected]"]:
        assert gw.IsNonFastForward(message)


async def test_git_path_classifiers_git_operations(tmp_path: pathlib.Path) -> None:
    directory = tmp_path / "ws"
    directory.mkdir()
    run_git(directory, "init", "-q")
    assert await gw.UnmergedFiles(None, str(directory)) == []
    assert not await gw.on_work_branch(None, str(directory), "")
    other = tmp_path / "other"
    other.mkdir()
    assert not await gw.on_work_branch(None, str(other), "main")
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.fetch_existing_work_branch(None, str(directory), "", False)
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.PushExistingWorkBranch(None, str(directory), "", "x")
    assert await gw.PushWorkBranch(None, str(directory), "", "x") == ""
    assert await gw.PullWorkBranch(None, str(directory), "main") == ""
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.StageChanges(None, str(directory / "missing"))
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.MergeLatestIntegration(None, str(directory / "missing"), "work", "main", "x")
    empty_baseline = tmp_path / "empty-baseline"
    empty_baseline.mkdir()
    baseline_path = pathlib.Path(gw.BaselinePath(str(empty_baseline)))
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(" \n", encoding="utf-8")
    assert await gw.PatchInventory(str(empty_baseline)) is None
    baseline_path.unlink()
    baseline_path.mkdir()
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.PatchInventory(str(empty_baseline))
    with pytest.raises((gw.GitError, ValueError, OSError)):
        await gw.RecordBaseline(str(empty_baseline / "missing"), "")