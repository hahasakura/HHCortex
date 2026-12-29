from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import RepositoryContext, Run
from hhcortex.domain.run import run_repository_contexts

EXECUTION_SCOPE_RUN = getattr(domain_constants, "ExecutionScopeRun", "run")
EXECUTION_SCOPE_REPOSITORIES = getattr(domain_constants, "ExecutionScopeRepositories", "repositories")


@dataclass
class ExecutionTarget:
    scope: str = ""
    repository: RepositoryContext | None = None
    repositories: list[RepositoryContext] = field(default_factory=list)

    @property
    def Scope(self) -> str:
        return self.scope

    @Scope.setter
    def Scope(self, value: str) -> None:
        self.scope = value

    @property
    def Repository(self) -> RepositoryContext | None:
        return self.repository

    @Repository.setter
    def Repository(self, value: RepositoryContext | None) -> None:
        self.repository = value

    @property
    def Repositories(self) -> list[RepositoryContext]:
        return self.repositories

    @Repositories.setter
    def Repositories(self, value: list[RepositoryContext]) -> None:
        self.repositories = value

    def directory(self) -> str:
        if self.repository is None:
            return ""
        return (self.repository.workspace_dir or "").strip()

    def label(self) -> str:
        if self.repository is None:
            return "Run"
        name = (self.repository.name or "").strip()
        if name:
            return name
        repo_id = (self.repository.repository_id or "").strip()
        if repo_id:
            return repo_id
        directory = self.directory()
        if directory:
            return directory
        return "repository"


def shell_single_quote(value: str) -> str:
    return "'" + (value or "").replace("'", "'\"'\"'") + "'"


def repository_base_branch(repository: RepositoryContext) -> str:
    """Local fallback for eng_workspace.repositoryBaseBranch."""
    branch = (repository.base_branch or "").strip()
    if branch:
        return branch
    branch = (repository.default_branch or "").strip()
    if branch:
        return branch
    return "master"


def execution_target_sink(sink: Callable[[Any], Any] | None, target: ExecutionTarget):
    if sink is None or target.repository is None:
        return sink
    repo = target.repository

    def wrapped(event: Any) -> Any:
        attributes = dict(getattr(event, "attributes", None) or {})
        attributes["repositoryId"] = repo.repository_id
        attributes["repositoryName"] = repo.name
        attributes["repositoryDir"] = repo.workspace_dir
        event.attributes = attributes
        return sink(event)

    return wrapped


def normalize_execution_scope(scope: str) -> str:
    if (scope or "").strip().lower() == EXECUTION_SCOPE_REPOSITORIES:
        return EXECUTION_SCOPE_REPOSITORIES
    return EXECUTION_SCOPE_RUN


def execution_targets(run: Run, scope: str) -> list[ExecutionTarget]:
    normalized = normalize_execution_scope(scope)
    repositories = run_repository_contexts(run)
    if normalized == EXECUTION_SCOPE_RUN:
        return [ExecutionTarget(scope=normalized, repositories=list(repositories))]
    if not repositories:
        raise ValueError("逐仓库执行需要 Run 至少绑定一个代码仓库")
    return [ExecutionTarget(scope=normalized, repository=rc) for rc in repositories]


def writable_work_branch(repository: RepositoryContext) -> str:
    if repository.read_only:
        return ""
    return (repository.work_branch or "").strip()


def work_branch_manifest(repositories: list[RepositoryContext]) -> str:
    lines: list[str] = []
    for repository in repositories or []:
        work = writable_work_branch(repository)
        if not work:
            continue
        directory = (repository.workspace_dir or "").strip() or "."
        lines.append(directory + "\t" + work + "\t" + repository_base_branch(repository))
    return "\n".join(lines)


def bind_execution_target(command: str, target: ExecutionTarget) -> str:
    parts = ['export AGENTFLOW_WORKSPACE="$PWD"']
    parts.append("\nexport AGENTFLOW_EXECUTION_SCOPE=" + shell_single_quote(target.scope))
    if target.repository is not None:
        repo = target.repository
        parts.append("\nexport AGENTFLOW_REPOSITORY_ID=" + shell_single_quote(repo.repository_id))
        parts.append("\nexport AGENTFLOW_REPOSITORY_NAME=" + shell_single_quote(repo.name))
        parts.append("\nexport AGENTFLOW_REPOSITORY_DIR=" + shell_single_quote(target.directory()))
        parts.append("\nexport AGENTFLOW_WORK_BRANCH=" + shell_single_quote(writable_work_branch(repo)))
        parts.append("\nexport AGENTFLOW_BASE_BRANCH=" + shell_single_quote(repository_base_branch(repo)))
        if target.directory():
            parts.append("\ncd -- " + shell_single_quote(target.directory()))
    else:
        parts.append(
            "\nexport AGENTFLOW_WORK_BRANCHES=" + shell_single_quote(work_branch_manifest(target.repositories))
        )
    parts.append("\n" + command)
    return "".join(parts)


def execute_for_targets(run: Run, scope: str, execute: Callable[[ExecutionTarget], Any]) -> tuple[str, Exception | None]:
    """Run execute for each target, returning (output, error)."""
    targets = execution_targets(run, scope)
    if len(targets) == 1:
        result, run_err = _call_execute(execute, targets[0])
        if run_err is not None:
            return result, RuntimeError(f"{targets[0].label()}: {run_err}")
        return result, None
    chunks: list[str] = []
    for target in targets:
        result, run_err = _call_execute(execute, target)
        chunks.append(f"## {target.label()}\n\n")
        if (result or "").strip():
            chunks.append((result or "").strip() + "\n")
        if run_err is not None:
            return "".join(chunks).strip(), RuntimeError(f"{target.label()}: {run_err}")
    return "".join(chunks).strip(), None


def _call_execute(
    execute: Callable[[ExecutionTarget], Any], target: ExecutionTarget
) -> tuple[str, Exception | None]:
    try:
        result = execute(target)
        if inspect.isawaitable(result):
            raise RuntimeError("execute_for_targets callback must be synchronous")
    except Exception as exc:
        return "", exc
    if isinstance(result, tuple) and len(result) == 2:
        output, err = result
        return str(output or ""), err
    return str(result or ""), None


class ExecutionScopeMixin:
    """Engine methods for execution scope."""


__all__ = [
    "EXECUTION_SCOPE_REPOSITORIES",
    "EXECUTION_SCOPE_RUN",
    "ExecutionScopeMixin",
    "ExecutionTarget",
    "bind_execution_target",
    "execute_for_targets",
    "execution_target_sink",
    "execution_targets",
    "normalize_execution_scope",
    "repository_base_branch",
    "work_branch_manifest",
    "writable_work_branch",
]