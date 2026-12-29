"""Align baseline actions dispatched to execution runners."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from datetime import timedelta

from hhcortex.domain.constants import (
    RepositoryProviderSSH,
    RunnerTaskActionAlignBaseline,
    RunnerTaskCanceled,
    RunnerTaskFailed,
    RunnerTaskQueued,
    RunnerTaskSuccess,
)
from hhcortex.domain.models import (
    RepositoryContext,
    RunnerAlignResult,
    RunnerInvocation,
    RunnerRepository,
    RunnerTask,
)
from hhcortex.domain.runner import runner_supports_align_baseline
from hhcortex.domain.workflow import normalize_integrate_branch
from hhcortex.gitwork.context import Context
from hhcortex.gitwork.ssh import with_ssh_keys
from hhcortex.runtime.core import RunCredentials

from .align import (
    AlignConflictError,
    _align_integrate_baseline,
    should_align_integrate,
    with_run_git_credentials,
)
from .gate_submit import safe_runner_path

ALIGN_TASK_TIMEOUT = timedelta(minutes=15)


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


async def _with_ssh_known_hosts(engine, ctx):
    fn = getattr(engine, "with_ssh_known_hosts", None)
    if fn is None:
        fn = getattr(engine, "withSSHKnownHosts", None)
    if fn is None:
        return ctx
    return await _maybe_await(fn(ctx))


def _cloud_pool_label(engine) -> str:
    fn = getattr(engine, "cloud_pool_label", None)
    if callable(fn):
        value = fn()
        return (value or "").strip()
    label = getattr(engine, "cloud_pool_label", None)
    if isinstance(label, str):
        return label.strip()
    pool = getattr(engine, "cloud_pool", None)
    if pool is not None:
        return (getattr(pool, "label", "") or "").strip()
    return ""


async def _pick_pool_runner(engine, label: str):
    fn = getattr(engine, "pick_pool_runner", None)
    if fn is not None:
        result = await _maybe_await(fn(label))
        if isinstance(result, tuple):
            runner, ok = result
            return runner if ok else None
        return result
    repo = getattr(engine, "repo", None)
    if repo is None:
        return None
    runners = await repo.runners.runners() if getattr(repo, "runners", None) is not None else []
    for runner in runners:
        if label in (runner.labels or []) and runner_supports_align_baseline(runner):
            return runner
    return None


async def _require_capabilities(engine, runner_id: str, repositories: list[RepositoryContext]) -> None:
    fn = getattr(engine, "require_runner_repository_capabilities", None)
    if fn is None:
        return
    result = await _maybe_await(fn(runner_id, repositories))
    if isinstance(result, tuple) and len(result) == 2:
        _, err = result
        if err is not None:
            raise err if isinstance(err, BaseException) else RuntimeError(str(err))
    elif isinstance(result, BaseException):
        raise result


async def _notify_dispatch(engine, provider: str) -> None:
    fn = getattr(engine, "notify_runner_dispatch", None)
    if fn is None:
        return
    await _maybe_await(fn(provider))


async def _await_runner_task(engine, task_id: str):
    fn = getattr(engine, "await_runner_task", None)
    if fn is not None:
        result = await _maybe_await(fn(Context(), task_id, None))
        if isinstance(result, tuple):
            final, err = result
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
            return final
        return result
    repo = getattr(engine, "repo", None)
    deadline = time.monotonic() + ALIGN_TASK_TIMEOUT.total_seconds()
    while True:
        task = await repo.runners.runner_task(task_id)
        if task is not None and task.status in (RunnerTaskSuccess, RunnerTaskCanceled, RunnerTaskFailed):
            return task
        if time.monotonic() >= deadline:
            raise TimeoutError("align_baseline task timeout")
        await asyncio.sleep(0.05)


async def lock_integration_for_engine(engine, repository_id: str):
    repo = getattr(engine, "repo", None)
    delivery = getattr(repo, "delivery", None) if repo is not None else None
    if delivery is None:
        delivery = getattr(engine, "repo", None)
    if delivery is None:
        from .align import lock_integration

        return await lock_integration(None, repository_id)
    locker = getattr(delivery, "lock_integration", None)
    if locker is None:
        from .align import lock_integration

        return await lock_integration(None, repository_id)
    release = await locker(repository_id, timedelta(minutes=10))
    if isinstance(release, tuple):
        release, err = release
        if err is not None:
            raise err if isinstance(err, BaseException) else RuntimeError(str(err))
    return release


class RunnerAlignMixin:
    async def align_baseline_for_user(self, repository: RepositoryContext, user_id: int) -> None:
        await self.align_baseline(repository, user_id)

    async def align_baseline(self, repository: RepositoryContext, user_id: int) -> None:
        if not should_align_integrate(repository):
            return
        runner = await self.align_runner(repository)
        ssh = repository.provider == RepositoryProviderSSH
        if runner is None:
            credentials_map = {}
            creds_getter = getattr(self.repo.users, "git_http_credential_secrets", None)
            if creds_getter is not None:
                credentials_map = await creds_getter(user_id) or {}
            ctx = with_run_git_credentials(
                Context(), RunCredentials(git_http_credentials=credentials_map)
            )
            if ssh:
                keys = await self.repo.users.git_ssh_keys_for_remotes(user_id, [repository.clone_url])
                ctx = with_ssh_keys(await _with_ssh_known_hosts(self, ctx), keys)
            await _align_integrate_baseline(ctx, repository, self.repo.delivery)
            return
        await _require_capabilities(self, runner.id, [repository])
        unlock = await lock_integration_for_engine(self, repository.repository_id)
        try:
            integrate = normalize_integrate_branch(repository.integrate_branch)
            task_id = f"rt-{time.time_ns()}-{safe_runner_path(repository.repository_id)}-align"
            invocation = RunnerInvocation(
                git_http_user_id=user_id,
                repositories=[
                    RunnerRepository(
                        repository_id=repository.repository_id,
                        name=repository.name,
                        clone_url=repository.clone_url,
                        use_ssh=ssh,
                        integrate_branch=integrate,
                        default_branch=(repository.default_branch or "").strip(),
                    )
                ],
            )
            if ssh:
                invocation.git_ssh_user_id = user_id
            task = RunnerTask(
                id=task_id,
                runner_id=runner.id,
                provider="terminal",
                action=RunnerTaskActionAlignBaseline,
                workspace="align/" + task_id,
                status=RunnerTaskQueued,
                max_attempts=1,
                invocation=invocation,
            )
            await self.repo.runners.put_runner_task(task)
            await _notify_dispatch(self, "terminal")
            final = await _await_runner_task(self, task_id)
            error = runner_align_outcome(
                final, integrate, (repository.default_branch or "").strip()
            )
            if error is not None:
                raise error
        finally:
            if unlock is not None:
                await _maybe_await(unlock())

    async def align_runner(self, repository: RepositoryContext):
        label = _cloud_pool_label(self)
        if label == "" or (repository.clone_url or "").strip() == "":
            return None
        runner = await _pick_pool_runner(self, label)
        if runner is None or not runner_supports_align_baseline(runner):
            return None
        return runner


def runner_align_outcome(final: RunnerTask, integrate: str, default_branch: str) -> BaseException | None:
    if final.status != RunnerTaskSuccess:
        msg = (final.error or "").strip()
        if msg == "":
            msg = f"align_baseline {final.status} on runner"
        return RuntimeError(msg)
    try:
        result = RunnerAlignResult.from_wire(json.loads(final.result or "null"))
    except Exception as exc:
        return ValueError(f"decode align result: {exc}")
    if result.conflicts:
        return AlignConflictError(
            integrate=integrate,
            default=default_branch,
            files=result.conflicts,
            blocks=result.blocks,
        )
    return None


__all__ = [
    "ALIGN_TASK_TIMEOUT",
    "RunnerAlignMixin",
    "runner_align_outcome",
]