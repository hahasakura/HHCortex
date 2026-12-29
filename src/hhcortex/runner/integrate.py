"""Integration branch merge and push task actions."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from hhcortex.domain.constants import (
    RunnerTaskFailed,
    RunnerTaskSuccess,
)
from hhcortex.domain.models import RunnerIntegrationResult, RunnerInvocation, RunnerTaskEvent
from hhcortex.gitwork.integrate import (
    C,
    EnsureIdentity,
    MergeLatestIntegration,
)
from hhcortex.gitwork.ssh import with_ssh_keys
from hhcortex.gitwork.workbranch import PushExistingWorkBranch, RevParse

from .git_http import invocation_git_http_context


async def integrate_task_repositories(
    ctx,
    workspace: str,
    inv: RunnerInvocation | None,
    label: str,
) -> list[RunnerIntegrationResult]:
    results: list[RunnerIntegrationResult] = []
    if inv is None:
        return results
    from .daemon import repository_git_context, safe_runner_repo_dir

    for repo in inv.repositories:
        work = (repo.work_branch or "").strip()
        integrate = (repo.integrate_branch or "").strip()
        if not work or not integrate:
            continue
        directory = workspace
        rel = safe_runner_repo_dir(repo.dir)
        if rel:
            import os

            directory = os.path.join(workspace, rel)
        repo_ctx = repository_git_context(
            invocation_git_http_context(with_ssh_keys(ctx, inv.git_ssh_keys or {}), inv), repo
        )
        await EnsureIdentity(repo_ctx, directory)
        result = RunnerIntegrationResult(
            repository_id=repo.repository_id,
            name=repo.name,
            work_branch=work,
            integrate_branch=integrate,
        )
        try:
            conflicts = await MergeLatestIntegration(repo_ctx, directory, work, integrate, label)
        except Exception as exc:
            raise RuntimeError(f"{repo.name}: merge {integrate} into {work}: {exc}") from exc
        if conflicts:
            result.conflicts = list(conflicts)
            results.append(result)
            return results
        if repo.require_existing_work_branch:
            try:
                await PushExistingWorkBranch(repo_ctx, directory, work, "HHCortex: integration")
            except Exception as exc:
                raise RuntimeError(f"{repo.name}: push existing work branch {work}: {exc}") from exc
        else:
            try:
                await C(repo_ctx, directory, "push", "origin", work)
            except Exception as exc:
                raise RuntimeError(f"{repo.name}: push work branch {work}: {exc}") from exc
        if repo.push_integrate:
            try:
                await C(repo_ctx, directory, "push", "origin", "HEAD:refs/heads/" + integrate)
            except Exception as exc:
                raise RuntimeError(f"{repo.name}: push integration branch {integrate}: {exc}") from exc
            result.pushed_integrate = True
        result.head, _ = await RevParse(repo_ctx, directory, "HEAD")
        results.append(result)
    return results


async def execute_integrate(daemon, ctx, task):
    from .exec import ExecResult

    try:
        await daemon.client.start_task(ctx, task.id)
    except Exception as exc:
        return ExecResult(status=RunnerTaskFailed, error=f"start: {exc}")
    results: list[RunnerIntegrationResult] = []
    err: BaseException | None = None
    try:
        results = await integrate_task_repositories(
            ctx, daemon.task_workspace(task), task.invocation, task.integration_label
        )
    except Exception as exc:
        err = exc
    lines: list[RunnerTaskEvent] = []
    for i, result in enumerate(results):
        msg = f"integrated {result.name}: {result.work_branch} ← {result.integrate_branch} @ {result.head}"
        if result.conflicts:
            msg = (
                f"integration conflict {result.name}: {result.work_branch} ← "
                f"{result.integrate_branch}: {', '.join(result.conflicts)}"
            )
        lines.append(RunnerTaskEvent(seq=i + 1, type="system", data=msg, ts=datetime.now(UTC)))
    if lines:
        try:
            await daemon.client.send_events(ctx, task.id, lines)
        except Exception:
            pass
    if err is not None:
        return ExecResult(status=RunnerTaskFailed, exit_code=1, error=str(err))
    body = json.dumps([item.to_wire() for item in results], ensure_ascii=False)
    return ExecResult(status=RunnerTaskSuccess, exit_code=0, result=body)


__all__ = ["execute_integrate", "integrate_task_repositories"]