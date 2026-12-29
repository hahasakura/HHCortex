"""Integrate actions queued to execution runners."""

from __future__ import annotations

import inspect
import json
import time

from hhcortex.domain.constants import (
    RepositoryProviderSSH,
    RunnerTaskActionIntegrate,
    RunnerTaskCanceled,
    RunnerTaskQueued,
    RunnerTaskSuccess,
    RunnerWorkspaceLayoutShared,
)
from hhcortex.domain.evolution import is_evolution_replay
from hhcortex.domain.models import (
    RunnerIntegrationResult,
    RunnerInvocation,
    RunnerRepository,
    RunnerTask,
    TelemetryEvent,
)
from hhcortex.domain.run import run_repository_contexts, run_uses_conversation_workspace

from .gate_mr import repository_base_branch
from .gate_submit import safe_runner_path

INTEGRATION_TASK_NODE = "_integrate"


def _workspace_run_id(run) -> str:
    ident = (run.execution_context.workspace_run_id or "").strip()
    if ident:
        return ident
    return run.id


def _existing_development_branch(repository) -> bool:
    branch = (repository.work_branch or "").strip()
    if branch == "" or repository.align_only:
        return False
    for shared in (
        repository.base_branch,
        repository.default_branch,
        repository.integrate_branch,
        "master",
        "main",
    ):
        if branch == (shared or "").strip():
            return False
    return True


def _should_shallow_clone(repository) -> bool:
    return (
        not repository.read_only
        and not repository.require_existing_work_branch
        and _existing_development_branch(repository)
    )


def _use_ssh(repository) -> bool:
    if repository.provider == RepositoryProviderSSH:
        return True
    try:
        from hhcortex.gitwork.ssh_remote import is_ssh_reference

        return is_ssh_reference(repository.clone_url)
    except Exception:
        return False


def _fallback_bind_runner_repositories(invocation, run, git_user_name: str, git_user_email: str) -> None:
    if is_evolution_replay(run.execution_context):
        return
    if invocation is None:
        return
    invocation.git_user_name = (git_user_name or "").strip()
    invocation.git_user_email = (git_user_email or "").strip()
    invocation.git_http_user_id = run.execution_context.responsible_user_id
    preserve = run_uses_conversation_workspace(run)
    if (run.repository.clone_url or "").strip() and len(run.repositories) == 0:
        rc = run.repository
        invocation.repository = RunnerRepository(
            repository_id=rc.repository_id,
            name=rc.name,
            clone_url=rc.clone_url,
            ref=repository_base_branch(rc),
            work_branch=rc.work_branch,
            require_existing_work_branch=rc.require_existing_work_branch,
            create_new_work_branch=rc.create_new_work_branch,
            shallow_clone=_should_shallow_clone(rc),
            preserve_checkout=preserve,
            use_ssh=_use_ssh(rc),
        )
    for rc in run_repository_contexts(run):
        if not (rc.clone_url or "").strip():
            continue
        invocation.repositories.append(
            RunnerRepository(
                repository_id=rc.repository_id,
                name=rc.name,
                clone_url=rc.clone_url,
                ref=repository_base_branch(rc),
                work_branch=rc.work_branch,
                require_existing_work_branch=rc.require_existing_work_branch,
                create_new_work_branch=rc.create_new_work_branch,
                shallow_clone=_should_shallow_clone(rc),
                preserve_checkout=preserve,
                use_ssh=_use_ssh(rc),
                dir=rc.workspace_dir,
            )
        )
    has_ssh = any(repo.use_ssh for repo in invocation.repositories)
    if invocation.repository is not None and invocation.repository.use_ssh:
        has_ssh = True
    if has_ssh:
        invocation.git_ssh_user_id = run.execution_context.responsible_user_id
        if invocation.repository is not None and invocation.repository.use_ssh:
            invocation.repository.git_token = ""
        for repo in invocation.repositories:
            if repo.use_ssh:
                repo.git_token = ""


async def bind_runner_repositories(invocation, run, git_user_name: str, git_user_email: str) -> None:
    try:
        from .runner_dispatch import (
            bind_runner_repositories as other_bind,
        )
    except Exception:
        other_bind = None
    if other_bind is not None:
        result = other_bind(invocation, run, git_user_name, git_user_email)
        if inspect.isawaitable(result):
            await result
        return
    _fallback_bind_runner_repositories(invocation, run, git_user_name, git_user_email)


def runner_workspace_rel(run, node_id: str) -> str:
    try:
        from .runner_dispatch import runner_workspace_rel as other_rel

        return other_rel(run, node_id)
    except Exception:
        pass
    if run.execution_context.runner_workspace_layout == RunnerWorkspaceLayoutShared:
        return f"runs/{safe_runner_path(_workspace_run_id(run))}/workspace"
    return f"runs/{safe_runner_path(run.id)}/{safe_runner_path(node_id)}"


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _git_identity_from(ctx) -> tuple[str, str]:
    try:
        from .git_auth import git_identity_from

        identity = git_identity_from(ctx)
        return getattr(identity, "name", ""), getattr(identity, "email", "")
    except Exception:
        pass
    identity = None
    if isinstance(ctx, dict):
        identity = ctx.get("git_identity")
    elif ctx is not None:
        identity = getattr(ctx, "git_identity", None)
    if identity is None:
        return "", ""
    if isinstance(identity, dict):
        return identity.get("name", ""), identity.get("email", "")
    return getattr(identity, "name", ""), getattr(identity, "email", "")


def _integration_commit_label(run) -> str:
    from .integrate import integration_commit_label

    return integration_commit_label(run)


async def _observe(self, run_id: str, node_id: str, event: TelemetryEvent) -> None:
    observe = getattr(self, "observe", None)
    if observe is None:
        return
    await _maybe_await(observe(run_id, node_id, event))


async def _notify_runner_dispatch(self, provider: str) -> None:
    notify = getattr(self, "notify_runner_dispatch", None)
    if notify is None:
        notify = getattr(self, "NotifyRunnerDispatch", None)
    if notify is None:
        return
    await _maybe_await(notify(provider))


class RunnerIntegrateMixin:
    async def integrate_on_runner(
        self,
        ctx,
        runner,
        run,
        rc,
        push_integrate: bool,
    ) -> list[str]:
        invocation = RunnerInvocation(run_id=run.id, node_id=INTEGRATION_TASK_NODE)
        name, email = _git_identity_from(ctx)
        await bind_runner_repositories(invocation, run, name, email)
        invocation.repository = None
        target = None
        for repo in invocation.repositories:
            if repo.repository_id == rc.repository_id and repo.dir == rc.workspace_dir:
                target = repo
                break
        if target is None:
            raise ValueError(f"仓库 {rc.name} 不在运行 {run.id} 的仓库列表中")
        target.integrate_branch = (rc.integrate_branch or "").strip()
        target.push_integrate = push_integrate
        invocation.repositories = [target]
        suffix = "push-integrate" if push_integrate else "integrate"
        task = RunnerTask(
            id=f"rt-{time.time_ns()}-{safe_runner_path(rc.repository_id)}-{suffix}",
            runner_id=runner.id,
            provider="terminal",
            action=RunnerTaskActionIntegrate,
            integration_label=_integration_commit_label(run),
            workspace=runner_workspace_rel(run, INTEGRATION_TASK_NODE),
            status=RunnerTaskQueued,
            max_attempts=1,
            run_id=run.id,
            node_id=INTEGRATION_TASK_NODE,
            invocation=invocation,
        )
        await self.repo.runners.put_runner_task(task)
        await _notify_runner_dispatch(self, "terminal")
        final = await _maybe_await(self.await_runner_task(ctx, task.id, None))
        if isinstance(final, tuple) and len(final) == 2:
            final, error = final
            if error is not None:
                raise error if isinstance(error, BaseException) else RuntimeError(str(error))
        if final.status == RunnerTaskSuccess:
            pass
        elif final.status == RunnerTaskCanceled:
            raise RuntimeError("integrate canceled")
        else:
            message = (final.error or "").strip()
            if message == "":
                message = "integrate failed on runner"
            raise RuntimeError(message)
        results: list[RunnerIntegrationResult] = []
        if (final.result or "").strip() != "":
            try:
                decoded = json.loads(final.result)
                results = [
                    item if isinstance(item, RunnerIntegrationResult) else RunnerIntegrationResult.from_wire(item)
                    for item in decoded
                ]
            except Exception as exc:
                raise RuntimeError(f"decode integrate result: {exc}") from exc
        conflicts: list[str] = []
        for result in results:
            conflicts.extend(result.conflicts or [])
            if result.head:
                await _observe(
                    self,
                    run.id,
                    "",
                    TelemetryEvent(
                        category="sandbox",
                        name="work_branch.integrated",
                        phase="finish",
                        message=(
                            f"{result.name} @ {result.work_branch} ← {result.integrate_branch} → {result.head}"
                        ),
                        attributes={
                            "repositoryId": result.repository_id,
                            "workBranch": result.work_branch,
                            "integrateBranch": result.integrate_branch,
                            "commit": result.head,
                            "pushedIntegrate": result.pushed_integrate,
                            "runnerId": runner.id,
                        },
                    ),
                )
        return conflicts


__all__ = [
    "INTEGRATION_TASK_NODE",
    "RunnerIntegrateMixin",
    "bind_runner_repositories",
    "runner_workspace_rel",
]
