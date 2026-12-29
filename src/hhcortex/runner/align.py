"""Baseline alignment of a repository's integration branch."""

from __future__ import annotations

import json
import os
import shutil

from hhcortex.domain.conflict_blocks import extract_conflict_blocks
from hhcortex.domain.constants import RunnerTaskFailed, RunnerTaskSuccess
from hhcortex.domain.models import RunnerAlignResult, RunnerInvocation

from .git_http import invocation_git_http_context


async def align_baseline(ctx, directory: str, inv: RunnerInvocation | None) -> RunnerAlignResult:
    if inv is None or len(inv.repositories) != 1:
        raise ValueError("align_baseline needs exactly one repository")
    repo = inv.repositories[0]
    from hhcortex.gitwork.ssh import with_ssh_keys

    ctx = with_ssh_keys(ctx, inv.git_ssh_keys or {})
    ctx = invocation_git_http_context(ctx, inv)
    integrate = (repo.integrate_branch or "").strip()
    default_branch = (repo.default_branch or "").strip()
    if not integrate or not default_branch:
        raise ValueError("align_baseline needs integrate and default branches")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    clone = _copy_repo(repo)
    clone.ref = integrate
    clone.work_branch = ""
    clone.require_existing_work_branch = False
    clone.shallow_clone = False
    from .daemon import checkout_repository, repository_git_context

    await checkout_repository(ctx, directory, clone)
    repo_ctx = repository_git_context(ctx, repo)
    from hhcortex.gitwork.integrate import C, EnsureIdentity, MergeLatestRemoteBranch
    from hhcortex.gitwork.workbranch import RevParse

    await EnsureIdentity(repo_ctx, directory)
    try:
        conflicts = await MergeLatestRemoteBranch(repo_ctx, directory, default_branch)
    except Exception as exc:
        raise RuntimeError(f"merge {default_branch} into {integrate}: {exc}") from exc
    if conflicts:
        blocks = extract_conflict_blocks(directory, conflicts)
        try:
            await C(repo_ctx, directory, "merge", "--abort")
        except Exception:
            pass
        return RunnerAlignResult(conflicts=list(conflicts), blocks=blocks)
    try:
        await C(repo_ctx, directory, "push", "origin", "HEAD:refs/heads/" + integrate)
    except Exception as exc:
        raise RuntimeError(f"push aligned integration branch {integrate}: {exc}") from exc
    head, _ = await RevParse(repo_ctx, directory, "HEAD")
    return RunnerAlignResult(head=head or "")


def _copy_repo(repo):
    import copy

    return copy.copy(repo)


async def execute_align_baseline(daemon, ctx, task):
    from .exec import ExecResult

    try:
        await daemon.client.start_task(ctx, task.id)
    except Exception as exc:
        return ExecResult(status=RunnerTaskFailed, error=f"start: {exc}")
    directory = daemon.task_workspace(task)
    try:
        result = await align_baseline(ctx, directory, task.invocation)
    except Exception as exc:
        return ExecResult(status=RunnerTaskFailed, exit_code=1, error=str(exc))
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    body = json.dumps(result.to_wire(), ensure_ascii=False)
    return ExecResult(status=RunnerTaskSuccess, exit_code=0, result=body)


__all__ = ["align_baseline", "execute_align_baseline"]