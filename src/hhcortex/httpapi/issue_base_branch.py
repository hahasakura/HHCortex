"""Issue base-branch and per-repository branch helpers."""

from __future__ import annotations

import copy
from typing import Any

from .business_permissions import repo_call


def normalize_issue_base_branch(raw: str) -> str:
    try:
        from hhcortex.domain.workflow import valid_git_branch_name
    except Exception:
        valid_git_branch_name = None  # type: ignore[assignment]
    branch = (raw or "").strip()
    if branch == "":
        return ""
    valid = valid_git_branch_name(branch) if callable(valid_git_branch_name) else True
    if not valid:
        raise ValueError("工作分支名称无效，请填写已有分支名称，例如 feature/my-feature")
    return branch


def issue_shared_branch(branch: str, repository: Any) -> bool:
    branch = (branch or "").strip()
    if branch == "":
        return False
    default_branch = str(getattr(repository, "default_branch", "") or "").strip()
    integrate_branch = str(getattr(repository, "integrate_branch", "") or "").strip()
    for shared in (default_branch, integrate_branch, "master", "main"):
        if branch == shared:
            return True
    return False


def validate_issue_base_branch_repositories(branch: str, repositories: list[Any]) -> None:
    if branch == "":
        return
    if len(repositories) == 0:
        raise ValueError("指定已有工作分支前请先选择代码仓库")
    if len(repositories) > 1:
        raise ValueError("baseBranch 仅支持单个代码仓库；多个仓库请通过 repositoryBranches 分别指定继续开发分支")
    if issue_shared_branch(branch, repositories[0]):
        raise ValueError(f"不能直接在共享分支 {branch} 上开发，请填写已有功能分支或留空从配置主分支新建工作分支")


def normalize_issue_repository_branches(issue: Any, repositories: list[Any]) -> None:
    branches_map = getattr(issue, "repository_branches", None)
    if branches_map is None:
        branch = normalize_issue_base_branch(str(getattr(issue, "base_branch", "") or ""))
        issue.base_branch = branch
        validate_issue_base_branch_repositories(branch, repositories)
        return
    bound = {str(getattr(repository, "id", "") or ""): repository for repository in repositories}
    branches: dict[str, str] = {}
    for raw_id in sorted(branches_map):
        repository = bound.get(raw_id)
        if repository is None:
            raise ValueError(f"继续开发分支指定了未绑定的代码仓库 {raw_id}")
        try:
            branch = normalize_issue_base_branch(str(branches_map.get(raw_id) or ""))
            validate_issue_base_branch_repositories(branch, [repository])
        except ValueError as err:
            name = str(getattr(repository, "name", "") or "")
            raise ValueError(f"仓库 {name}：{err}") from None
        if branch != "":
            branches[raw_id] = branch
    issue.repository_branches = branches
    issue.base_branch = ""
    if len(repositories) == 1:
        issue.base_branch = branches.get(str(getattr(repositories[0], "id", "") or ""), "")


def legacy_issue_default_branch(branch: str, repository: Any) -> bool:
    return issue_shared_branch(branch, repository)


def _effective_repository_ids(issue: Any) -> list[str]:
    try:
        from hhcortex.domain.issue import issue_effective_repository_ids

        return issue_effective_repository_ids(issue)
    except Exception:
        seen: set[str] = set()
        out: list[str] = []
        values = [*(getattr(issue, "repository_ids", None) or []), getattr(issue, "repository_id", "") or ""]
        for raw in values:
            value = (raw or "").strip()
            if value != "" and value not in seen:
                seen.add(value)
                out.append(value)
        return out


def _work_branch_for_repository(issue: Any, repository_id: str) -> str:
    try:
        from hhcortex.domain.issue import issue_work_branch_for_repository

        return issue_work_branch_for_repository(issue, repository_id)
    except Exception:
        branches = getattr(issue, "repository_branches", None)
        if branches is not None:
            return str(branches.get(repository_id) or "").strip()
        ids = _effective_repository_ids(issue)
        if len(ids) == 0 or (len(ids) == 1 and ids[0] == repository_id):
            return str(getattr(issue, "base_branch", "") or "").strip()
        return ""


async def inherit_issue_repository_branches(handler: Any, issue: Any, previous: Any) -> None:
    previous_branches = getattr(previous, "repository_branches", None)
    effective_ids = _effective_repository_ids(issue)
    if previous_branches is None and len(effective_ids) <= 1:
        return
    previous_copy = copy.deepcopy(previous)
    await normalize_legacy_issue_base_branch(handler, previous_copy)
    branches: dict[str, str] = {}
    for repo_id in effective_ids:
        branch = _work_branch_for_repository(previous_copy, repo_id)
        if branch != "":
            branches[repo_id] = branch
    issue.repository_branches = branches
    issue.base_branch = ""


async def normalize_legacy_issue_base_branch(handler: Any, issue: Any) -> None:
    ids = _effective_repository_ids(issue)
    if len(ids) == 0:
        project_id = str(getattr(issue, "project_id", "") or "")
        if project_id != "":
            project = await repo_call(handler, "projects", ("project", "Project"), project_id, default=None)
            if project is not None:
                default_repo = str(getattr(project, "default_repository_id", "") or "").strip()
                if default_repo != "":
                    ids = [default_repo]
    if len(ids) > 0:
        repository = await repo_call(handler, "catalog", ("repository", "Repository"), ids[0], default=None)
        if repository is not None and legacy_issue_default_branch(str(getattr(issue, "base_branch", "") or ""), repository):
            issue.base_branch = ""


async def invalidate_issue_clarify_session_on_repository_change(handler: Any, issue: Any, previous: Any) -> None:
    async def ids_of(value: Any) -> list[str]:
        out = _effective_repository_ids(value)
        if len(out) == 0:
            project_id = str(getattr(value, "project_id", "") or "")
            if project_id != "":
                project = await repo_call(handler, "projects", ("project", "Project"), project_id, default=None)
                if project is not None:
                    default_repo = str(getattr(project, "default_repository_id", "") or "").strip()
                    if default_repo != "":
                        out = [default_repo]
        return out

    same_project = getattr(issue, "project_id", "") == getattr(previous, "project_id", "")
    same_base = str(getattr(issue, "base_branch", "") or "").strip() == str(
        getattr(previous, "base_branch", "") or ""
    ).strip()
    same_branches = getattr(issue, "repository_branches", None) == getattr(previous, "repository_branches", None)
    same_ids = (await ids_of(issue)) == (await ids_of(previous))
    if same_project and same_base and same_branches and same_ids:
        return
    clarification = getattr(issue, "clarification", None)
    if clarification is not None:
        clarification.session_id = ""
        clarification.session_user_id = 0


__all__ = [
    "inherit_issue_repository_branches",
    "invalidate_issue_clarify_session_on_repository_change",
    "issue_shared_branch",
    "legacy_issue_default_branch",
    "normalize_issue_base_branch",
    "normalize_issue_repository_branches",
    "normalize_legacy_issue_base_branch",
    "validate_issue_base_branch_repositories",
]