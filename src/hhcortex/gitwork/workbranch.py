"""Work branch persistence, pull/rebase and cleanup helpers."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from typing import Any

from .. import procwatch
from .clone import shallow_unsupported
from .exclude import ExcludePathspecs
from .git import (
    C,
    FetchBranch,
    FetchBranchHistory,
    IsShallowRepository,
    RevParse,
    Watch,
    fetch_branch,
    fetch_branch_history,
    is_shallow_repository,
    rev_parse,
)
from .remote import validate_remote_url
from .util import ErrWorkBranchExists, GitCommandError, GitError

__all__ = [
    "CleanupRemoteWorkBranch",
    "DeleteRemoteWorkBranch",
    "ErrWorkBranchExists",
    "FetchWorkBranchHistoryIfExists",
    "HasWork",
    "IsNonFastForward",
    "PullExistingWorkBranch",
    "PullWorkBranch",
    "PushExistingWorkBranch",
    "PushWorkBranch",
    "RequireNewRemoteWorkBranch",
    "RequireNewWorkBranchOnRemote",
    "RequireOnWorkBranch",
    "StageChanges",
    "has_work",
    "is_non_fast_forward",
    "pull_existing_work_branch",
    "pull_work_branch",
    "push_existing_work_branch",
    "push_work_branch",
    "require_new_remote_work_branch",
    "require_new_work_branch_on_remote",
    "require_on_work_branch",
    "stage_changes",
]


async def require_new_remote_work_branch(ctx: Any, workspace: str, branch: str) -> None:
    out = ""
    err: Exception | None = None
    try:
        out = await C(ctx, workspace, "ls-remote", "--heads", "origin", "refs/heads/" + branch)
    except Exception as exc:
        err = exc
    verify_new_remote_work_branch(branch, out, err)


RequireNewRemoteWorkBranch = require_new_remote_work_branch


async def fetch_work_branch_history_if_exists(ctx: Any, workspace: str, branch: str) -> None:
    try:
        await require_new_remote_work_branch(ctx, workspace, branch)
    except ErrWorkBranchExists:
        await FetchBranchHistory(ctx, workspace, branch)
        return
    return


FetchWorkBranchHistoryIfExists = fetch_work_branch_history_if_exists


async def require_new_work_branch_on_remote(ctx: Any, remote: str, branch: str) -> None:
    validate_remote_url(remote, True)
    workspace = tempfile.mkdtemp(prefix="hhcortex-branch-check-")
    try:
        out = ""
        err: Exception | None = None
        try:
            out = await Watch(
                ctx,
                workspace,
                procwatch.Options(label="检查远端工作分支"),
                "ls-remote",
                "--heads",
                "--",
                remote,
                "refs/heads/" + branch,
            )
        except Exception as exc:
            err = exc
        verify_new_remote_work_branch(branch, out, err)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


RequireNewWorkBranchOnRemote = require_new_work_branch_on_remote


async def delete_remote_work_branch(ctx: Any, remote: str, branch: str) -> bool:
    branch = (branch or "").strip()
    if branch == "":
        return False
    validate_remote_url(remote, True)
    workspace = tempfile.mkdtemp(prefix="hhcortex-branch-delete-")
    try:
        out = await Watch(
            ctx,
            workspace,
            procwatch.Options(label="检查远端幽灵分支"),
            "ls-remote",
            "--heads",
            "--",
            remote,
            "refs/heads/" + branch,
        )
        ref = "refs/heads/" + branch
        exists = False
        for line in out.split("\n"):
            _oid, sep, name = line.strip().partition("\t")
            if sep and name == ref:
                exists = True
                break
        if not exists:
            return False
        await C(ctx, workspace, "init", "--bare")
        await Watch(
            ctx,
            workspace,
            procwatch.Options(label="清理远端幽灵分支"),
            "push",
            "--",
            remote,
            ":" + ref,
        )
        return True
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


DeleteRemoteWorkBranch = delete_remote_work_branch
CleanupRemoteWorkBranch = delete_remote_work_branch


def verify_new_remote_work_branch(branch: str, out: str, err: Exception | None) -> None:
    if err is not None:
        raise GitError(f"无法确认远端分支 {branch} 是否存在：{err}") from err
    ref = "refs/heads/" + branch
    for line in (out or "").split("\n"):
        _oid, sep, name = line.strip().partition("\t")
        if sep and name == ref:
            raise ErrWorkBranchExists(f"{branch}，请选择继续已有分支或调整命名设置")


VerifyNewRemoteWorkBranch = verify_new_remote_work_branch


async def push_work_branch(
    ctx: Any, workspace: str, branch: str, message: str, require_existing: bool = False
) -> str:
    branch = (branch or "").strip()
    if not await on_work_branch(ctx, workspace, branch):
        await verify_off_work_branch(ctx, workspace, branch, require_existing)
        return ""
    expected_remote = ""
    if require_existing:
        expected_remote = await fetch_existing_work_branch(ctx, workspace, branch, True)
    await stage_changes(ctx, workspace)
    try:
        await run_offline_git(ctx, workspace, "diff", "--cached", "--quiet")
    except GitCommandError as exc:
        if exc.returncode != 1:
            raise
        args = await with_fallback_identity(
            ctx, workspace, ["commit", "--no-verify", "-q", "-m", str(message)]
        )
        try:
            await C(ctx, workspace, *args)
        except Exception as commit_err:
            raise GitError(f"commit work branch: {commit_err}") from commit_err
    except Exception:
        raise
    head, ok = await RevParse(ctx, workspace, "HEAD")
    if not ok:
        raise GitError("resolve HEAD")
    tracking_ref = "refs/remotes/origin/" + branch
    remote, remote_ok = await RevParse(ctx, workspace, tracking_ref)
    if remote_ok and remote == head:
        return ""
    push_args = ["push", "origin", f"HEAD:refs/heads/{branch}"]
    if require_existing:
        try:
            await C(ctx, workspace, "merge-base", "--is-ancestor", expected_remote, head)
        except Exception:
            raise GitError(f"远程工作分支 {branch} 有本机没有的提交，拒绝覆盖") from None
        push_args = [
            "push",
            f"--force-with-lease=refs/heads/{branch}:{expected_remote}",
            "origin",
            f"HEAD:refs/heads/{branch}",
        ]
    push_err: Exception | None = None
    for attempt in range(3):
        if attempt > 0:
            await asyncio.sleep(attempt * 2)
        try:
            await C(ctx, workspace, *push_args)
        except Exception as exc:
            push_err = exc
        else:
            push_err = None
            break
        lowered = str(push_err).lower()
        if is_non_fast_forward(push_err) or (
            require_existing and ("stale info" in lowered or "remote rejected" in lowered)
        ):
            if require_existing:
                raise GitError(f"远程工作分支 {branch} 已变化或被删除，拒绝覆盖: {push_err}") from None
            raise GitError(
                f"远程工作分支 {branch} 有本机没有的提交，拒绝覆盖（请检查是否有人手动推送过该分支）: {push_err}"
            ) from None
    if push_err is not None:
        raise GitError(f"push work branch {branch}: {push_err}")
    try:
        await C(ctx, workspace, "update-ref", tracking_ref, head)
    except Exception:
        pass
    return head


PushWorkBranch = push_work_branch


async def push_existing_work_branch(ctx: Any, workspace: str, branch: str, message: str) -> str:
    return await push_work_branch(ctx, workspace, branch, message, True)


PushExistingWorkBranch = push_existing_work_branch


async def has_work(ctx: Any, workspace: str, base: str) -> bool:
    args = ["status", "--porcelain", "--", ".", *ExcludePathspecs]
    try:
        out = await C(ctx, workspace, *args)
    except Exception:
        return True
    if out.strip() != "":
        return True
    base = (base or "").strip()
    if base == "":
        return True
    for ref in ("refs/remotes/origin/" + base, base):
        _sha, ok = await RevParse(ctx, workspace, ref)
        if ok:
            try:
                count = await C(ctx, workspace, "rev-list", "--count", ref + "..HEAD")
            except Exception:
                return True
            return count.strip() != "0"
    return True


HasWork = has_work


async def pull_work_branch(
    ctx: Any, workspace: str, branch: str, require_existing: bool = False
) -> str:
    branch = (branch or "").strip()
    if not await on_work_branch(ctx, workspace, branch):
        await verify_off_work_branch(ctx, workspace, branch, require_existing)
        return ""
    remote = ""
    fetch_history = False
    while True:
        try:
            remote = await fetch_existing_work_branch(ctx, workspace, branch, fetch_history)
        except Exception as err:
            if not require_existing and "couldn't find remote ref" in str(err).lower():
                return ""
            raise
        head, ok = await RevParse(ctx, workspace, "HEAD")
        if not ok:
            raise GitError("resolve HEAD")
        if remote == head:
            return ""
        try:
            await C(ctx, workspace, "merge-base", "--is-ancestor", remote, head)
        except Exception:
            pass
        else:
            return ""
        try:
            await C(ctx, workspace, "merge-base", "--is-ancestor", head, remote)
        except Exception:
            pass
        else:
            try:
                await C(ctx, workspace, "merge", "--ff-only", "-q", remote)
            except Exception as exc:
                raise GitError(f"fast-forward work branch {branch}: {exc}") from exc
            return remote
        enough, err = await has_rebase_history(ctx, workspace, head, remote)
        if err is not None:
            raise err
        if enough:
            break
        if fetch_history:
            raise GitError(f"远端工作分支 {branch} 的提交历史不足，无法安全变基")
        fetch_history = True
    args = await with_fallback_identity(ctx, workspace, ["rebase", "-q", "--autostash", remote])
    try:
        await C(ctx, workspace, *args)
    except Exception as exc:
        try:
            await C(ctx, workspace, "rebase", "--abort")
        except Exception:
            pass
        raise GitError(
            f"远程工作分支 {branch} 与本机工作区已分叉且无法自动变基，拒绝覆盖（请检查是否有人手动推送过该分支）: {exc}"
        ) from None
    head, ok = await RevParse(ctx, workspace, "HEAD")
    if not ok:
        raise GitError("resolve HEAD")
    return head


PullWorkBranch = pull_work_branch


async def pull_existing_work_branch(ctx: Any, workspace: str, branch: str) -> str:
    return await pull_work_branch(ctx, workspace, branch, True)


PullExistingWorkBranch = pull_existing_work_branch


async def has_rebase_history(
    ctx: Any, workspace: str, head: str, remote: str
) -> tuple[bool, Exception | None]:
    shallow, err = await _is_shallow(ctx, workspace)
    if err is not None:
        return False, err
    if not shallow:
        return True, None
    try:
        roots = await C(
            ctx, workspace, "rev-list", "--max-parents=0", "--max-count=2", head, remote
        )
    except Exception as exc:
        return False, GitError(f"check work branch history: {exc}")
    return len(roots.split()) == 1, None


async def _is_shallow(ctx: Any, workspace: str) -> tuple[bool, Exception | None]:
    try:
        return await IsShallowRepository(ctx, workspace), None
    except Exception as exc:
        return False, exc if isinstance(exc, Exception) else GitError(str(exc))


async def verify_off_work_branch(
    ctx: Any, workspace: str, branch: str, require_existing: bool
) -> None:
    if not require_existing:
        return
    await fetch_existing_work_branch(ctx, workspace, branch, False)
    try:
        current = await C(ctx, workspace, "branch", "--show-current")
    except Exception:
        current = ""
    if current.strip() != branch:
        raise GitError(f"工作区未检出已有工作分支 {branch}")
    return


VerifyOffWorkBranch = verify_off_work_branch


async def with_fallback_identity(ctx: Any, workspace: str, args: list[str]) -> list[str]:
    try:
        email = await C(ctx, workspace, "config", "user.email")
    except Exception:
        email = ""
    if email.strip() == "":
        return ["-c", "user.name=HHCortex", "-c", "user.email=hhcortex@local", *args]
    return args


WithFallbackIdentity = with_fallback_identity


async def fetch_existing_work_branch(
    ctx: Any, workspace: str, branch: str, with_history: bool
) -> str:
    branch = (branch or "").strip()
    if branch == "":
        raise GitError("继续已有分支时必须指定工作分支")
    tracking_ref = "refs/remotes/origin/" + branch
    fetch = FetchBranchHistory if with_history else FetchBranch
    try:
        await fetch(ctx, workspace, branch, "--no-tags")
    except Exception as exc:
        raise GitError(f"无法读取已有远端分支 {branch}，请确认分支存在且有访问权限: {exc}") from None
    sha, ok = await RevParse(ctx, workspace, tracking_ref)
    if not ok:
        raise GitError(f"找不到已有远端分支 {branch}")
    return sha


FetchExistingWorkBranch = fetch_existing_work_branch


async def on_work_branch(ctx: Any, workspace: str, branch: str) -> bool:
    branch = (branch or "").strip()
    if branch == "":
        return False
    try:
        os.stat(os.path.join(workspace, ".git"))
    except OSError:
        return False
    for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD"):
        try:
            os.stat(os.path.join(workspace, ".git", marker))
        except OSError:
            continue
        return False
    try:
        current = await C(ctx, workspace, "branch", "--show-current")
    except Exception:
        current = ""
    if current.strip() != branch:
        return False
    try:
        await C(ctx, workspace, "remote", "get-url", "origin")
    except Exception:
        return False
    return True


OnWorkBranch = on_work_branch


async def require_on_work_branch(ctx: Any, workspace: str, branch: str) -> None:
    branch = (branch or "").strip()
    markers = [
        ("MERGE_HEAD", "merge"),
        ("REBASE_HEAD", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
    ]
    for marker, operation in markers:
        try:
            os.stat(os.path.join(workspace, ".git", marker))
        except OSError:
            continue
        raise GitError(f"有未完成的 {operation}，先解决冲突并完成（或 abort）后再提交")
    for directory in ("rebase-merge", "rebase-apply"):
        try:
            os.stat(os.path.join(workspace, ".git", directory))
        except OSError:
            continue
        raise GitError("有未完成的 rebase，先完成或 git rebase --abort 后再提交")
    try:
        current = await C(ctx, workspace, "branch", "--show-current")
    except Exception as exc:
        raise GitError(f"无法确认当前分支：{exc}") from exc
    current = current.strip()
    if current != branch:
        if current == "":
            current = "detached HEAD"
        raise GitError(
            f"当前检出的是 {current}，不是工作区记录的工作分支 {branch}，改动没有提交也没有推送；"
            f"切回 {branch}（git checkout {branch}）后再提交，或新开一个工作区使用别的分支"
        )


RequireOnWorkBranch = require_on_work_branch


async def stage_changes(ctx: Any, workspace: str) -> None:
    from .workspace_inspection import open_workspace_inspection

    inspection = await open_workspace_inspection(ctx, workspace)
    await inspection.stage_untracked()
    tracked_args = ["ls-files", "--cached", "-z", "--", ".", *ExcludePathspecs]
    try:
        tracked = await inspection.git(None, *tracked_args)
    except Exception as exc:
        raise GitError(f"list work branch tracked files: {exc}") from exc
    if len(tracked) == 0:
        return
    args = ["add", "-u", "--", ".", *ExcludePathspecs]
    try:
        await inspection.git(None, *args)
    except Exception as exc:
        raise GitError(f"stage work branch changes: {exc}") from exc


StageChanges = stage_changes


async def run_offline_git(ctx: Any, workspace: str, *args: str) -> bytes:
    from .workspace_inspection import RunOfflineWorkspaceGit

    return await RunOfflineWorkspaceGit(ctx, workspace, *args)


def is_non_fast_forward(err: BaseException | str | None) -> bool:
    message = str(err or "").lower()
    return (
        "non-fast-forward" in message
        or "fetch first" in message
        or "[rejected]" in message
    )


IsNonFastForward = is_non_fast_forward

# silence unused import warnings while keeping module-level aliases importable
_ = (shallow_unsupported, validate_remote_url, fetch_branch, fetch_branch_history, is_shallow_repository, rev_parse)
