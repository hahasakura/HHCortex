"""Project auto-assignment of queued RUNs to execution machines."""

from __future__ import annotations

import copy
import datetime as dt
import logging
import random
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import Runner, RunnerLoad, SandboxProfile
from hhcortex.domain.project import project_has_writable_member
from hhcortex.domain.runner import (
    runner_default_selection_blocker,
    runner_supports_integrate,
    runner_supports_native_sandbox,
    runner_supports_project_credentials,
    runner_supports_reported_outputs,
)
from hhcortex.gofmt import go_quote

from ._common import ensure_utc, maybe_await, repo_call, run_repositories, utcnow
from .cloud_pool import CloudRunnerPool, pool_runner_capable
from .runner_dispatch import runner_repository_capability_error

_log = logging.getLogger(__name__)

AUTO_ASSIGN_OFFLINE_GRACE = dt.timedelta(minutes=2)
autoAssignOfflineGrace = AUTO_ASSIGN_OFFLINE_GRACE
_PLATFORM_ADMISSION_BUCKET_KEY = "platform"


# ---------------------------------------------------------------------------
# Pure helpers


@dataclass
class autoAssignCandidate:
    """A platform or shared execution machine candidate."""

    runner: Runner = field(default_factory=Runner)
    shared: bool = False
    executor_defaults: dict[str, Any] = field(default_factory=dict)

    def bucket(self) -> str:
        if self.shared:
            return "runner:" + (self.runner.id or "")
        return _PLATFORM_ADMISSION_BUCKET_KEY

    def bind(self, ec: Any) -> Any:
        bound = copy.copy(ec)
        bound.execution_pool = domain_constants.ExecutionPoolProjectAuto
        bound.execution_runner_id = self.runner.id or ""
        bound.execution_mode = domain_constants.ExecutionModeCloud
        bound.runner_workspace_layout = ""
        if (self.runner.id or "") != "":
            bound.execution_mode = domain_constants.ExecutionModeRunner
            bound.runner_workspace_layout = domain_constants.RunnerWorkspaceLayoutShared
        return bound

    Bucket = bucket
    Bind = bind


AutoAssignCandidate = autoAssignCandidate


def auto_assign_runner_capabilities(
    runner: Any,
    wf: Any,
    ec: Any,
    repositories: Any,
) -> BaseException | None:
    if runner is None or (getattr(runner, "id", "") or "") == "":
        return None
    error = runner_repository_capability_error(runner, repositories)
    if error is not None:
        return error
    if len(getattr(wf, "project_credential_ids", None) or []) > 0 and not runner_supports_project_credentials(runner):
        return ValueError("请升级执行机器以使用项目凭据")
    scheduled = (getattr(ec, "shared_schedule_id", "") or "") != "" or (
        getattr(ec, "schedule_job_id", "") or ""
    ) != ""
    if (
        scheduled
        and not (runner_supports_reported_outputs(runner) and runner_supports_integrate(runner))
        and any(
            ((getattr(rc, "integrate_branch", "") or "").strip() != "")
            for rc in repositories or []
        )
    ):
        return ValueError("请升级执行机器以合入定时任务的集成分支")
    return None


def rank_auto_assign_candidates(
    candidates: Any,
    loads: Any,
    platform_limit: int,
) -> list[autoAssignCandidate]:
    available: list[autoAssignCandidate] = []
    load_map = loads or {}
    for candidate in candidates or []:
        limit = candidate.runner.run_limit if candidate.shared else platform_limit
        load = load_map.get(candidate.bucket()) or RunnerLoad()
        if limit == 0 or (load.occupied_runs < limit and load.queued_runs == 0):
            available.append(candidate)
    random.shuffle(available)

    def sort_key(candidate: autoAssignCandidate) -> tuple[int, int]:
        load = load_map.get(candidate.bucket()) or RunnerLoad()
        return (int(load.running_runs), int(load.occupied_runs))

    return sorted(available, key=sort_key)


def runner_offline_since(runner: Any) -> Any:
    updated_at = ensure_utc(getattr(runner, "updated_at", None))
    last_seen_at = ensure_utc(getattr(runner, "last_seen_at", None))
    if last_seen_at is not None and (updated_at is None or last_seen_at > updated_at):
        return last_seen_at
    return updated_at


# ---------------------------------------------------------------------------
# Mixin


class RunnerAutoAssignMixin:
    """Project auto-assignment: candidate selection, planning, admission."""

    async def platform_auto_candidates(self, project_id: str, include_offline: bool) -> list[autoAssignCandidate]:
        lock = getattr(self, "mu", None)
        if lock is not None:
            with lock:
                pool = getattr(self, "cloud_pool", None)
        else:
            pool = getattr(self, "cloud_pool", None)
        pool = pool or CloudRunnerPool()
        serves = pool.serves(project_id)
        candidates: list[autoAssignCandidate] = []
        if serves:
            all_runners = await repo_call(self.repo, "runners", domain="runners") or []
            for runner in all_runners:
                if pool_runner_capable(runner, pool.label) and (
                    include_offline or runner.status == domain_constants.RunnerStatusOnline
                ):
                    candidates.append(autoAssignCandidate(runner=runner))
            random.shuffle(candidates)
        local_fn = getattr(self, "local_platform_online", None)
        local_online = bool(await maybe_await(local_fn())) if callable(local_fn) else False
        required = bool(getattr(pool, "required", False))
        if local_online and not (required and serves):
            candidates.append(autoAssignCandidate())
        return candidates

    PlatformAutoCandidates = platform_auto_candidates

    async def auto_assign_candidates(self, ec: Any, include_offline: bool) -> list[autoAssignCandidate]:
        project = await repo_call(self.repo, "project", getattr(ec, "project_id", ""), domain="projects")
        if isinstance(project, tuple) and len(project) == 2:
            project, err = project
            if err is not None:
                project = None
        if (
            project is None
            or getattr(project, "archived_at", None) is not None
            or not project_has_writable_member(project, int(getattr(ec, "responsible_user_id", 0) or 0))
        ):
            return []
        candidates = await self.platform_auto_candidates(getattr(ec, "project_id", ""), include_offline)
        views = (
            await repo_call(
                self.repo,
                "runners_for_user",
                int(getattr(ec, "responsible_user_id", 0) or 0),
                getattr(ec, "project_id", ""),
                domain="runners",
            )
            or []
        )
        for view in views:
            runner = getattr(view, "runner", None)
            if runner is None or not getattr(view, "can_use_in_project", False):
                continue
            probe = copy.copy(runner)
            if include_offline:
                probe.status = domain_constants.RunnerStatusOnline
            if runner_default_selection_blocker(probe) == "":
                candidates.append(autoAssignCandidate(runner=runner, shared=True))
        return candidates

    AutoAssignCandidates = auto_assign_candidates

    async def _auto_assign_plan_executors(
        self,
        wf: Any,
        ec: Any,
        preflight: bool,
    ) -> tuple[dict[str, Any], list[Any]]:
        fn = getattr(self, "plan_sop_executors", None)
        if callable(fn):
            try:
                result = await maybe_await(fn(wf, ec, preflight))
                if isinstance(result, tuple) and len(result) == 3:
                    defaults, requirements, err = result
                    if err is not None:
                        raise err if isinstance(err, BaseException) else RuntimeError(str(err))
                    return defaults or {}, list(requirements or [])
                return result
            except ModuleNotFoundError as exc:
                if "node_execute" not in (getattr(exc, "name", "") or ""):
                    raise
        from .run_preflight import fallback_plan_sop_executor_steps

        return await fallback_plan_sop_executor_steps(
            self, wf, ec, preflight, None, getattr(ec, "language", "") or ""
        )

    async def plan_auto_assign_candidate(
        self,
        candidate: autoAssignCandidate,
        wf: Any,
        ec: Any,
        repositories: Any,
    ) -> BaseException | None:
        error = auto_assign_runner_capabilities(candidate.runner, wf, ec, repositories)
        if error is not None:
            return error
        if int(getattr(ec, "responsible_user_id", 0) or 0) > 0:
            try:
                defaults, requirements = await self._auto_assign_plan_executors(
                    wf, candidate.bind(ec), True
                )
            except Exception as exc:
                return exc
            for requirement in requirements or []:
                if not getattr(requirement, "configured", False):
                    name = (
                        (getattr(requirement, "name", "") or "")
                        or (getattr(requirement, "kind", "") or "")
                        or "LOOP 默认执行器"
                    )
                    return ValueError(f"请在个人配置中添加可用的执行器凭据（{name}）")
            candidate.executor_defaults = defaults or {}
        return None

    PlanAutoAssignCandidate = plan_auto_assign_candidate

    def candidate_supports_sandbox(self, candidate: autoAssignCandidate, driver: str) -> bool:
        runner_id = (getattr(candidate.runner, "id", "") or "")
        if runner_id == "":
            executes_fn = getattr(self, "executes", None)
            executes = bool(executes_fn()) if callable(executes_fn) else False
            if driver == domain_constants.SandboxDriverDocker:
                if not executes:
                    return True
                from .run_preflight import _docker_ready

                return bool(_docker_ready())
            if not executes:
                return False
            from .run_preflight import _native_sandbox_available

            return bool(_native_sandbox_available(driver))
        return driver == domain_constants.SandboxDriverDocker or runner_supports_native_sandbox(
            candidate.runner, driver
        )

    CandidateSupportsSandbox = candidate_supports_sandbox

    async def prepare_auto_assign(
        self,
        ctx: Any,
        wf: Any,
        ec: Any,
        repositories: Any,
        input_text: str,
        preflight: bool,
    ) -> tuple[list[autoAssignCandidate] | None, Any, str, BaseException | None]:
        profile: Any = SandboxProfile()
        try:
            if not bool(getattr(wf, "auto_select_sandbox", False)):
                loaded = await repo_call(
                    self.repo, "workflow_sandbox", getattr(wf, "sandbox_profile_id", ""), domain="catalog"
                )
                if isinstance(loaded, tuple) and len(loaded) == 2:
                    loaded, loaded_err = loaded
                    if loaded_err is not None:
                        loaded = None
                if loaded is None:
                    return (
                        None,
                        SandboxProfile(),
                        "",
                        ValueError(
                            f"sandbox profile {go_quote(getattr(wf, 'sandbox_profile_id', ''))} not found"
                        ),
                    )
                profile = loaded
            candidates: list[autoAssignCandidate] = []
            incompatible: BaseException | None = None
            for candidate in await self.auto_assign_candidates(ec, False):
                error = await self.plan_auto_assign_candidate(candidate, wf, ec, repositories)
                if error is not None:
                    if incompatible is None:
                        incompatible = error
                    continue
                candidates.append(candidate)
            if len(candidates) == 0:
                if incompatible is not None:
                    return (
                        None,
                        profile,
                        "",
                        ValueError(f"没有在线执行机器可运行此 LOOP：{incompatible}"),
                    )
                return (
                    None,
                    profile,
                    "",
                    ValueError(
                        "项目暂无可用的在线执行机器，请启动平台执行机器或共享一台在线机器"
                    ),
                )
            if not preflight:
                assign_fn = getattr(self, "assign_sop_work_branches", None)
                try:
                    if callable(assign_fn):
                        await maybe_await(
                            assign_fn(ctx, ec, repositories, input_text, utcnow(), candidates)
                        )
                    else:
                        from .run_start import assign_work_branches

                        assign_work_branches(repositories, lambda: "")
                except Exception as exc:
                    return None, profile, "", exc
                branch_incompatible: BaseException | None = None
                kept: list[autoAssignCandidate] = []
                for candidate in candidates:
                    error = auto_assign_runner_capabilities(
                        candidate.runner, wf, ec, repositories
                    )
                    if error is not None:
                        branch_incompatible = error
                        continue
                    kept.append(candidate)
                candidates = kept
                if len(candidates) == 0:
                    return (
                        None,
                        profile,
                        "",
                        ValueError(f"没有在线执行机器可运行此 LOOP：{branch_incompatible}"),
                    )
            selection = ""
            if bool(getattr(wf, "auto_select_sandbox", False)):
                selector_ec = ec
                access_fn = getattr(self, "sop_executor_access", None)
                if callable(access_fn):
                    for candidate in candidates:
                        candidate_ec = candidate.bind(ec)
                        try:
                            access = await maybe_await(access_fn(candidate_ec))
                            defaults = access.defaults()
                        except Exception:
                            continue
                        if (getattr(defaults, "executor", "") or "") != "":
                            selector_ec = candidate_ec
                            break

                def supported(profile_candidate: Any) -> bool:
                    driver = getattr(profile_candidate, "driver", "") or ""
                    return any(
                        self.candidate_supports_sandbox(candidate, driver)
                        for candidate in candidates
                    )

                select_fn = getattr(self, "select_sop_sandbox_for_targets", None)
                if not callable(select_fn):
                    from .sop_sandbox import select_sop_sandbox_for_targets as select_fn
                try:
                    selected = await maybe_await(
                        select_fn(
                            ctx,
                            wf,
                            selector_ec,
                            repositories,
                            input_text,
                            "",
                            supported,
                            None,
                            preflight,
                        )
                    )
                    if isinstance(selected, tuple):
                        profile = selected[0]
                        selection = selected[1] if len(selected) > 1 else ""
                    else:
                        profile = selected
                except Exception as exc:
                    return None, SandboxProfile(), "", exc
            platform_added = False
            compatible: list[autoAssignCandidate] = []
            profile_driver = getattr(profile, "driver", "") or ""
            for candidate in candidates:
                if (not candidate.shared and platform_added) or not self.candidate_supports_sandbox(
                    candidate, profile_driver
                ):
                    continue
                compatible.append(candidate)
                platform_added = platform_added or not candidate.shared
            if len(compatible) == 0:
                return (
                    None,
                    profile,
                    "",
                    ValueError(
                        f"没有在线执行机器支持此 LOOP 的沙箱 {getattr(profile, 'id', '')}"
                        f"（{getattr(profile, 'driver', '')}），请启用兼容的沙箱或执行机器"
                    ),
                )
            return compatible, profile, selection, None
        except Exception as exc:
            return None, profile if profile is not None else SandboxProfile(), "", exc

    PrepareAutoAssign = prepare_auto_assign

    async def submit_auto_assign_run(self, run: Any, candidates: Any) -> None:
        shared_ids = [
            candidate.runner.id for candidate in candidates or [] if candidate.shared
        ]
        loads = await repo_call(self.repo, "load_snapshots", shared_ids, domain="runs") or {}
        platform_limit = await repo_call(
            self.repo, "platform_runner_run_limit", domain="runners"
        )
        platform_limit = int(platform_limit or 0)
        for candidate in rank_auto_assign_candidates(candidates, loads, platform_limit):
            bound = copy.deepcopy(run)
            bound.execution_context = candidate.bind(run.execution_context)
            workflow = getattr(bound, "workflow_snapshot", None)
            if workflow is not None:
                workflow.executor_defaults = dict(candidate.executor_defaults or {})
            admitted = await repo_call(
                self.repo,
                "try_admit_run_on_candidate",
                bound,
                candidate.bucket(),
                domain="runs",
            )
            if isinstance(admitted, tuple) and len(admitted) == 2:
                admitted, err = admitted
                if err is not None:
                    raise err if isinstance(err, BaseException) else RuntimeError(str(err))
            if admitted:
                return
        queued = copy.deepcopy(run)
        queued.events = [
            event
            for event in (getattr(queued, "events", None) or [])
            if getattr(event, "type", "") != "run.started"
        ]
        await repo_call(self.repo, "enqueue_project_auto_run", queued, domain="runs")

    SubmitAutoAssignRun = submit_auto_assign_run

    async def auto_assign_plan(
        self,
        run: Any,
        target: str,
        runner: Any,
    ) -> tuple[Any, bool]:
        from hhcortex.repo.run_auto_admission import AutoAssignPlan

        wf = getattr(run, "workflow_snapshot", None)
        ec = run.execution_context
        if wf is None or getattr(wf, "sandbox_snapshot", None) is None:
            return AutoAssignPlan(), False
        candidates: list[autoAssignCandidate] = []
        message = "已自动分配至" + domain_constants.PlatformRunnerName
        if runner is None:
            candidates = await self.platform_auto_candidates(getattr(ec, "project_id", ""), False)
        elif runner_default_selection_blocker(runner) == "" and bool(
            await repo_call(
                self.repo,
                "can_use_runner",
                runner,
                getattr(ec, "project_id", ""),
                int(getattr(ec, "responsible_user_id", 0) or 0),
                domain="runners",
            )
        ):
            candidates = [autoAssignCandidate(runner=runner, shared=True)]
            message = "已自动分配至执行机器 " + ((runner.name or "") or (runner.id or ""))
        repositories = run_repositories(run)
        sandbox_template = wf.sandbox_snapshot
        driver = getattr(getattr(sandbox_template, "profile", None), "driver", "") or ""
        for candidate in candidates:
            if candidate.bucket() != target:
                continue
            error = await self.plan_auto_assign_candidate(candidate, wf, ec, repositories)
            if error is None and self.candidate_supports_sandbox(candidate, driver):
                return (
                    AutoAssignPlan(
                        execution_context=candidate.bind(ec),
                        executor_defaults=dict(candidate.executor_defaults or {}),
                        event_message=message,
                    ),
                    True,
                )
        return AutoAssignPlan(), False

    AutoAssignPlan = auto_assign_plan

    async def check_auto_run_reachable(self, run: Any, now: Any) -> str:
        wf = getattr(run, "workflow_snapshot", None)
        ec = run.execution_context
        if wf is None or getattr(wf, "sandbox_snapshot", None) is None:
            return "自动分配缺少已选沙箱，请重新启动 LOOP"
        offline = False
        grace_start = ensure_utc(getattr(run, "queue_entered_at", None))
        driver = getattr(getattr(wf.sandbox_snapshot, "profile", None), "driver", "") or ""
        repositories = run_repositories(run)
        for candidate in await self.auto_assign_candidates(ec, True):
            error = await self.plan_auto_assign_candidate(candidate, wf, ec, repositories)
            if error is not None or not self.candidate_supports_sandbox(candidate, driver):
                continue
            if (
                (getattr(candidate.runner, "id", "") or "") == ""
                or candidate.runner.status == domain_constants.RunnerStatusOnline
            ):
                return ""
            offline = True
            since = runner_offline_since(candidate.runner)
            if since is not None and (grace_start is None or since > grace_start):
                grace_start = since
        if offline:
            now_utc = ensure_utc(now) or utcnow()
            if grace_start is None or (now_utc - grace_start) <= AUTO_ASSIGN_OFFLINE_GRACE:
                return ""
            return "兼容的项目执行机器已离线超过 2 分钟，请启动执行机器后重试"
        return "项目已无兼容的执行机器，请检查机器共享、沙箱和执行器凭据后重试"

    CheckAutoRunReachable = check_auto_run_reachable

    async def validate_auto_assign_binding(self, run: Any) -> None:
        ec = run.execution_context
        runner_id = getattr(ec, "execution_runner_id", "") or ""
        if runner_id == "":
            if getattr(ec, "execution_mode", "") == domain_constants.ExecutionModeCloud:
                return
            raise ValueError("LOOP 正在等待自动分配执行机器")
        runner = await repo_call(self.repo, "runner", runner_id, domain="runners")
        if isinstance(runner, tuple) and len(runner) == 2:
            runner, err = runner
            if err is not None:
                runner = None
        if runner is None or runner.status != domain_constants.RunnerStatusOnline:
            raise ValueError(f"无法重连原执行环境：执行机器 {runner_id} 暂不可用")
        if bool(getattr(run, "concurrency_exempt", False)):
            can_use = await repo_call(
                self.repo,
                "can_use_runner",
                runner,
                getattr(ec, "project_id", ""),
                int(getattr(ec, "responsible_user_id", 0) or 0),
                domain="runners",
            )
            if not can_use:
                from hhcortex.repo.runners import RunnerProjectDeniedError

                raise RunnerProjectDeniedError()
        elif int(getattr(runner, "owner_user_id", 0) or 0) != 0:
            raise ValueError(f"原执行机器 {runner_id} 已退出平台执行池")

    ValidateAutoAssignBinding = validate_auto_assign_binding

    def auto_assign_evaluator(self) -> Any:
        from hhcortex.repo.run_auto_admission import AutoAssignEvaluator

        return AutoAssignEvaluator(
            evaluate_auto_run=self.auto_assign_plan,
            check_auto_run_reachable=self.check_auto_run_reachable,
            on_auto_run_failed=getattr(self, "publish", None),
        )

    AutoAssignEvaluator = auto_assign_evaluator

    async def promote_queued_runs(self) -> None:
        try:
            promoted = (
                await repo_call(
                    self.repo,
                    "promote_queued_runs_with_auto",
                    self.auto_assign_evaluator(),
                    domain="runs",
                )
                or []
            )
        except Exception as exc:
            _log.warning("promote queued runs: %s", exc)
            return
        publish = getattr(self, "publish", None)
        if not callable(publish):
            return
        for run_id in promoted:
            try:
                await maybe_await(publish(run_id))
            except Exception as exc:
                _log.warning("publish queued run %s: %s", run_id, exc)

    PromoteQueuedRuns = promote_queued_runs


__all__ = [
    "AUTO_ASSIGN_OFFLINE_GRACE",
    "AutoAssignCandidate",
    "RunnerAutoAssignMixin",
    "autoAssignCandidate",
    "autoAssignOfflineGrace",
    "auto_assign_runner_capabilities",
    "rank_auto_assign_candidates",
    "runner_offline_since",
]