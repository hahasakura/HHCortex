"""Direct merge of a work branch into an existing shared branch."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from typing import Any

from .git import C, FetchBranchHistory, RevParse
from .integrate import UnmergedFiles
from .workbranch import is_non_fast_forward


async def merge_work_into_shared_branch(
    ctx: Any, workspace: str, work_branch: str, target_branch: str
) -> tuple[str, list[str]]:
    work_branch, target_branch = (work_branch or "").strip(), (target_branch or "").strip()
    if work_branch == "" or target_branch == "":
        raise ValueError("直推共享分支需要工作分支和目标分支")
    if work_branch == target_branch:
        raise ValueError(f"工作分支 {work_branch} 就是共享分支本身，不能直推")
    try:
        os.stat(os.path.join(workspace, ".git"))
    except OSError:
        raise ValueError(f"{workspace} 不是 git 检出") from None
    try:
        await C(ctx, workspace, "rev-parse", "--verify", "refs/heads/" + work_branch)
    except Exception:
        raise ValueError(f"本地没有工作分支 {work_branch}") from None
    try:
        await FetchBranchHistory(ctx, workspace, target_branch)
    except Exception as exc:
        raise ValueError(
            f"拉取共享分支 {target_branch} 失败（目标分支需已存在且当前账号有权限）: {exc}"
        ) from None
    expected, ok = await RevParse(ctx, workspace, "refs/remotes/origin/" + target_branch)
    expected = (expected or "").strip()
    if not ok or expected == "":
        raise ValueError(f"共享分支 {target_branch} 在远端不存在，直推不会新建共享分支")
    tmp = tempfile.mkdtemp(prefix="agentflow-shared-")
    try:
        try:
            await C(ctx, workspace, "worktree", "add", "--detach", tmp, expected)
        except Exception as exc:
            out = ""
            try:
                out = ""
            except Exception:
                pass
            raise ValueError(f"建立临时工作树失败: {exc}: {out}") from None
        try:
            message = f"Merge branch '{work_branch}' into {target_branch}"
            try:
                await C(ctx, tmp, "merge", "--no-ff", "--no-edit", "-m", message, work_branch)
            except Exception as exc:
                conflicts = await UnmergedFiles(ctx, tmp)
                try:
                    await C(ctx, tmp, "merge", "--abort")
                except Exception:
                    pass
                if conflicts:
                    return "", conflicts
                raise ValueError(f"合并 {work_branch} 到 {target_branch} 失败: {exc}: {out}") from None
            head, ok = await RevParse(ctx, tmp, "HEAD")
            head = (head or "").strip()
            if not ok or head == "":
                raise ValueError(f"无法解析 {target_branch} 合并后的提交")
            if head == expected:
                return "", []
            try:
                await C(ctx, tmp, "merge-base", "--is-ancestor", expected, head)
            except Exception:
                raise ValueError(f"合并结果不是 {target_branch} 的快进，拒绝覆盖") from None
            push_args = [
                "push",
                f"--force-with-lease=refs/heads/{target_branch}:{expected}",
                "origin",
                f"HEAD:refs/heads/{target_branch}",
            ]
            push_err: Exception | None = None
            for attempt in range(3):
                if attempt > 0:
                    await asyncio.sleep(attempt * 2)
                try:
                    await C(ctx, tmp, *push_args)
                except Exception as exc:
                    push_err = exc
                else:
                    push_err = None
                    break
                lowered = str(push_err).lower()
                if (
                    is_non_fast_forward(push_err)
                    or "stale info" in lowered
                    or "remote rejected" in lowered
                ):
                    raise ValueError(
                        f"共享分支 {target_branch} 已被别人推送，拒绝覆盖（重新提交即可基于最新分支再合一次）: {push_err}"
                    ) from None
            if push_err is not None:
                raise ValueError(f"推送共享分支 {target_branch} 失败: {push_err}")
            try:
                await C(ctx, workspace, "update-ref", "refs/remotes/origin/" + target_branch, head)
            except Exception:
                pass
            return head, []
        finally:
            try:
                await C(None, workspace, "worktree", "remove", "--force", tmp)
            except Exception:
                pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


MergeWorkIntoSharedBranch = merge_work_into_shared_branch
