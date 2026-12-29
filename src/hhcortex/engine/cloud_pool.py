"""Cloud runner pool selection and binding."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.run import run_repository_contexts
from hhcortex.domain.runner import (
    runner_supports_conversation_cli,
    runner_supports_integrate,
    runner_supports_native_sandbox,
    runner_supports_project_credentials,
    runner_supports_reported_outputs,
)

from .workspace_owner import has_code_workspace, has_workspace_progress

POOL_BIND_WAIT = dt.timedelta(minutes=10)
pool_bind_wait = POOL_BIND_WAIT


def _bind_wait() -> dt.timedelta:
    value = globals().get("poolBindWait")
    if value is None:
        value = globals().get("pool_bind_wait", POOL_BIND_WAIT)
    if isinstance(value, (int, float)):
        return dt.timedelta(seconds=value)
    return value


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _trim(value: str | None) -> str:
    return (value or "").strip()


@dataclass
class CloudRunnerPool:
    label: str = ""
    projects: list[str] = field(default_factory=list)
    required: bool = False

    @property
    def Label(self) -> str:
        return self.label

    @property
    def Projects(self) -> list[str]:
        return self.projects

    @property
    def Required(self) -> bool:
        return self.required

    def serves(self, project_id: str) -> bool:
        return self.label != "" and cloud_pool_serves(self.projects, project_id)


def parse_cloud_runner_projects(raw: str) -> list[str]:
    out: list[str] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if part:
            out.append(part)
    return out


def cloud_pool_serves(projects: list[str], project_id: str) -> bool:
    project_id = _trim(project_id)
    for p in projects or []:
        if p == "*" or (project_id != "" and p == project_id):
            return True
    return False


def pool_runner_capable(runner: Any, label: str) -> bool:
    if (
        getattr(runner, "owner_user_id", 0) != 0
        or not runner_supports_reported_outputs(runner)
        or not runner_supports_integrate(runner)
    ):
        return False
    for runner_label in getattr(runner, "labels", None) or []:
        if (runner_label or "").strip() == label:
            return True
    return False


def pool_runner_eligible(runner: Any, label: str) -> bool:
    return (
        getattr(runner, "status", "") == domain_constants.RunnerStatusOnline
        and pool_runner_capable(runner, label)
    )


def is_pool_run(run: Any) -> bool:
    ec = getattr(run, "execution_context", None)
    return getattr(ec, "execution_pool", "") == domain_constants.ExecutionModeCloud


def _sop_native_runner_supports(
    runner: Any, driver: str, wf: Any, repositories: list[Any]
) -> bool:
    try:
        from .sop_sandbox import sop_native_runner_supports

        return bool(sop_native_runner_supports(runner, driver, wf, repositories))
    except Exception:
        pass
    if not runner_supports_native_sandbox(runner, driver):
        return False
    if (
        getattr(wf, "project_credential_ids", None)
        and not runner_supports_project_credentials(runner)
    ):
        return False
    for repository in repositories or []:
        provider = getattr(repository, "provider", "")
        if provider == domain_constants.RepositoryProviderSSH:
            from hhcortex.domain.runner import runner_supports_git_ssh

            if not runner_supports_git_ssh(runner):
                return False
        if provider == domain_constants.RepositoryProviderHTTP:
            from hhcortex.domain.runner import runner_supports_git_plain_http

            if not runner_supports_git_plain_http(runner):
                return False
        if getattr(repository, "create_new_work_branch", False):
            from hhcortex.domain.runner import runner_supports_create_new_work_branch

            if not runner_supports_create_new_work_branch(runner):
                return False
        elif getattr(repository, "require_existing_work_branch", False):
            from hhcortex.domain.runner import runner_supports_existing_work_branch

            if not runner_supports_existing_work_branch(runner):
                return False
    return True


def _ctx_done(ctx: Any) -> bool:
    if ctx is None:
        return False
    check = getattr(ctx, "is_set", None)
    if callable(check):
        try:
            return bool(check())
        except Exception:
            return False
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            return False
    return False


class CloudPoolMixin:
    """Engine methods for cloud pools."""

    def configure_cloud_runner_pool(self, pool: CloudRunnerPool | dict[str, Any]) -> None:
        if isinstance(pool, dict):
            pool = CloudRunnerPool(
                label=pool.get("label", ""),
                projects=list(pool.get("projects", []) or []),
                required=bool(pool.get("required", False)),
            )
        elif not isinstance(pool, CloudRunnerPool):
            pool = CloudRunnerPool()
        pool = CloudRunnerPool(
            label=_trim(pool.label), projects=list(pool.projects or []), required=pool.required
        )
        with self.mu:
            self.cloud_pool = pool

    async def cloud_pool_runner(self, project_id: str) -> Any:
        with self.mu:
            pool = self.cloud_pool
        if not pool.serves(project_id):
            return None
        return await self.pick_pool_runner(pool.label)

    async def conversation_cloud_runner(self, project_id: str) -> str:
        with self.mu:
            pool = self.cloud_pool
        if not pool.serves(project_id):
            return ""
        for runner in await self.repo.runners.runners():
            if pool_runner_eligible(runner, pool.label) and runner_supports_conversation_cli(
                runner
            ):
                return runner.id
        raise ValueError("云端暂无支持对话的在线执行机器，请升级 Runner 后重试")

    async def pick_pool_runner(
        self, label: str, allowed: Callable[[Any], bool] | None = None
    ) -> Any:
        candidates = await self.eligible_pool_runners(label)
        if allowed is not None:
            candidates = [runner for runner in candidates if allowed(runner)]
        if not candidates:
            return None
        return candidates[random.randrange(len(candidates))]

    async def eligible_pool_runners(self, label: str) -> list[Any]:
        out: list[Any] = []
        for runner in await self.repo.runners.runners():
            if pool_runner_eligible(runner, label):
                out.append(runner)
        return out

    async def cloud_pool_required(self, project_id: str) -> bool:
        with self.mu:
            pool = self.cloud_pool
        return bool(pool.required and pool.serves(project_id))

    async def cloud_pool_has_eligible_runner(self, project_id: str) -> bool:
        with self.mu:
            pool = self.cloud_pool
        if not pool.serves(project_id):
            return False
        return len(await self.eligible_pool_runners(pool.label)) > 0

    async def local_platform_online(self) -> bool:
        if self.executes():
            return True
        with self.mu:
            draining = self.draining
            fallback = _trim(self.fallback_worker_url)
        if draining:
            return False
        if fallback != "":
            return True
        return bool(await self.repo.engine_instances.has_live_worker())

    async def platform_runner_online(self, project_id: str) -> bool:
        return (
            await self.local_platform_online()
            and not await self.cloud_pool_required(project_id)
        ) or await self.cloud_pool_has_eligible_runner(project_id)

    async def cloud_pool_status(self) -> tuple[bool, int]:
        label = self.cloud_pool_label()
        if label == "":
            return False, 0
        return True, len(await self.eligible_pool_runners(label))

    def cloud_pool_label(self) -> str:
        with self.mu:
            pool = self.cloud_pool
            return pool.label if pool is not None else ""

    async def _validate_auto_assign_binding(self, run: Any) -> None:
        fn = getattr(self, "validate_auto_assign_binding", None)
        if callable(fn):
            await _maybe_await(fn(run))
            return
        ec = run.execution_context
        runner_id = ec.execution_runner_id
        if runner_id == "":
            if ec.execution_mode == domain_constants.ExecutionModeCloud:
                return
            raise ValueError("LOOP 正在等待自动分配执行机器")
        runner = await self.repo.runners.runner(runner_id)
        if runner is None or runner.status != domain_constants.RunnerStatusOnline:
            raise ValueError(f"无法重连原执行环境：执行机器 {runner_id} 暂不可用")
        if getattr(run, "concurrency_exempt", False):
            can_use = await self.repo.runners.can_use_runner(
                runner, ec.project_id, ec.responsible_user_id
            )
            if not can_use:
                raise PermissionError(f"执行机器 {runner_id} 无权用于当前项目")
        elif getattr(runner, "owner_user_id", 0) != 0:
            raise ValueError(f"原执行机器 {runner_id} 已退出平台执行池")

    async def _discard_local_sandbox(self, run_id: str) -> None:
        fn = getattr(self, "discard_local_sandbox", None)
        if callable(fn):
            await _maybe_await(fn(run_id))
            return
        release = getattr(self, "release_run_environment", None)
        if callable(release):
            try:
                await _maybe_await(release(run_id, False))
            except Exception:
                pass
        if self.sandboxes is not None:
            discard = getattr(self.sandboxes, "discard_run_container", None)
            if callable(discard):
                try:
                    await _maybe_await(discard(run_id))
                except Exception:
                    pass

    async def bind_pool_runner(self, ctx: Any, run: Any, node_id: str) -> Any:
        ec = run.execution_context
        if ec.workflow_runner_pinned:
            try:
                await self.require_workflow_runner(
                    ec.project_id, ec.responsible_user_id, ec.execution_runner_id
                )
            except Exception as err:
                from hhcortex import apperr as _apperr

                message = f"绑定的执行机器{err}"
                if isinstance(err, _apperr.AppError):
                    raise _apperr.AppError(err.kind, message, dict(err.fields)) from err
                raise ValueError(message) from err
            return run
        if ec.execution_pool == domain_constants.ExecutionPoolProjectAuto:
            await self._validate_auto_assign_binding(run)
            return run
        if ec.execution_pinned:
            runner_id = ec.execution_runner_id
            if runner_id != "":
                runner = await self.repo.runners.runner(runner_id)
                if runner is None or runner.status != domain_constants.RunnerStatusOnline:
                    raise ValueError("会话绑定的执行机器暂不可用，请等待原机器恢复")
            return run
        release = self.lock_pool_binding(run.id)
        if inspect.isawaitable(release):
            release = await release
        try:
            fresh = await self.repo.runs.run_progress(run.id)
            if fresh is not None:
                run = fresh
            ec = run.execution_context
            convert = (
                ec.execution_mode == domain_constants.ExecutionModeCloud
                and await self.cloud_pool_required(ec.project_id)
            )
            if convert and has_code_workspace(run) and has_workspace_progress(run, node_id):
                convert = False
            if not is_pool_run(run) and not convert:
                return run
            previous = _trim(ec.execution_runner_id)
            if previous != "" and not convert:
                runner = await self.repo.runners.runner(previous)
                if runner is not None and runner.status == domain_constants.RunnerStatusOnline:
                    return run
                if has_code_workspace(run) and has_workspace_progress(run, node_id):
                    name = previous
                    if runner is not None and _trim(getattr(runner, "name", "")) != "":
                        name = runner.name
                    return await self.wait_for_bound_pool_runner(ctx, run, node_id, name)
            label = self.cloud_pool_label()
            if label == "":
                raise ValueError("云端执行池未配置，无法为该运行分配执行机器")
            wait = _bind_wait()
            minutes = int(wait.total_seconds() // 60)
            deadline = _utcnow() + wait
            compatible: Callable[[Any], bool] | None = None
            snapshot = run.workflow_snapshot.sandbox_snapshot
            if (
                run.workflow_snapshot.auto_select_sandbox
                and snapshot is not None
                and snapshot.profile.driver != domain_constants.SandboxDriverDocker
            ):
                repositories = run_repository_contexts(run)

                def compatible_runner(candidate: Any) -> bool:
                    return _sop_native_runner_supports(
                        candidate,
                        snapshot.profile.driver,
                        run.workflow_snapshot,
                        repositories,
                    )

                compatible = compatible_runner
            runner = None
            announced = False
            while True:
                runner = await self.pick_pool_runner(label, compatible)
                if runner is not None:
                    break
                if _utcnow() > deadline:
                    raise ValueError(
                        f"云端执行池（{label}）在 {minutes} 分钟内没有在线的执行机器，"
                        "请确认执行机器已启动并在线后重试"
                    )
                if not announced:
                    announced = True

                    def announce(c: Any) -> None:
                        self.event(
                            c,
                            node_id,
                            "execution.waiting",
                            f"云端执行池（{label}）暂无在线的执行机器，最多等待 {minutes} 分钟",
                        )

                    await self.update_run(run.id, announce)
                if _ctx_done(ctx):
                    raise TimeoutError("context canceled")
                remaining = (deadline - _utcnow()).total_seconds()
                if remaining > 0:
                    await asyncio.sleep(min(2.0, remaining))

            def bind(c: Any) -> None:
                c.execution_context.execution_mode = domain_constants.ExecutionModeRunner
                c.execution_context.execution_pool = domain_constants.ExecutionModeCloud
                c.execution_context.execution_runner_id = runner.id
                c.execution_context.runner_workspace_layout = (
                    domain_constants.RunnerWorkspaceLayoutShared
                )
                msg = f"已分配云端执行机器 {runner.name}"
                if previous != "":
                    name = previous

                    # Resolve the old runner name lazily is impossible inside a
                    # sync mutate; the caller captured it below.
                    if previous_name:
                        name = previous_name
                    msg = (
                        f"执行机器 {name} 不可用，已切换到云端执行机器 {runner.name} 重新拉取代码"
                    )
                self.event(c, node_id, "execution.bound", msg)

            previous_name = ""
            if previous != "":
                old = await self.repo.runners.runner(previous)
                if old is not None and _trim(old.name) != "":
                    previous_name = old.name
            await self.update_run(run.id, bind)
            bound = await self.repo.runs.run_progress(run.id)
            if bound is None:
                raise ValueError("run not found")
            await self._discard_local_sandbox(run.id)
            return bound
        finally:
            release()

    async def wait_for_bound_pool_runner(
        self, ctx: Any, run: Any, node_id: str, name: str
    ) -> Any:
        wait = _bind_wait()
        minutes = int(wait.total_seconds() // 60)
        deadline = _utcnow() + wait

        def waiting(c: Any) -> None:
            self.event(
                c,
                node_id,
                "execution.waiting",
                f"执行机器 {name} 暂时离线，等待原机器恢复以继续使用已有工作区，最多等待 {minutes} 分钟",
            )

        await self.update_run(run.id, waiting)
        while True:
            if _ctx_done(ctx):
                raise TimeoutError("context canceled")
            if _utcnow() >= deadline:
                raise ValueError(
                    f"执行机器 {name} 在 {minutes} 分钟内未恢复在线，工作区和之前节点的代码改动仍保留在原机器上；"
                    "请等该机器恢复后重试，或从头重跑"
                )
            runner = await self.repo.runners.runner(
                run.execution_context.execution_runner_id
            )
            if runner is not None and runner.status == domain_constants.RunnerStatusOnline:
                def resumed(c: Any) -> None:
                    self.event(
                        c,
                        node_id,
                        "execution.resumed",
                        f"执行机器 {name} 已恢复在线，继续使用原工作区",
                    )

                await self.update_run(run.id, resumed)
                current = await self.repo.runs.run_progress(run.id)
                if current is None:
                    raise ValueError("run not found")
                return current
            remaining = (deadline - _utcnow()).total_seconds()
            if remaining > 0:
                await asyncio.sleep(min(2.0, remaining))

    ConfigureCloudRunnerPool = configure_cloud_runner_pool  # type: ignore[assignment]
    ConversationCloudRunner = conversation_cloud_runner  # type: ignore[assignment]
    PlatformRunnerOnline = platform_runner_online  # type: ignore[assignment]
    CloudPoolStatus = cloud_pool_status  # type: ignore[assignment]


__all__ = [
    "POOL_BIND_WAIT",
    "CloudPoolMixin",
    "CloudRunnerPool",
    "cloud_pool_serves",
    "is_pool_run",
    "parse_cloud_runner_projects",
    "pool_bind_wait",
    "pool_runner_capable",
    "pool_runner_eligible",
]