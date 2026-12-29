"""SOP executor requirement planning and credential access."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import (
    AgentDefinition,
    AssistantDefaults,
    Runner,
    TelemetryContext,
    User,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.runner import (
    runner_runtime_auth_mode_for_user,
    runner_supports_code_buddy_base_url,
    runner_supports_provider,
    supports_runner_login,
)
from hhcortex.domain.user import ExecutorEffortLevels, user_has_executor_credential
from hhcortex.domain.workflow import localized_template_role
from hhcortex.repo.catalog import (
    built_in_executor,
    built_in_executor_for_kind,
    built_in_executors,
)

from ._common import maybe_await
from .assets import workflow_agent

ERR_SOP_EXECUTOR_UNCONFIGURED = "请在个人配置中添加当前执行环境可用的执行器，再重试此节点"

_EXECUTION_POOL_PROJECT_AUTO = getattr(domain_constants, "ExecutionPoolProjectAuto", "project-auto")
_RUNTIME_AUTH_PERSONAL = getattr(domain_constants, "RuntimeAuthPersonal", "personal")
_RUNTIME_AUTH_LOCAL = getattr(domain_constants, "RuntimeAuthLocal", "local")
_BASELINE_ALIGN_WORKFLOW_ID = getattr(
    domain_constants, "BaselineAlignWorkflowID", "scheduled-baseline-align"
)
_BASELINE_ALIGN_AGENT_ID = getattr(domain_constants, "BaselineAlignAgentID", "baseline-align-resolver")


class SOPExecutorUnconfiguredError(ValueError):
    """Error raised when an SOP executor is not configured."""


@dataclass
class SOPExecutorRequirement:
    kind: str = ""
    name: str = ""
    configured: bool = False
    credential_source: str = ""

    def to_wire(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "configured": bool(self.configured),
        }
        if self.kind:
            data["kind"] = self.kind
        if self.credential_source:
            data["credentialSource"] = self.credential_source
        return data

    @classmethod
    def from_wire(cls, data: Any) -> SOPExecutorRequirement:
        if isinstance(data, cls):
            return data
        data = data or {}
        return cls(
            kind=str(data.get("kind", "") or ""),
            name=str(data.get("name", "") or ""),
            configured=bool(data.get("configured", False)),
            credential_source=str(data.get("credentialSource", data.get("credential_source", "")) or ""),
        )


SOPExecutorRequirementModel = SOPExecutorRequirement


@dataclass
class SopExecutorAccess:
    user: User | None = None
    runner: Runner | None = None
    uses_runner: bool = False
    execution: TelemetryContext = None  # type: ignore[assignment]
    shared_code_buddy: bool = False

    def __post_init__(self) -> None:
        if self.execution is None:
            self.execution = TelemetryContext()

    def runner_login(self, kind: str) -> bool:
        if not (self.uses_runner and supports_runner_login(kind)):
            return False
        if self.runner is None:
            return False
        return sop_runner_auth_mode(self.execution, self.runner, kind) == _RUNTIME_AUTH_LOCAL

    def configured(self, kind: str) -> bool:
        if self.uses_runner:
            if self.runner is None or not runner_supports_provider(self.runner, kind):
                return False
            user = self.user
            if (
                kind == "codebuddy"
                and user is not None
                and (user.code_buddy_base_url or "").strip() != ""
                and not runner_supports_code_buddy_base_url(self.runner)
            ):
                return False
        return self.has_credential(kind)

    def has_credential(self, kind: str) -> bool:
        return self.credential_source(kind) != ""

    def credential_source(self, kind: str) -> str:
        if (
            self.runner is not None
            and runner_supports_provider(self.runner, kind)
            and self.runner_login(kind)
        ):
            return "runner_login"
        if self.user is not None and user_has_executor_credential(self.user, kind):
            return "personal"
        if kind == "codebuddy" and self.shared_code_buddy:
            return "platform_shared"
        return ""

    def defaults(self) -> AssistantDefaults:
        user = self.user
        preferred = user.assistant_defaults if user is not None else AssistantDefaults()
        preferred_ex = built_in_executor_for_kind(preferred.executor)
        if (
            preferred_ex is not None
            and user is not None
            and user_has_executor_credential(user, preferred_ex.kind)
            and self.configured(preferred_ex.kind)
        ):
            return self.defaults_for(preferred_ex, preferred.model, preferred.effort)
        executors = built_in_executors()
        for ex in executors:
            if (
                user is not None
                and user_has_executor_credential(user, ex.kind)
                and self.configured(ex.kind)
            ):
                return self.defaults_for(ex, "", "")
        for ex in executors:
            if self.runner_login(ex.kind) and self.configured(ex.kind):
                return self.defaults_for(ex, "", "")
        if self.configured("codebuddy"):
            return AssistantDefaults(executor="codebuddy")
        return AssistantDefaults()

    def defaults_for(self, ex: Any, model: str, effort: str) -> AssistantDefaults:
        if ex.kind in ("codex", "claude-code") and self.runner_login(ex.kind):
            return self.runner_login_defaults(ex)
        model = (model or "").strip()
        if model == "" and self.user is not None and user_has_executor_credential(self.user, ex.kind):
            model = self.first_saved_model(ex.kind)
        return AssistantDefaults(executor=ex.id, model=model, effort=effort)

    def runner_login_defaults(self, ex: Any) -> AssistantDefaults:
        defaults = AssistantDefaults(executor=ex.id)
        if self.runner is None:
            return defaults
        login_models = self.runner.login_models or {}
        for model in login_models.get(ex.kind) or []:
            model_id = getattr(model, "id", "") or ""
            if (
                model_id == ""
                or model_id == "default"
                or model_id == ex.kind + ":default"
                or model_id.startswith("-")
            ):
                continue
            defaults.model = model_id
            levels = getattr(model, "reasoning_efforts", None)
            if levels is None:
                levels = getattr(model, "discovered_reasoning_efforts", None)
            if levels is not None:
                allowed = ExecutorEffortLevels.get(ex.kind, [])
                for level in levels:
                    if level in allowed:
                        defaults.effort = level
                        break
            break
        return defaults

    def first_saved_model(self, kind: str) -> str:
        user = self.user
        if user is None:
            return ""
        if kind == "codebuddy":
            models = user.code_buddy_models
        elif kind == "codex":
            models = user.codex_models
        elif kind == "claude-code":
            models = user.claude_code_models
        else:
            credential = (user.agent_cli_credentials or {}).get(kind)
            models = getattr(credential, "models", None) if credential is not None else []
        if models:
            return getattr(models[0], "id", "") or ""
        return ""


def sop_runner_auth_mode(ec: TelemetryContext, runner: Runner, provider: str) -> str:
    if ec.execution_pool == _EXECUTION_POOL_PROJECT_AUTO and runner.owner_user_id == 0:
        return _RUNTIME_AUTH_PERSONAL
    if (
        ec.execution_pinned
        and ec.workspace_run_id != ""
        and runner.owner_user_id == 0
        and ec.responsible_user_id > 0
    ):
        return _RUNTIME_AUTH_PERSONAL
    return runner_runtime_auth_mode_for_user(runner, provider, ec.responsible_user_id)


async def new_sop_executor_access(store: Any, ec: TelemetryContext) -> SopExecutorAccess:
    user = None
    runner = None
    if store is not None:
        users = getattr(store, "users", None)
        if users is not None and getattr(ec, "responsible_user_id", 0):
            user = await maybe_await(users.user(ec.responsible_user_id))
        elif users is not None:
            user = await maybe_await(users.user(0))
        runners = getattr(store, "runners", None)
        if runners is not None and (ec.execution_runner_id or "") != "":
            runner = await maybe_await(runners.runner(ec.execution_runner_id))
    user_id = user.id if user is not None else 0
    shared = False
    try:
        from .codebuddy_auth import resolve_code_buddy_credential_async

        credential = await resolve_code_buddy_credential_async(store, user_id)
        shared = bool(getattr(credential, "sponsored", False))
    except Exception:
        shared = False
    return SopExecutorAccess(
        user=user,
        runner=runner,
        uses_runner=(ec.execution_runner_id or "") != "",
        execution=ec,
        shared_code_buddy=shared,
    )


newSOPExecutorAccess = new_sop_executor_access


async def executor_credentials(store: Any, user_id: int, project_id: str):
    """Return a predicate reporting which CLIs have a credential for userID/projectID."""
    runner_id = ""
    try:
        runners = getattr(store, "runners", None)
        resolve = getattr(runners, "resolve_runner_defaults", None)
        if resolve is not None:
            resolved = await maybe_await(resolve(user_id, project_id))
            runner_id = getattr(getattr(resolved, "runner", None), "id", "") or ""
    except Exception:
        runner_id = ""
    ec = TelemetryContext(
        responsible_user_id=user_id,
        project_id=project_id,
        execution_runner_id=runner_id,
    )
    access = await new_sop_executor_access(store, ec)
    return access.has_credential


async def runner_executor_access(store: Any, user_id: int, project_id: str, runner_id: str):
    ec = TelemetryContext(
        responsible_user_id=user_id,
        project_id=project_id,
        execution_runner_id=runner_id,
    )
    access = await new_sop_executor_access(store, ec)
    return access.configured


async def template_sop_role_ids(store: Any, wf: WorkflowDefinition) -> dict[str, bool] | None:
    source = wf.id
    if not wf.generic:
        source = ""
        for tag in wf.tags or []:
            if (tag or "").startswith("generic-source:"):
                source = tag[len("generic-source:") :]
                break
    template = None
    if store is not None:
        catalog = getattr(store, "catalog", None)
        lookup = getattr(catalog, "generic_template_by_workflow", None)
        if lookup is not None and source != "":
            try:
                template = await maybe_await(lookup(source))
            except Exception:
                template = None
    if template is None:
        return None
    ids: dict[str, bool] = {}
    for role in template.agents or []:
        ids[role.id] = True
        if not wf.generic:
            ids[role.id + "-" + (wf.project_id or "")] = True
    return ids


templateSOPRoleIDs = template_sop_role_ids


def follows_sop_executor_default(node: WorkflowNode, role: AgentDefinition) -> bool:
    return (
        node.type == "agent"
        and (node.executor_id or "") == ""
        and (role.executor_id == "" or role.executor_id == "codebuddy")
        and (role.model or "").strip() == ""
        and (role.effort or "").strip() == ""
    )


followsSOPExecutorDefault = follows_sop_executor_default


def uses_sop_executor_default(
    role_ids: dict[str, bool] | None,
    wf: WorkflowDefinition,
    node: WorkflowNode,
    role: AgentDefinition,
) -> bool:
    ids = role_ids or {}
    legacy_template = bool(ids.get(role.id)) and role.project_id == wf.project_id
    baseline_resolver = wf.id == _BASELINE_ALIGN_WORKFLOW_ID and role.id == _BASELINE_ALIGN_AGENT_ID
    return (role.executor_id == "" or legacy_template or baseline_resolver) and follows_sop_executor_default(
        node, role
    )


usesSOPExecutorDefault = uses_sop_executor_default


def _set_step_executor(step: Any, role_name: str, requirement: SOPExecutorRequirement) -> None:
    if isinstance(step, dict):
        step["role"] = role_name
        step["executor"] = requirement
        return
    if hasattr(step, "role"):
        try:
            step.role = role_name
        except Exception:
            pass
    if hasattr(step, "executor"):
        try:
            step.executor = requirement
        except Exception:
            pass


class SopExecutorsMixin:
    async def sop_executor_access(self, ec: TelemetryContext) -> SopExecutorAccess:
        return await new_sop_executor_access(self.repo, ec)

    async def executor_credentials(self, user_id: int, project_id: str):
        ec = TelemetryContext(responsible_user_id=user_id, project_id=project_id)
        runner_id = ""
        try:
            resolved = await self.repo.runners.resolve_runner_defaults(user_id, project_id)
            runner_id = getattr(getattr(resolved, "runner", None), "id", "") or ""
        except Exception:
            runner_id = ""
        ec.execution_runner_id = runner_id
        access = await new_sop_executor_access(self.repo, ec)
        if runner_id != "":
            return access.has_credential
        pool = getattr(self, "cloud_pool", None)
        if pool is None or not _cloud_pool_serves(pool, project_id):
            return access.has_credential
        label = getattr(pool, "label", "") or ""
        candidates = [access]
        eligible = getattr(self, "eligible_pool_runners", None)
        runners: list[Any] = []
        if callable(eligible):
            try:
                resolved = eligible(label)
                runners = list(await maybe_await(resolved) or [])
            except Exception:
                runners = []
        for runner in runners:
            on_runner = SopExecutorAccess(
                user=access.user,
                runner=runner,
                uses_runner=True,
                execution=TelemetryContext(
                    **{
                        **ec.__dict__,
                        "execution_runner_id": runner.id,
                        "execution_pool": getattr(domain_constants, "ExecutionModeCloud", "cloud"),
                    }
                ),
                shared_code_buddy=access.shared_code_buddy,
            )
            candidates.append(on_runner)

        def check(kind: str) -> bool:
            return any(candidate.has_credential(kind) for candidate in candidates)

        return check

    async def plan_sop_executors(
        self, wf: WorkflowDefinition, ec: TelemetryContext, preflight: bool
    ) -> tuple[dict[str, AssistantDefaults], list[SOPExecutorRequirement]]:
        return await self.plan_sop_executor_steps(wf, ec, preflight, None)

    async def plan_sop_executor_steps(
        self,
        wf: WorkflowDefinition,
        ec: TelemetryContext,
        preflight: bool,
        steps: list[Any] | None,
        *languages: str,
    ) -> tuple[dict[str, AssistantDefaults], list[SOPExecutorRequirement]]:
        lang = languages[0] if languages else ""
        role_ids = await template_sop_role_ids(self.repo, wf)
        access = await self.sop_executor_access(ec)
        defaults = access.defaults()
        preferred = access.user.assistant_defaults if access.user is not None else AssistantDefaults()
        selected: dict[str, AssistantDefaults] = {}
        requirements: list[SOPExecutorRequirement] = []
        seen: dict[str, bool] = {}
        from .node_execute import resolve_node_executor

        for index, node in enumerate(wf.nodes or []):
            if node.type != "agent":
                continue
            role = await workflow_agent(self.repo, wf, node.agent_id)
            if role is None:
                if not preflight:
                    continue
                raise ValueError(f'agent "{node.agent_id}" not found')
            ex: Any = None
            matches_preferred_executor = (
                role.executor_id == defaults.executor
                and role.executor_id == preferred.executor
                and (preferred.model or "").strip() != ""
            )
            if uses_sop_executor_default(role_ids, wf, node, role) or (
                matches_preferred_executor and follows_sop_executor_default(node, role)
            ):
                selected[node.id] = defaults
                if defaults.executor != "":
                    ex = built_in_executor(defaults.executor)
            elif preflight:
                ex = await resolve_node_executor(self.repo, node, role)
            if preflight:
                ex_kind = getattr(ex, "kind", "") or ""
                ex_name = getattr(ex, "name", "") or ""
                requirement = SOPExecutorRequirement(
                    kind=ex_kind,
                    name=ex_name,
                    configured=ex_kind != "" and access.configured(ex_kind),
                )
                if steps is not None:
                    if requirement.configured:
                        requirement.credential_source = access.credential_source(ex_kind)
                    role_name = role.name
                    if lang == "en" and (
                        wf.generic
                        or wf.id == _BASELINE_ALIGN_WORKFLOW_ID
                        or bool((role_ids or {}).get(role.id))
                    ):
                        role_name = localized_template_role(role, lang).name
                    if index < len(steps):
                        _set_step_executor(steps[index], role_name, requirement)
                if not seen.get(ex_kind):
                    seen[ex_kind] = True
                    requirements.append(requirement)
        return selected, requirements

    async def sop_executor_requirements(
        self, wf: WorkflowDefinition, user_id: int, project_id: str
    ) -> list[SOPExecutorRequirement]:
        from hhcortex.domain.preview_build import attach_preview_build

        from .align import configure_baseline_align_cli

        wf, err = configure_baseline_align_cli(wf)
        if err is not None:
            raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        wf = attach_preview_build(wf)
        ec = TelemetryContext(responsible_user_id=user_id, project_id=project_id)
        if await self._select_sop_execution_target(ec):
            candidates = await self._auto_assign_candidates(ec)
            best: list[SOPExecutorRequirement] | None = None
            fewest_missing = 0
            for candidate in candidates:
                candidate_ec = _bind_candidate(candidate, ec)
                _selected, requirements = await self.plan_sop_executors(wf, candidate_ec, True)
                missing = sum(1 for req in requirements if not req.configured)
                if missing == 0:
                    return requirements
                if best is None or missing < fewest_missing:
                    best = requirements
                    fewest_missing = missing
            if best is not None:
                return best
        _selected, requirements = await self.plan_sop_executors(wf, ec, True)
        return requirements

    async def _select_sop_execution_target(self, ec: TelemetryContext) -> bool:
        fn = getattr(self, "select_sop_execution_target", None)
        if fn is None:
            fn = getattr(self, "SelectSOPExecutionTarget", None)
        if fn is None:
            return False
        try:
            result = await maybe_await(fn(ec, True))
        except Exception:
            return False
        if isinstance(result, tuple):
            return bool(result[0]) if result else False
        return bool(result)

    async def _auto_assign_candidates(self, ec: TelemetryContext) -> list[Any]:
        fn = getattr(self, "auto_assign_candidates", None)
        if fn is None:
            fn = getattr(self, "AutoAssignCandidates", None)
        if fn is None:
            return []
        try:
            result = await maybe_await(fn(ec, False))
        except Exception:
            return []
        return list(result or [])

    async def resolve_deferred_sop_executor(
        self, run: Any, node: WorkflowNode
    ) -> Any:
        defaults_map = getattr(run.workflow_snapshot, "executor_defaults", None) or {}
        defaults = defaults_map.get(node.id)
        pending = defaults is not None
        if not pending or (defaults.executor or "") != "":
            return run
        role = await workflow_agent(self.repo, run.workflow_snapshot, node.agent_id)
        if role is None or not follows_sop_executor_default(node, role):
            return run
        selected = (await self.sop_executor_access(run.execution_context)).defaults()
        if selected.executor == "":
            raise SOPExecutorUnconfiguredError(ERR_SOP_EXECUTOR_UNCONFIGURED)

        def mutate(current: Any) -> None:
            choices = getattr(current.workflow_snapshot, "executor_defaults", None) or {}
            for node_id, choice in list(choices.items()):
                if (choice.executor or "") == "":
                    choices[node_id] = selected

        update_fn = getattr(self, "update_run_err", None)
        if update_fn is not None:
            err = await maybe_await(update_fn(run.id, mutate))
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        refreshed = None
        state_fn = getattr(self.repo.runs, "run_state", None) if self.repo is not None else None
        if state_fn is not None:
            refreshed = await maybe_await(state_fn(run.id))
        return refreshed if refreshed is not None else run


SopExecutorAccessModel = SopExecutorAccess


def _bind_candidate(candidate: Any, ec: TelemetryContext) -> TelemetryContext:
    bind = getattr(candidate, "bind", None)
    if callable(bind):
        try:
            bound = bind(ec)
            if bound is not None:
                return bound
        except Exception:
            return ec
    return ec


def _cloud_pool_serves(pool: Any, project_id: str) -> bool:
    serves = getattr(pool, "serves", None)
    if callable(serves):
        try:
            return bool(serves(project_id))
        except Exception:
            return False
    if isinstance(pool, dict):
        projects = pool.get("projects") or pool.get("project_ids") or []
        return project_id in projects
    return False


async def workflow_node_executor(
    store: Any, wf: WorkflowDefinition, node: WorkflowNode, role: AgentDefinition
) -> Any:
    defaults_map = getattr(wf, "executor_defaults", None) or {}
    defaults = defaults_map.get(node.id)
    if defaults is not None and follows_sop_executor_default(node, role):
        if (defaults.executor or "") == "":
            raise SOPExecutorUnconfiguredError(ERR_SOP_EXECUTOR_UNCONFIGURED)
        import copy

        role = copy.copy(role)
        role.executor_id = defaults.executor
        role.model = defaults.model
        role.effort = defaults.effort
    from .node_execute import resolve_node_executor

    return await resolve_node_executor(store, node, role)


workflowNodeExecutor = workflow_node_executor
errSOPExecutorUnconfigured = SOPExecutorUnconfiguredError(ERR_SOP_EXECUTOR_UNCONFIGURED)


def _role_iter(values: Iterable[Any] | None) -> Iterable[Any]:
    return values or []


__all__ = [
    "ERR_SOP_EXECUTOR_UNCONFIGURED",
    "SOPExecutorRequirement",
    "SOPExecutorUnconfiguredError",
    "SopExecutorAccess",
    "SopExecutorsMixin",
    "errSOPExecutorUnconfigured",
    "executor_credentials",
    "followsSOPExecutorDefault",
    "follows_sop_executor_default",
    "newSOPExecutorAccess",
    "new_sop_executor_access",
    "runner_executor_access",
    "sop_runner_auth_mode",
    "templateSOPRoleIDs",
    "template_sop_role_ids",
    "usesSOPExecutorDefault",
    "uses_sop_executor_default",
    "workflowNodeExecutor",
    "workflow_node_executor",
]
