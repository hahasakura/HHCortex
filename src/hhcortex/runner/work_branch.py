"""Work-branch pull/push task actions."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime

from hhcortex.domain.constants import (
    RunnerTaskActionPushWorkBranch,
    RunnerTaskFailed,
    RunnerTaskSuccess,
)
from hhcortex.domain.models import RunnerInvocation, RunnerTaskEvent, RunnerWorkBranchHead
from hhcortex.gitwork.shared import MergeWorkIntoSharedBranch
from hhcortex.gitwork.ssh import with_ssh_keys
from hhcortex.gitwork.workbranch import (
    HasWork,
    PullExistingWorkBranch,
    PullWorkBranch,
    PushExistingWorkBranch,
    PushWorkBranch,
    RequireOnWorkBranch,
    RevParse,
)

from .git_http import invocation_git_http_context


async def sync_task_work_branches(
    ctx,
    workspace: str,
    inv: RunnerInvocation | None,
    push: bool,
    message: str,
) -> list[RunnerWorkBranchHead]:
    heads: list[RunnerWorkBranchHead] = []
    if inv is None:
        return heads
    ctx = with_ssh_keys(ctx, inv.git_ssh_keys or {})
    ctx = invocation_git_http_context(ctx, inv)
    if not (message or "").strip():
        message = "agentflow: " + inv.node_id + " (" + inv.run_id + ")"
    from .daemon import repository_git_context, safe_runner_repo_dir

    for repo in inv.repositories:
        if not repo.sync_work_branch or not (repo.work_branch or "").strip():
            continue
        directory = workspace
        rel = safe_runner_repo_dir(repo.dir)
        if rel:
            directory = os.path.join(workspace, rel)
        repo_ctx = repository_git_context(ctx, repo)
        if push and not repo.require_existing_work_branch and not await HasWork(repo_ctx, directory, repo.ref):
            continue
        if push:
            try:
                await RequireOnWorkBranch(repo_ctx, directory, repo.work_branch)
            except Exception as exc:
                raise RuntimeError(f"{repo.name}: {exc}") from exc
        try:
            if repo.require_existing_work_branch:
                if push:
                    head = await PushExistingWorkBranch(repo_ctx, directory, repo.work_branch, message)
                else:
                    head = await PullExistingWorkBranch(repo_ctx, directory, repo.work_branch)
            elif push:
                head = await PushWorkBranch(repo_ctx, directory, repo.work_branch, message)
            else:
                head = await PullWorkBranch(repo_ctx, directory, repo.work_branch)
        except Exception as exc:
            raise RuntimeError(f"{repo.name}: {exc}") from exc
        if not head and push:
            head, _ = await RevParse(repo_ctx, directory, "HEAD")
        head = head or ""
        if not head:
            continue
        entry = RunnerWorkBranchHead(
            repository_id=repo.repository_id,
            name=repo.name,
            work_branch=repo.work_branch,
            head=head,
        )
        if push and (repo.shared_push_target or "").strip():
            try:
                merged, conflicts = await MergeWorkIntoSharedBranch(
                    repo_ctx, directory, repo.work_branch, repo.shared_push_target
                )
            except Exception as exc:
                raise RuntimeError(f"{repo.name}: 直推 {repo.shared_push_target}: {exc}") from exc
            if conflicts:
                raise RuntimeError(
                    f"{repo.name}: 合并 {repo.work_branch} 进 {repo.shared_push_target} 有冲突，没有推送："
                    + ", ".join(conflicts)
                )
            entry.shared_branch = repo.shared_push_target
            entry.shared_head = merged or ""
        heads.append(entry)
    return heads


async def execute_work_branch_sync(daemon, ctx, task):
    from .exec import ExecResult

    try:
        await daemon.client.start_task(ctx, task.id)
    except Exception as exc:
        return ExecResult(status=RunnerTaskFailed, error=f"start: {exc}")
    push = task.action == RunnerTaskActionPushWorkBranch
    heads: list[RunnerWorkBranchHead] = []
    err: BaseException | None = None
    try:
        heads = await sync_task_work_branches(
            ctx, daemon.task_workspace(task), task.invocation, push, task.work_branch_message
        )
    except Exception as exc:
        err = exc
    lines: list[RunnerTaskEvent] = []
    for i, head in enumerate(heads):
        verb = "pushed" if push else "pulled"
        data = f"work branch {verb} {head.name} @ {head.work_branch} → {head.head}"
        if head.shared_branch:
            shared = head.shared_head or "已是最新"
            data += f"; 直推 {head.shared_branch} @ {shared}"
        lines.append(RunnerTaskEvent(seq=i + 1, type="system", data=data, ts=datetime.now(UTC)))
    if lines:
        try:
            await daemon.client.send_events(ctx, task.id, lines)
        except Exception:
            pass
    if err is not None:
        return ExecResult(status=RunnerTaskFailed, exit_code=1, error=str(err))
    body = json.dumps([item.to_wire() for item in heads], ensure_ascii=False)
    return ExecResult(status=RunnerTaskSuccess, exit_code=0, result=body)


__all__ = ["execute_work_branch_sync", "sync_task_work_branches"]