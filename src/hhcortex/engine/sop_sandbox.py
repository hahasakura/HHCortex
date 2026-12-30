"""SOP sandbox selection."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import (
    AssistantDefaults,
    RepositoryContext,
    Runner,
    SandboxProfile,
    TelemetryContext,
    WorkflowDefinition,
)
from hhcortex.domain.runner import (
    runner_supports_create_new_work_branch,
    runner_supports_existing_work_branch,
    runner_supports_git_plain_http,
    runner_supports_git_ssh,
    runner_supports_integrate,
    runner_supports_native_sandbox,
    runner_supports_project_credentials,
    runner_supports_reported_outputs,
)
from hhcortex.gofmt import go_quote
from hhcortex.repo.catalog import DEFAULT_SANDBOX_PROFILE_ID

from ._common import maybe_await

_EXECUTION_MODE_CLOUD = getattr(domain_constants, "ExecutionModeCloud", "cloud")
_SANDBOX_DRIVER_DOCKER = getattr(domain_constants, "SandboxDriverDocker", "docker")
_REPOSITORY_PROVIDER_SSH = getattr(domain_constants, "RepositoryProviderSSH", "ssh")
_REPOSITORY_PROVIDER_HTTP = getattr(domain_constants, "RepositoryProviderHTTP", "http")
_RUNNER_STATUS_ONLINE = getattr(domain_constants, "RunnerStatusOnline", "online")


@dataclass
class SOPSandboxCandidate:
    id: str = ""
    name: str = ""
    driver: str = ""
    toolchain: str = ""
    project: bool = False

    def to_wire(self) -> dict[str, Any]:
        data: dict[str, Any] = {"id": self.id, "name": self.name, "driver": self.driver}
        if self.toolchain:
            data["toolchain"] = self.toolchain
        if self.project:
            data["projectSandbox"] = True
        return data

    @classmethod
    def from_wire(cls, data: Any) -> SOPSandboxCandidate:
        if isinstance(data, cls):
            return data
        data = data or {}
        return cls(
            id=str(data.get("id", "") or ""),
            name=str(data.get("name", "") or ""),
            driver=str(data.get("driver", "") or ""),
            toolchain=str(data.get("toolchain", "") or ""),
            project=bool(data.get("projectSandbox", data.get("project", False))),
        )


@dataclass
class SOPSandboxSelection:
    execution: TelemetryContext = field(default_factory=TelemetryContext)
    executor: AssistantDefaults = field(default_factory=AssistantDefaults)
    project_name: str = ""
    project_description: str = ""
    workflow_name: str = ""
    workflow_description: str = ""
    task: str = ""
    repositories: list[str] = field(default_factory=list)
    script_languages: list[str] = field(default_factory=list)
    default_sandbox_id: str = ""
    workspace_sandbox_id: str = ""
    candidates: list[SOPSandboxCandidate] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "workflowName": self.workflow_name,
            "defaultSandboxId": self.default_sandbox_id,
            "candidates": [candidate.to_wire() for candidate in self.candidates],
        }
        if self.project_name:
            data["projectName"] = self.project_name
        if self.project_description:
            data["projectDescription"] = self.project_description
        if self.workflow_description:
            data["workflowDescription"] = self.workflow_description
        if self.task:
            data["task"] = self.task
        if self.repositories:
            data["repositories"] = list(self.repositories)
        if self.script_languages:
            data["scriptLanguages"] = list(self.script_languages)
        if self.workspace_sandbox_id:
            data["workspaceSandboxId"] = self.workspace_sandbox_id
        return data

    @classmethod
    def from_wire(cls, data: Any) -> SOPSandboxSelection:
        if isinstance(data, cls):
            return data
        data = data or {}
        return cls(
            project_name=str(data.get("projectName", "") or ""),
            project_description=str(data.get("projectDescription", "") or ""),
            workflow_name=str(data.get("workflowName", "") or ""),
            workflow_description=str(data.get("workflowDescription", "") or ""),
            task=str(data.get("task", "") or ""),
            repositories=list(data.get("repositories") or []),
            script_languages=list(data.get("scriptLanguages") or []),
            default_sandbox_id=str(data.get("defaultSandboxId", "") or ""),
            workspace_sandbox_id=str(data.get("workspaceSandboxId", "") or ""),
            candidates=[SOPSandboxCandidate.from_wire(item) for item in data.get("candidates") or []],
        )


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    for name in ("is_cancelled", "cancelled"):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                return bool(attr())
            except Exception:
                return False
        if attr is True:
            return True
    err_fn = getattr(ctx, "err", None)
    if callable(err_fn):
        try:
            return err_fn() is not None
        except Exception:
            return False
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    return False


def _ctx_error(ctx: Any) -> BaseException:
    err_fn = getattr(ctx, "err", None)
    if callable(err_fn):
        try:
            err = err_fn()
            if isinstance(err, BaseException):
                return err
            if err is not None:
                return RuntimeError(str(err))
        except Exception:
            pass
    return RuntimeError("context canceled")


def _runtime_native_sandbox_available(driver: str) -> bool:
    try:
        from hhcortex.runtime import sandbox_process

        fn = getattr(sandbox_process, "NativeSandboxAvailable", None)
        if callable(fn):
            return bool(fn(driver))
    except Exception:
        pass
    return False


def _runtime_docker_ready() -> bool:
    try:
        from hhcortex.runtime import browser

        fn = getattr(browser, "docker_available", None)
        if callable(fn):
            return bool(fn())
    except Exception:
        pass
    return False


def _runner_repository_capability_error(runner: Runner, repositories: list[RepositoryContext]) -> str | None:
    for repository in repositories or []:
        if repository.provider == _REPOSITORY_PROVIDER_SSH and not runner_supports_git_ssh(runner):
            return "runner does not support Git SSH repositories"
        if repository.provider == _REPOSITORY_PROVIDER_HTTP and not runner_supports_git_plain_http(runner):
            return "runner does not support plain HTTP Git repositories"
        if repository.create_new_work_branch:
            if not runner_supports_create_new_work_branch(runner):
                return "runner does not support creating a named work branch"
            continue
        if not repository.require_existing_work_branch:
            continue
        if not runner_supports_existing_work_branch(runner):
            return "runner does not support continuing an existing work branch"
    return None


def sop_native_runner_supports(
    runner: Runner,
    driver: str,
    wf: WorkflowDefinition,
    repositories: list[RepositoryContext],
) -> bool:
    return (
        runner_supports_native_sandbox(runner, driver)
        and (len(wf.project_credential_ids or []) == 0 or runner_supports_project_credentials(runner))
        and _runner_repository_capability_error(runner, repositories) is None
    )


def _pool_runner_capable(runner: Runner, label: str) -> bool:
    if (
        runner.owner_user_id != 0
        or not runner_supports_reported_outputs(runner)
        or not runner_supports_integrate(runner)
    ):
        return False
    return any((item or "").strip() == label for item in runner.labels or [])


def _pool_runner_eligible(runner: Runner, label: str) -> bool:
    return runner.status == _RUNNER_STATUS_ONLINE and _pool_runner_capable(runner, label)


def _eligible_pool_runners_from_repo(store: Any, label: str) -> list[Runner]:
    runners_attr = getattr(store, "runners", None)
    fn = getattr(runners_attr, "runners", None)
    if callable(fn):
        try:
            result = fn()
        except Exception:
            result = None
        if inspect.isawaitable(result):
            result.close()
            return []
        if result is not None:
            return [runner for runner in result if _pool_runner_eligible(runner, label)]
    return []


class SopSandboxMixin:
    async def select_sop_sandbox(
        self,
        ctx: Any,
        wf: WorkflowDefinition,
        ec: TelemetryContext,
        repositories: list[RepositoryContext],
        input_text: str,
        workspace_sandbox_id: str,
        preflight: bool,
    ) -> tuple[SandboxProfile, str]:
        runner = None
        if (ec.execution_runner_id or "") != "":
            runner = await self.repo.runners.runner(ec.execution_runner_id)

        def native_for_runner(driver: str) -> bool:
            if runner is None:
                return False
            return runner_supports_native_sandbox(runner, driver)

        native_available: Callable[[str], bool] = native_for_runner
        docker_available = True
        pool_label = ""
        if (
            ec.execution_pool == _EXECUTION_MODE_CLOUD
            and not ec.execution_pinned
            and (ec.parent_run_id or "") == ""
        ):
            pool_label = await self._safe_cloud_pool_label()
        if pool_label != "":
            runners = await self._safe_eligible_pool_runners(pool_label)

            def native_for_pool(driver: str) -> bool:
                return any(
                    sop_native_runner_supports(candidate, driver, wf, repositories)
                    for candidate in runners
                )

            native_available = native_for_pool
        elif (ec.execution_runner_id or "") == "" and ec.execution_pool != _EXECUTION_MODE_CLOUD and self._executes_sync():
            native_available = _runtime_native_sandbox_available
            docker_available = _runtime_docker_ready()

        def supported(profile: SandboxProfile) -> bool:
            if profile.driver == _SANDBOX_DRIVER_DOCKER:
                if not (docker_available and not profile.privileged):
                    return False
                try:
                    from hhcortex.runtime.container_command import (
                        container_backend,
                        require_container_sandbox,
                    )
                    from hhcortex.runtime.sandbox_manager import kubernetes_profile_problem

                    if container_backend() == "kubernetes" and require_container_sandbox():
                        return kubernetes_profile_problem(profile) == ""
                except Exception:
                    pass
                return True
            return native_available(profile.driver)

        async def bind(profile: SandboxProfile) -> bool:
            if pool_label == "" or profile.driver == _SANDBOX_DRIVER_DOCKER:
                return True

            def compatible(candidate: Runner) -> bool:
                return sop_native_runner_supports(candidate, profile.driver, wf, repositories)

            target = None
            if (ec.execution_runner_id or "") != "":
                target = await self.repo.runners.runner(ec.execution_runner_id)
            if (
                target is None
                or not await self._safe_pool_runner_eligible(target, pool_label)
                or not compatible(target)
            ):
                picked, ok = await self._safe_pick_pool_runner(pool_label, compatible)
                if not ok:
                    return False
                target = picked
                ec.execution_runner_id = target.id
            return True

        return await self.select_sop_sandbox_for_targets(
            ctx,
            wf,
            ec,
            repositories,
            input_text,
            workspace_sandbox_id,
            supported,
            bind,
            preflight,
        )

    async def _safe_cloud_pool_label(self) -> str:
        fn = getattr(self, "cloud_pool_label", None)
        if fn is None:
            fn = getattr(self, "cloudPoolLabel", None)
        if callable(fn):
            try:
                value = await maybe_await(fn())
                return str(value or "")
            except Exception:
                return ""
        pool = getattr(self, "cloud_pool", None)
        if pool is None:
            return ""
        if isinstance(pool, dict):
            return str(pool.get("label", "") or "")
        return str(getattr(pool, "label", "") or "")

    async def _safe_eligible_pool_runners(self, label: str) -> list[Runner]:
        fn = getattr(self, "eligible_pool_runners", None)
        if fn is None:
            fn = getattr(self, "eligiblePoolRunners", None)
        if callable(fn):
            try:
                result = await maybe_await(fn(label))
                return list(result or [])
            except Exception:
                pass
        runners_attr = getattr(self.repo, "runners", None)
        list_fn = getattr(runners_attr, "runners", None)
        if callable(list_fn):
            try:
                runners = await maybe_await(list_fn())
                return [runner for runner in runners or [] if _pool_runner_eligible(runner, label)]
            except Exception:
                return []
        return []

    async def _safe_pool_runner_eligible(self, runner: Runner, label: str) -> bool:
        fn = getattr(self, "pool_runner_eligible", None)
        if fn is None:
            fn = getattr(self, "poolRunnerEligible", None)
        if callable(fn):
            try:
                return bool(await maybe_await(fn(runner, label)))
            except Exception:
                pass
        return _pool_runner_eligible(runner, label)

    async def _safe_pick_pool_runner(
        self, label: str, compatible: Callable[[Runner], bool]
    ) -> tuple[Runner | None, bool]:
        fn = getattr(self, "pick_pool_runner", None)
        if fn is None:
            fn = getattr(self, "pickPoolRunner", None)
        if callable(fn):
            try:
                result = fn(label, compatible)
                if inspect.isawaitable(result):
                    result = await result
                if isinstance(result, tuple) and len(result) == 2:
                    picked, ok = result
                    return (picked, bool(ok)) if ok else (None, False)
                if result is not None:
                    return result, True
            except Exception:
                pass
        runners = await self._safe_eligible_pool_runners(label)
        for runner in runners:
            if compatible(runner):
                return runner, True
        return None, False

    def _executes_sync(self) -> bool:
        fn = getattr(self, "executes", None)
        if callable(fn):
            try:
                result = fn()
                if inspect.isawaitable(result):
                    result.close()
                    return False
                return bool(result)
            except Exception:
                return False
        return bool(getattr(self, "execute_runs", False)) and not bool(getattr(self, "draining", False))

    async def select_sop_sandbox_for_targets(
        self,
        ctx: Any,
        wf: WorkflowDefinition,
        ec: TelemetryContext,
        repositories: list[RepositoryContext],
        input_text: str,
        workspace_sandbox_id: str,
        supported: Callable[[SandboxProfile], Any],
        bind: Callable[[SandboxProfile], Any] | None,
        preflight: bool,
    ) -> tuple[SandboxProfile, str]:
        preferred = await self.repository_sandbox_preference(ec.project_id, repositories)
        if preferred != "":
            profile: SandboxProfile | None = None
            try:
                from ._common import repo_call

                profile = await repo_call(
                    self.repo, "conversation_sandbox", ec.project_id, preferred, domain="catalog"
                )
            except Exception:
                profile = None
            if (
                profile is None
                or profile.privileged
                or not await maybe_await(supported(profile))
                or (bind is not None and not await maybe_await(bind(profile)))
            ):
                raise ValueError(
                    f"当前执行机器或项目无法使用仓库首选沙箱 {go_quote(preferred)}，"
                    "请更新仓库配置或在 LOOP 中明确指定沙箱"
                )
            return profile, "使用仓库首选沙箱 " + profile.id
        choices: list[SandboxProfile] = []
        try:
            from ._common import repo_call

            raw_choices = await repo_call(
                self.repo, "conversation_sandboxes", ec.project_id, domain="catalog"
            )
        except Exception as exc:
            raise ValueError("当前项目和执行机器没有可用的 LOOP 沙箱") from exc
        for profile in raw_choices or []:
            if await maybe_await(supported(profile)):
                choices.append(profile)
        if not choices:
            raise ValueError("当前项目和执行机器没有可用的 LOOP 沙箱")

        def rank(profile: SandboxProfile) -> int:
            if profile.id == workspace_sandbox_id:
                return 0
            if profile.id == DEFAULT_SANDBOX_PROFILE_ID:
                return 1
            if profile.project_id == ec.project_id:
                return 2
            return 3

        choices.sort(key=lambda profile: (rank(profile), profile.id))
        selected = ""
        callback = self._sop_sandbox_callback()
        if not preflight and len(choices) > 1 and callback is not None:
            request = await self.sop_sandbox_selection(
                wf, ec, repositories, input_text, choices, workspace_sandbox_id
            )
            try:
                selected = await asyncio.wait_for(
                    self._call_sandbox_selector(callback, ctx, request), timeout=15.0
                )
            except TimeoutError:
                selected = ""
            except Exception:
                selected = ""
            selected = (selected or "").strip()
        if _ctx_cancelled(ctx):
            raise _ctx_error(ctx)
        if selected != "":
            for index, choice in enumerate(choices):
                if choice.id == selected:
                    choices.insert(0, choices.pop(index))
                    break
        for choice in choices:
            try:
                from ._common import repo_call

                profile = await repo_call(
                    self.repo, "conversation_sandbox", ec.project_id, choice.id, domain="catalog"
                )
            except Exception:
                continue
            if profile is None or not await maybe_await(supported(profile)):
                continue
            if bind is not None and not await maybe_await(bind(profile)):
                continue
            source = "自动选择使用默认沙箱"
            if profile.id == selected:
                source = "Agent 选择沙箱"
            elif profile.id == workspace_sandbox_id:
                source = "自动选择沿用工作区沙箱"
            elif len(choices) == 1:
                source = "自动选择使用唯一可用的沙箱"
            return profile, source + " " + profile.id
        raise ValueError("当前项目和执行机器没有可用的 LOOP 沙箱")

    def _sop_sandbox_callback(self) -> Any:
        callback = getattr(self, "SelectSOPSandbox", None)
        if callback is not None:
            return callback
        candidate = getattr(self, "select_sop_sandbox", None)
        if candidate is None:
            return None
        own = getattr(type(self), "select_sop_sandbox", None)
        if getattr(candidate, "__func__", None) is own:
            return None
        return candidate

    async def _call_sandbox_selector(self, callback: Any, ctx: Any, request: SOPSandboxSelection) -> str:
        try:
            sig = inspect.signature(callback)
            params = [
                p
                for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            if len(params) >= 2:
                result = callback(ctx, request)
            elif len(params) == 1:
                result = callback(request)
            else:
                result = callback()
        except (TypeError, ValueError):
            result = callback(ctx, request)
        return await maybe_await(result)

    async def repository_sandbox_preference(
        self, project_id: str, repositories: list[RepositoryContext]
    ) -> str:
        preferred = ""
        for rc in repositories or []:
            definition = None
            try:
                definition = await self.repo.catalog.repository(rc.repository_id)
            except Exception:
                definition = None
            if (
                definition is None
                or definition.project_id != project_id
                or (definition.preferred_sandbox_id or "") == ""
            ):
                continue
            if preferred != "" and preferred != definition.preferred_sandbox_id:
                raise ValueError(
                    "所选仓库的首选沙箱不同。多仓库 LOOP 共用一个沙箱，"
                    "请在 LOOP 中明确指定沙箱，或统一仓库的首选沙箱"
                )
            preferred = definition.preferred_sandbox_id
        return preferred

    async def sop_sandbox_selection(
        self,
        wf: WorkflowDefinition,
        ec: TelemetryContext,
        repositories: list[RepositoryContext],
        input_text: str,
        choices: list[SandboxProfile],
        workspace_sandbox_id: str,
    ) -> SOPSandboxSelection:
        project = None
        try:
            project = await self.repo.projects.project(ec.project_id)
        except Exception:
            project = None
        task = input_text
        issue = None
        try:
            issue = await self.repo.issues.issue(ec.issue_id)
        except Exception:
            issue = None
        if (
            issue is not None
            and issue.project_id == ec.project_id
            and (ec.parent_run_id or "") == ""
        ):
            summary = getattr(getattr(issue, "clarification", None), "summary", "") or ""
            task = "\n\n".join([issue.title or "", issue.description or "", summary])
        executor = (await self.sop_executor_access(ec)).defaults()
        request = SOPSandboxSelection(
            execution=ec,
            executor=executor,
            project_name=(project.name if project is not None else ""),
            project_description=(project.description if project is not None else ""),
            workflow_name=wf.name or "",
            workflow_description=wf.description or "",
            task=task,
            default_sandbox_id=choices[0].id if choices else "",
        )
        for profile in choices:
            request.candidates.append(
                SOPSandboxCandidate(
                    id=profile.id,
                    name=profile.name,
                    driver=profile.driver,
                    toolchain=profile.toolchain,
                    project=ec.project_id != "" and profile.project_id == ec.project_id,
                )
            )
            if profile.id == workspace_sandbox_id:
                request.workspace_sandbox_id = workspace_sandbox_id
        for repository in repositories or []:
            request.repositories.append(repository.name or repository.repository_id)
        if len(repositories or []) == 0 and project is not None and project.default_repository_id != "":
            repository = None
            try:
                repository = await self.repo.catalog.repository(project.default_repository_id)
            except Exception:
                repository = None
            if repository is not None and repository.project_id == ec.project_id:
                request.repositories = [repository.name or repository.id]
        for node in wf.nodes or []:
            language = node.script_language or ""
            if language != "" and language not in request.script_languages:
                request.script_languages.append(language)
        return request


selectSOPSandbox = SopSandboxMixin.select_sop_sandbox
selectSOPSandboxForTargets = SopSandboxMixin.select_sop_sandbox_for_targets
repositorySandboxPreference = SopSandboxMixin.repository_sandbox_preference
sopSandboxSelection = SopSandboxMixin.sop_sandbox_selection
sopNativeRunnerSupports = sop_native_runner_supports
SOPSandboxCandidateModel = dataclasses.replace

__all__ = [
    "SOPSandboxCandidate",
    "SOPSandboxSelection",
    "SopSandboxMixin",
    "repositorySandboxPreference",
    "selectSOPSandbox",
    "selectSOPSandboxForTargets",
    "sopNativeRunnerSupports",
    "sopSandboxSelection",
    "sop_native_runner_supports",
]
