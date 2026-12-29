"""SOP run preflight and workflow preparation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hhcortex import apperr, locale
from hhcortex.domain.runner import (
    runner_supports_conversation_sop_workspace,
    runner_supports_native_sandbox,
    runner_supports_workspace_owner_preparation,
)

from ._common import maybe_await, repo_call
from .assets import role_mcp_server_visible, workflow_agent
from .execution_scope import normalize_execution_scope
from .git_auth import with_repository_git
from .repository_workspace import normalize_repositories, repository_checkout_remote
from .sop_executors import SOPExecutorRequirement, built_in_executor
from .workflow_graph import default_workflow_sandbox_profile, validate_with_store
from .workflow_routing import nodes_by_id

_RUNNER_PROJECT_DENIED_MESSAGE = "执行机器未向该项目共享，或你没有该项目的执行权限"


def _cmp_or(*values: str) -> str:
    for value in values:
        if value:
            return value
    return ""


@dataclass
class SOPPreflightStep:
    id: str = ""
    name: str = ""
    type: str = ""
    role: str = ""
    executor: SOPExecutorRequirement | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "name": self.name, "type": self.type}
        if self.role:
            out["role"] = self.role
        if self.executor is not None:
            out["executor"] = (
                self.executor.to_wire()
                if hasattr(self.executor, "to_wire")
                else self.executor
            )
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SOPPreflightStep:
        if data is None:
            return cls()
        executor = data.get("executor")
        if isinstance(executor, dict):
            executor = SOPExecutorRequirement.from_wire(executor)
        return cls(
            id=data.get("id", "") or "",
            name=data.get("name", "") or "",
            type=data.get("type", "") or "",
            role=data.get("role", "") or "",
            executor=executor,
        )


@dataclass
class SOPPreflightEdge:
    source: str = ""
    target: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {"source": self.source, "target": self.target}

    @classmethod
    def from_wire(cls, data: Any) -> SOPPreflightEdge:
        if data is None:
            return cls()
        return cls(
            source=data.get("source", "") or "",
            target=data.get("target", "") or "",
        )


@dataclass
class SOPRequirementCheck:
    key: str = ""
    node_id: str = ""
    status: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key}
        if self.node_id:
            out["nodeId"] = self.node_id
        out["status"] = self.status
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SOPRequirementCheck:
        if data is None:
            return cls()
        return cls(
            key=data.get("key", "") or "",
            node_id=data.get("nodeId", "") or "",
            status=data.get("status", "") or "",
        )


@dataclass
class SOPRunPreflight:
    workflow_id: str = ""
    responsible_user: str = ""
    steps: list[SOPPreflightStep] = field(default_factory=list)
    edges: list[SOPPreflightEdge] = field(default_factory=list)
    target: str = ""
    machine: str = ""
    sandbox: str = ""
    auto_sandbox: bool = False
    executors: list[SOPExecutorRequirement] = field(default_factory=list)
    repositories: list[str] = field(default_factory=list)
    requirement_checks: list[SOPRequirementCheck] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    blocker: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"workflowId": self.workflow_id}
        if self.responsible_user:
            out["responsibleUser"] = self.responsible_user
        if self.steps:
            out["steps"] = [
                step.to_wire() if hasattr(step, "to_wire") else step
                for step in self.steps
            ]
        if self.edges:
            out["edges"] = [
                edge.to_wire() if hasattr(edge, "to_wire") else edge
                for edge in self.edges
            ]
        if self.target:
            out["target"] = self.target
        if self.machine:
            out["machine"] = self.machine
        if self.sandbox:
            out["sandbox"] = self.sandbox
        if self.auto_sandbox:
            out["autoSandbox"] = True
        if self.executors:
            out["executors"] = [
                item.to_wire() if hasattr(item, "to_wire") else item
                for item in self.executors
            ]
        out["repositories"] = list(self.repositories or [])
        if self.requirement_checks:
            out["requirementChecks"] = [
                check.to_wire() if hasattr(check, "to_wire") else check
                for check in self.requirement_checks
            ]
        if self.warnings:
            out["warnings"] = list(self.warnings)
        if self.blocker:
            out["blocker"] = self.blocker
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SOPRunPreflight:
        if data is None:
            return cls()
        return cls(
            workflow_id=data.get("workflowId", "") or "",
            responsible_user=data.get("responsibleUser", "") or "",
            steps=[SOPPreflightStep.from_wire(item) for item in data.get("steps") or []],
            edges=[SOPPreflightEdge.from_wire(item) for item in data.get("edges") or []],
            target=data.get("target", "") or "",
            machine=data.get("machine", "") or "",
            sandbox=data.get("sandbox", "") or "",
            auto_sandbox=bool(data.get("autoSandbox", False)),
            executors=[
                SOPExecutorRequirement.from_wire(item)
                for item in data.get("executors") or []
            ],
            repositories=list(data.get("repositories") or []),
            requirement_checks=[
                SOPRequirementCheck.from_wire(item)
                for item in data.get("requirementChecks") or []
            ],
            warnings=list(data.get("warnings") or []),
            blocker=data.get("blocker", "") or "",
        )


def unconditional_sops_steps(wf: Any) -> dict[str, bool]:
    """Return steps whose successful upstream inputs are always selected."""
    nodes = nodes_by_id(wf)
    incoming: dict[str, list[Any]] = {}
    for edge in getattr(wf, "edges", None) or []:
        incoming.setdefault(edge.target, []).append(edge)
    cache: dict[str, bool] = {}
    visiting: set[str] = set()

    def reaches(node_id: str) -> bool:
        if node_id in cache:
            return cache[node_id]
        if node_id in visiting:
            return False
        visiting.add(node_id)
        edges = incoming.get(node_id, [])
        matched = 0
        for edge in edges:
            source = nodes.get(edge.source)
            condition = getattr(edge, "condition", None)
            default_target = getattr(source, "default_target", "") if source is not None else ""
            if condition is None and default_target != node_id and reaches(edge.source):
                matched += 1
        node = nodes.get(node_id)
        join_rule = getattr(node, "join_rule", "") if node is not None else ""
        result = matched == len(edges) or (
            matched > 0 and join_rule == "none_failed_min_one_success"
        )
        cache[node_id] = result
        visiting.discard(node_id)
        return result

    for node in getattr(wf, "nodes", None) or []:
        reaches(node.id)
    return cache


def fallback_prepare_workflow_for_run(wf: Any) -> tuple[Any, BaseException | None]:
    from hhcortex.domain.preview_build import attach_preview_build
    from hhcortex.domain.workflow import validate_workflow_runner_bindings

    from .align import configure_baseline_align_cli

    try:
        validate_workflow_runner_bindings(wf)
        wf = default_workflow_sandbox_profile(wf)
        wf, err = configure_baseline_align_cli(wf)
        if err is not None:
            return wf, err if isinstance(err, BaseException) else ValueError(str(err))
        wf = attach_preview_build(wf)
    except Exception as exc:
        return wf, exc
    return wf, None


async def fallback_plan_sop_executor_steps(
    engine: Any,
    wf: Any,
    ec: Any,
    preflight: bool,
    steps: list[Any] | None,
    lang: str = "",
) -> tuple[dict[str, Any], list[SOPExecutorRequirement]]:
    """Minimal executor planning used only while node_execute is unavailable."""
    from hhcortex.domain.workflow import localized_template_role

    selected: dict[str, Any] = {}
    requirements: list[SOPExecutorRequirement] = []
    seen: dict[str, bool] = {}
    steps_by_id = {
        getattr(step, "id", ""): step for step in (steps or []) if getattr(step, "id", "")
    }
    for node in getattr(wf, "nodes", None) or []:
        if node.type != "agent":
            continue
        role = await workflow_agent(engine.repo, wf, node.agent_id)
        if role is None:
            if preflight:
                raise ValueError(f'agent "{node.agent_id}" not found')
            continue
        executor_id = (
            getattr(role, "executor_id", "")
            or getattr(node, "executor_id", "")
            or ""
        )
        executor = built_in_executor(executor_id) if executor_id else None
        ex_kind = getattr(executor, "kind", "") or executor_id
        ex_name = getattr(executor, "name", "") or ""
        if preflight:
            requirement = SOPExecutorRequirement(
                kind=ex_kind,
                name=ex_name,
                configured=ex_kind != "",
            )
            if steps is not None:
                role_name = getattr(role, "name", "")
                if lang == locale.ENGLISH:
                    role_name = localized_template_role(role, lang).name
                target_step = steps_by_id.get(node.id)
                if target_step is not None:
                    if hasattr(target_step, "role"):
                        target_step.role = role_name
                    if hasattr(target_step, "executor"):
                        target_step.executor = requirement
            if not seen.get(ex_kind):
                seen[ex_kind] = True
                requirements.append(requirement)
    return selected, requirements


class RunPreflightMixin:
    """Engine methods for run preflight checks."""

    async def prepare_workflow_for_run(self, wf: Any) -> Any:
        from hhcortex.domain.preview_build import attach_preview_build
        from hhcortex.domain.workflow import validate_workflow_runner_bindings

        from .align import configure_baseline_align_cli

        validate_workflow_runner_bindings(wf)
        wf = default_workflow_sandbox_profile(wf)
        wf, err = configure_baseline_align_cli(wf)
        if err is not None:
            raise err if isinstance(err, BaseException) else ValueError(str(err))
        wf = attach_preview_build(wf)
        await maybe_await(validate_with_store(self.repo, wf))
        return wf

    async def bind_sop_conversation_workspace(
        self,
        lang: str,
        ec: Any,
        repositories: list[Any],
    ) -> str:
        owner = await maybe_await(self.sop_conversation_workspace(ec))
        from hhcortex.domain.run_eval import terminal_run_status

        if terminal_run_status(owner.status) or owner.cancel_requested:
            raise ValueError(
                locale.text(
                    lang,
                    "对话工作区已结束",
                    "The conversation workspace has already ended.",
                )
            )
        runner_id = await maybe_await(self.default_execution_runner(owner))
        ec.execution_runner_id = runner_id or ""
        if ec.execution_runner_id != "":
            runner = await repo_call(
                self.repo, "runner", ec.execution_runner_id, domain="runners"
            )
            layout = getattr(owner.execution_context, "runner_workspace_layout", "")
            if (
                runner is None
                or not runner_supports_workspace_owner_preparation(runner)
                or layout != "shared"
            ):
                raise ValueError(
                    locale.text(
                        lang,
                        "原执行机器或工作区不支持共享检出目录，请更新执行机器并重新打开工作区",
                        "The original runner or workspace does not support a shared checkout "
                        "directory. Update the runner and reopen the workspace.",
                    )
                )
            if runner.owner_user_id > 0:
                allowed = await repo_call(
                    self.repo,
                    "can_use_runner",
                    runner,
                    ec.project_id,
                    ec.responsible_user_id,
                    domain="runners",
                )
                if not allowed:
                    raise apperr.new(
                        apperr.Kind.FORBIDDEN, _RUNNER_PROJECT_DENIED_MESSAGE
                    )
            if len(repositories) > 0 and not runner_supports_conversation_sop_workspace(
                runner
            ):
                raise ValueError(
                    locale.text(
                        lang,
                        "复用对话中的仓库检出需要执行机器升级至 %s",
                        "Reusing the conversation repository checkout requires upgrading "
                        "the runner to %s.",
                    )
                    % "0.12.3"
                )
        ec.execution_pinned = True
        ec.execution_pool = ""
        return (owner.workflow_snapshot.sandbox_profile_id or "")

    async def preflight_sop_run(
        self,
        ctx: Any,
        workflow_id: str,
        repositories: list[Any],
        ec: Any,
    ) -> SOPRunPreflight:
        wf = await repo_call(self.repo, "workflow", workflow_id, domain="catalog")
        if wf is None:
            lang = locale.from_context()
            raise ValueError(locale.text(lang, "LOOP 不存在", "LOOP not found."))
        return await self.preflight_sop_definition(ctx, wf, repositories, ec)

    async def preflight_sop_definition(
        self,
        ctx: Any,
        wf: Any,
        repositories: list[Any],
        ec: Any,
    ) -> SOPRunPreflight:
        lang = locale.from_context()
        out = SOPRunPreflight(workflow_id=wf.id or "")
        user = await repo_call(
            self.repo, "user", ec.responsible_user_id, domain="users"
        )
        if user is not None:
            out.responsible_user = _cmp_or(user.chinese_name, user.login_name)
        mu = getattr(self, "mu", None)
        if mu is not None:
            with mu:
                draining = bool(getattr(self, "draining", False))
        else:
            draining = bool(getattr(self, "draining", False))
        if draining:
            raise ValueError("run execution is disabled on this instance")
        if wf.status == "archived":
            raise ValueError(
                locale.text(
                    lang,
                    "该 LOOP 已归档，请先恢复或选择其他流程",
                    "This LOOP is archived. Restore it or select another LOOP.",
                )
            )
        if len(wf.nodes or []) == 0:
            raise ValueError(
                locale.text(
                    lang,
                    "LOOP 还没有步骤，请先在画布上添加步骤",
                    "This LOOP has no steps. Add a step in the designer first.",
                )
            )
        if wf.generic and (ec.project_id or "").strip() == "":
            raise ValueError(
                locale.text(
                    lang,
                    "直接运行通用模板需要先选择项目",
                    "Select a project to run a built-in template.",
                )
            )
        if wf.auto_select_sandbox and not wf.shared and not wf.generic and wf.project_id != "":
            if ec.project_id == "":
                ec.project_id = wf.project_id
            if ec.project_id != wf.project_id:
                raise ValueError(
                    locale.text(
                        lang,
                        "只能在当前项目运行其私有 LOOP",
                        "Run this private LOOP in its own project.",
                    )
                )
        wf = await maybe_await(self.prepare_workflow_for_run(wf))
        from hhcortex.domain.workflow import localized_template

        wf = localized_template(wf, lang)
        for node in wf.nodes or []:
            out.steps.append(
                SOPPreflightStep(id=node.id, name=node.name, type=node.type)
            )
        for edge in wf.edges or []:
            out.edges.append(SOPPreflightEdge(source=edge.source, target=edge.target))
        repositories = normalize_repositories(repositories)
        out.repositories = [
            _cmp_or(
                repository.name,
                repository.repository_id,
                locale.text(lang, "代码仓库", "Repository"),
            )
            for repository in repositories
        ]
        if len(repositories) == 0:
            unconditional = unconditional_sops_steps(wf)
            for node in wf.nodes or []:
                if (
                    node.type != "approval"
                    and normalize_execution_scope(node.execution_scope) == "repositories"
                ):
                    name = _cmp_or(node.name, node.id)
                    if unconditional.get(node.id):
                        raise ValueError(
                            locale.text(
                                lang,
                                "步骤「%s」按仓库执行，请先绑定代码仓库",
                                "Step %q runs per repository. Link a repository first.",
                            )
                            % name
                        )
                    out.warnings.append(
                        (
                            locale.text(
                                lang,
                                "如运行到步骤「%s」，需要绑定代码仓库。",
                                "Step %q requires a linked repository if it runs.",
                            )
                        )
                        % name
                    )
        workspace_sandbox_id = ""
        if ec.workspace_run_id != "":
            workspace_sandbox_id = await maybe_await(
                self.bind_sop_conversation_workspace(lang, ec, repositories)
            )
        await maybe_await(self.apply_workflow_runner_binding(wf, ec))
        auto_assign = bool(
            await maybe_await(self.select_sop_execution_target(ec, True))
        )
        from hhcortex.domain.models import Run

        probe = Run(
            workflow_snapshot=wf,
            repositories=list(repositories or []),
            execution_context=ec,
        )
        probe.repository = repositories[0] if repositories else None
        await maybe_await(self.resolve_run_project_credential_env(ctx, probe))
        profile = None
        candidates: list[Any] = []
        if auto_assign:
            out.target = "automatic"
            result = await maybe_await(
                self.prepare_auto_assign(ctx, wf, ec, repositories, "", True)
            )
            if isinstance(result, tuple):
                if len(result) >= 4:
                    candidates = list(result[0] or [])
                    profile = result[1]
                    err = result[3]
                elif len(result) == 3:
                    candidates = list(result[0] or [])
                    profile = result[1]
                    err = result[2]
                else:
                    raise RuntimeError("prepare_auto_assign returned an invalid result")
            else:
                raise RuntimeError("prepare_auto_assign returned an invalid result")
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        elif wf.auto_select_sandbox:
            result = await maybe_await(
                self.select_sop_sandbox(
                    ctx,
                    wf,
                    ec,
                    repositories,
                    "",
                    workspace_sandbox_id,
                    True,
                )
            )
            if isinstance(result, tuple):
                profile = result[0]
            else:
                profile = result
        else:
            profile = await repo_call(
                self.repo, "workflow_sandbox", wf.sandbox_profile_id, domain="catalog"
            )
            if profile is None:
                raise ValueError(
                    locale.text(
                        lang,
                        "沙箱 %q 已不可用，请在流程设置中选择可用沙箱",
                        "Sandbox %q is unavailable. Select an available sandbox in the LOOP settings.",
                    )
                    % wf.sandbox_profile_id
                )
        out.auto_sandbox = bool(wf.auto_select_sandbox)
        out.sandbox = _cmp_or(profile.name, profile.id)
        if profile.id == "generic-docker":
            out.sandbox = locale.translate(lang, out.sandbox)
        from .run_environment import resolve_sandbox

        resolve_sandbox(profile)
        if auto_assign:
            first = candidates[0]
            runner = first.runner
            out.machine = _cmp_or(
                runner.name,
                runner.id,
                locale.text(lang, "平台服务端", "Platform server"),
            )
            bind = getattr(first, "bind", None)
            if bind is None:
                from .sop_executors import _bind_candidate

                ec = _bind_candidate(first, ec)
            else:
                ec = await maybe_await(bind(ec))
        elif ec.execution_pool == "cloud":
            out.target = "cloud_pool"
            if ec.execution_runner_id == "":
                out.warnings.append(
                    locale.text(
                        lang,
                        "平台执行机器池暂无在线机器，运行可能需要等待机器上线。",
                        "The platform runner pool has no online machines. Runs may wait for a machine "
                        "to come online.",
                    )
                )
            else:
                machine = await repo_call(
                    self.repo, "runner", ec.execution_runner_id, domain="runners"
                )
                if machine is not None:
                    out.machine = _cmp_or(machine.name, machine.id)
        elif ec.execution_runner_id != "":
            runner = await repo_call(
                self.repo, "runner", ec.execution_runner_id, domain="runners"
            )
            if runner is not None:
                out.target, out.machine = "runner", _cmp_or(runner.name, runner.id)
            if runner is None or runner.status != "online":
                raise ValueError(
                    locale.text(
                        lang,
                        "所选执行机器当前离线，请上线后重试或切换执行机器",
                        "The selected runner is offline. Start it before retrying or select "
                        "another runner.",
                    )
                )
            if profile.driver != "docker" and not runner_supports_native_sandbox(
                runner, profile.driver
            ):
                raise ValueError(
                    locale.text(
                        lang,
                        "所选执行机器不支持沙箱「%s」",
                        "The selected runner does not support sandbox %q.",
                    )
                    % out.sandbox
                )
        else:
            out.target = "cloud"
            executes = self._executes_sync()
            if executes and profile.driver == "docker" and not _docker_ready():
                raise ValueError(
                    locale.text(
                        lang,
                        "平台当前无法连接 Docker，请修复执行环境或选择其他沙箱",
                        "The platform cannot connect to Docker. Repair the execution environment "
                        "or select another sandbox.",
                    )
                )
            if (
                executes
                and profile.driver != "docker"
                and not _native_sandbox_available(profile.driver)
            ):
                raise ValueError(
                    locale.text(
                        lang,
                        "平台当前不支持沙箱「%s」",
                        "The platform does not support sandbox %q.",
                    )
                    % out.sandbox
                )
        await maybe_await(
            self.require_runner_sandbox_version(ec.execution_runner_id or "", profile)
        )
        await maybe_await(
            self.require_project_credential_runner(wf, ec.execution_runner_id or "")
        )
        await maybe_await(
            self.require_runner_repository_capabilities(
                ec.execution_runner_id or "", repositories
            )
        )
        await maybe_await(self.require_runner_executors(wf, ec))
        try:
            _selected, requirements = await maybe_await(
                self.plan_sop_executor_steps(wf, ec, True, out.steps, lang)
            )
        except ModuleNotFoundError as exc:
            if "node_execute" not in (exc.name or ""):
                raise
            _selected, requirements = await fallback_plan_sop_executor_steps(
                self, wf, ec, True, out.steps, lang
            )
        out.executors = list(requirements or [])
        for executor in out.executors:
            if not executor.configured:
                name = _cmp_or(
                    executor.name,
                    executor.kind,
                    locale.text(
                        lang,
                        "责任人的默认执行器",
                        "the responsible user's default executor",
                    ),
                )
                out.warnings.append(
                    (
                        locale.text(
                            lang,
                            "执行器「%s」在当前环境不可用。运行到对应步骤时会失败，可配置后重试。",
                            "Executor %q is unavailable in this environment. Configure it before "
                            "running the affected step.",
                        )
                    )
                    % name
                )
        git_token_status = "pending"
        checked_https = 0
        missing_https = False
        configured_http: dict[str, str] = {}
        if len(repositories) > 0:
            configured_http = await repo_call(
                self.repo,
                "git_http_workspace_hosts",
                ec.responsible_user_id,
                domain="users",
            )
        for repository in repositories:
            name = _cmp_or(
                repository.name,
                repository.repository_id,
                locale.text(lang, "代码仓库", "Repository"),
            )
            remote = repository_checkout_remote(repository)
            if remote == "":
                continue
            from hhcortex.gitwork.https_host import git_http_remote_endpoint
            from hhcortex.gitwork.ssh import uses_ssh

            if uses_ssh(with_repository_git(ctx, repository)):
                keys = await repo_call(
                    self.repo,
                    "git_ssh_keys_for_remotes",
                    ec.responsible_user_id,
                    [remote],
                    domain="users",
                )
                key = (keys or {}).get(remote, "")
                if (key or "").strip() == "":
                    out.warnings.append(
                        (
                            locale.text(
                                lang,
                                "仓库「%s」未找到匹配的个人 SSH 密钥，请核对检出权限。",
                                "Repository %q has no matching personal SSH key. Check the checkout "
                                "credentials.",
                            )
                        )
                        % name
                    )
            else:
                endpoint, ok = git_http_remote_endpoint(remote)
                if ok:
                    checked_https += 1
                    if endpoint.scope() not in (configured_http or {}):
                        missing_https = True
                        out.warnings.append(
                            (
                                locale.text(
                                    lang,
                                    "仓库「%s」未配置匹配主机的 Git 令牌。公开仓库可能可以读取，"
                                    "私有仓库检出和推送需要凭据。",
                                    "Repository %q has no Git token for its host. Public repositories "
                                    "may allow reads. Checking out or pushing to a private repository "
                                    "requires credentials.",
                                )
                            )
                            % name
                        )
        if missing_https:
            git_token_status = "missing"
        elif checked_https > 0 and checked_https == len(repositories):
            git_token_status = "configured"
        out.requirement_checks = await maybe_await(
            self.preflight_sop_requirements(wf, ec, git_token_status)
        )
        return out

    async def preflight_sop_requirements(
        self, wf: Any, ec: Any, git_token_status: str
    ) -> list[SOPRequirementCheck]:
        nodes = nodes_by_id(wf)
        checks: list[SOPRequirementCheck] = []
        for requirement in getattr(wf, "requirements", None) or []:
            check = SOPRequirementCheck(
                key=requirement.key, node_id=requirement.node_id, status="pending"
            )
            if check.key == "gongfeng-git-token":
                check.status = git_token_status
            elif check.key in ("gongfeng-mcp", "tapd-mcp"):
                node = nodes.get(check.node_id)
                agent_id = getattr(node, "agent_id", "") if node is not None else ""
                agent = await workflow_agent(self.repo, wf, agent_id)
                if agent is not None:
                    check.status = "missing"
                    for server_id in agent.mcp_servers or []:
                        server = await repo_call(
                            self.repo, "mcp_server", server_id, domain="catalog"
                        )
                        if server is not None:
                            found = role_mcp_server_visible(
                                server, ec.project_id, ec.responsible_user_id
                            )
                        else:
                            server, found = await maybe_await(
                                self.project_market_mcp(server_id, ec.project_id)
                            )
                        if server is None:
                            server_name = ""
                            market_id = ""
                            url = ""
                        else:
                            server_name = getattr(server, "name", "") or ""
                            market_id = getattr(server, "market_id", "") or ""
                            url = getattr(server, "url", "") or ""
                        identity = " ".join(
                            [server_id, server_name, market_id, url]
                        ).lower()
                        alias = (
                            check.key.removesuffix("-mcp")
                        )
                        if found and (
                            alias in identity
                            or (alias == "gongfeng" and "工蜂" in identity)
                        ):
                            check.status = "configured"
                            break
            checks.append(check)
        return checks

    def _executes_sync(self) -> bool:
        fn = getattr(self, "executes", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return True
        return True


def _docker_ready() -> bool:
    try:
        from .sop_sandbox import _runtime_docker_ready

        return bool(_runtime_docker_ready())
    except Exception:
        return True


def _native_sandbox_available(driver: str) -> bool:
    try:
        from .sop_sandbox import _runtime_native_sandbox_available

        return bool(_runtime_native_sandbox_available(driver))
    except Exception:
        return False


__all__ = [
    "RunPreflightMixin",
    "SOPPreflightEdge",
    "SOPPreflightStep",
    "SOPRequirementCheck",
    "SOPRunPreflight",
    "fallback_plan_sop_executor_steps",
    "fallback_prepare_workflow_for_run",
    "unconditional_sops_steps",
]