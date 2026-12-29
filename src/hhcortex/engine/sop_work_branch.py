"""AI-assisted SOP work branch naming."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import secrets
import time
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.constants import (
    DefaultWorkBranchPrefix,
    WorkBranchNamingAI,
)
from hhcortex.domain.issue import issue_identity_block_for
from hhcortex.domain.models import AssistantDefaults, RepositoryContext
from hhcortex.domain.mr import same_git_branch
from hhcortex.domain.runner import (
    runner_supports_cli_settings,
    runner_supports_conversation_cli,
)
from hhcortex.domain.workflow import (
    default_work_branch,
    safe_git_ref_segment,
    valid_new_work_branch_name,
    work_branch_naming_normalize,
)
from hhcortex.gitwork.http_credentials import HTTPCredential, with_http_credentials
from hhcortex.gitwork.https_host import git_http_remote_endpoint
from hhcortex.gitwork.ssh import uses_ssh, with_ssh_keys, with_ssh_known_hosts_lookup
from hhcortex.gitwork.util import ErrWorkBranchExists
from hhcortex.gitwork.workbranch import require_new_work_branch_on_remote
from hhcortex.repo.catalog import built_in_executor

from .align import _credential_username, with_repository_git


@dataclass
class SOPWorkBranchRequest:
    execution: Any = None
    executor: AssistantDefaults | None = None
    repository: str = ""
    task: str = ""
    issue_number: int = 0
    prompt: str = ""
    feedback: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "repository": self.repository,
            "task": self.task,
        }
        if self.issue_number:
            out["issueNumber"] = self.issue_number
        if self.prompt:
            out["namingInstructions"] = self.prompt
        if self.feedback:
            out["feedback"] = self.feedback
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SOPWorkBranchRequest:
        if not isinstance(data, dict):
            return cls()
        return cls(
            repository=str(data.get("repository") or ""),
            task=str(data.get("task") or ""),
            issue_number=int(data.get("issueNumber") or 0),
            prompt=str(data.get("namingInstructions") or ""),
            feedback=str(data.get("feedback") or ""),
        )


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _repository_checkout_remote(repository: RepositoryContext) -> str:
    remote = (repository.clone_url or "").strip()
    if remote:
        return remote
    return (repository.local_path or "").strip()


def _existing_development_branch(repository: RepositoryContext) -> bool:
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


def _endpoint_scope(endpoint) -> str:
    scope = getattr(endpoint, "scope", None)
    if callable(scope):
        return scope()
    if endpoint.scheme == "http":
        return f"{endpoint.scheme}://{endpoint.authority}"
    return endpoint.authority


def _default_work_branch_inline(issue_number: int, issue_id: str, now) -> str:
    branch_owner = "fix"
    if issue_number > 0:
        branch_owner = f"fix-issue-{issue_number}"
    elif issue_id:
        branch_owner = "fix-" + safe_git_ref_segment(issue_id)
    branch = DefaultWorkBranchPrefix + branch_owner + "-" + time.strftime("%Y%m%d-%H%M", time.localtime(now.timestamp()))
    if issue_number <= 0 and issue_id == "":
        branch += "-" + secrets.token_hex(3)
    return branch


def assign_work_branches(repositories: list[RepositoryContext], generate) -> None:
    if not repositories:
        return
    work_branch = ""
    first = repositories[0]
    if not first.require_existing_work_branch and not first.create_new_work_branch and not first.read_only:
        work_branch = (first.work_branch or "").strip()
    for repository in repositories:
        if repository.read_only:
            repository.work_branch = ""
            continue
        if (repository.work_branch or "").strip() == "":
            if work_branch == "":
                work_branch = generate() or ""
            repository.work_branch = work_branch


def validate_sop_work_branch(branch: str, repository: RepositoryContext, definition) -> BaseException | None:
    if not valid_new_work_branch_name(branch):
        return ValueError("请提供合法的 Git 分支名")
    work = dataclasses.replace(repository, work_branch=branch)
    if (
        not _existing_development_branch(work)
        or branch == "agentflow-base"
        or same_git_branch(branch, definition.default_branch)
        or same_git_branch(branch, definition.integrate_branch)
    ):
        return ValueError("分支名与主分支、集成分支或工作区基线冲突")
    return None


class SopWorkBranchMixin:
    async def assign_sop_work_branches(
        self,
        ctx,
        ec,
        repositories: list[RepositoryContext],
        input: str,
        now,
        candidates: list,
    ) -> None:
        issue_id = (ec.issue_id or "").strip()
        issue_state: dict[str, Any] = {}

        async def get_issue():
            if "issue" in issue_state:
                return issue_state["issue"]
            issue = None
            if issue_id:
                try:
                    issue = await self.repo.issues.issue(issue_id)
                except Exception:
                    issue = None
            issue_state["issue"] = issue
            return issue

        default_value: str | None = None

        async def generate_default() -> str:
            nonlocal default_value
            if default_value is not None:
                return default_value
            issue = await get_issue()
            if issue is not None:
                value = default_work_branch(issue, now)
            else:
                value = _default_work_branch_inline(ec.issue_number, issue_id, now)
            default_value = value
            return value

        for repository in repositories:
            if (
                repository.read_only
                or repository.align_only
                or repository.require_existing_work_branch
                or repository.create_new_work_branch
                or (repository.work_branch or "").strip() != ""
            ):
                continue
            definition = await self.repo.catalog.repository(repository.repository_id)
            if (
                definition is None
                or definition.work_branch_naming is None
                or (ec.project_id != "" and ec.project_id != definition.project_id)
            ):
                continue
            try:
                naming = work_branch_naming_normalize(definition.work_branch_naming)
            except Exception as exc:
                raise ValueError(
                    f'仓库 "{definition.name}" 的工作分支命名配置无效：{exc}'
                ) from exc
            default_branch = await generate_default()
            branch = naming.prefix + default_branch.removeprefix(DefaultWorkBranchPrefix)
            if naming.mode == WorkBranchNamingAI:
                executor = built_in_executor(naming.executor_id)
                executor_kind = executor.kind if executor is not None else ""
                task = input
                issue = await get_issue()
                if issue is not None:
                    task = "\n\n".join(
                        [
                            issue.title or "",
                            issue.description or "",
                            issue.clarification.summary if issue.clarification is not None else "",
                            issue_identity_block_for(issue, ec.language),
                        ]
                    )
                request = SOPWorkBranchRequest(
                    execution=await self.sop_work_branch_execution(
                        ec, candidates, executor_kind
                    ),
                    executor=AssistantDefaults(
                        executor=executor_kind, model=naming.model
                    ),
                    repository=definition.name,
                    task=task,
                    issue_number=ec.issue_number,
                    prompt=naming.prompt,
                )

                async def validate(_ctx, candidate_branch: str, _repository=repository, _definition=definition, _ec=ec):
                    error = validate_sop_work_branch(candidate_branch, _repository, _definition)
                    if error is not None:
                        return error
                    return await self.check_sop_work_branch_collision(
                        _ctx, _ec.responsible_user_id, _repository, candidate_branch
                    )

                branch, err = await self._run_sop_work_branch(ctx, request, validate)
            else:
                err = validate_sop_work_branch(branch, repository, definition)
            if err is not None:
                if isinstance(err, BaseException):
                    raise ValueError(
                        f'仓库 "{definition.name}" 的工作分支生成失败：{err}'
                    ) from err
                raise ValueError(f'仓库 "{definition.name}" 的工作分支生成失败：{err}')
            repository.work_branch = branch
            repository.create_new_work_branch = (
                naming.mode == WorkBranchNamingAI
                or naming.prefix != DefaultWorkBranchPrefix
            )
        if default_value is None and any(
            (not repository.read_only) and (repository.work_branch or "").strip() == ""
            for repository in repositories
        ):
            await generate_default()
        assign_work_branches(repositories, lambda: default_value or "")

    async def check_sop_work_branch_collision(
        self, ctx, user_id: int, repository: RepositoryContext, branch: str
    ) -> BaseException | None:
        remote = _repository_checkout_remote(repository)
        if remote == "":
            return None
        ctx = with_repository_git(ctx, repository)
        if uses_ssh(ctx):
            keys = await self.repo.users.git_ssh_keys_for_remotes(user_id, [remote])
            ctx = with_ssh_keys(await self._sop_ssh_known_hosts(ctx), keys)
        else:
            endpoint, ok = git_http_remote_endpoint(remote)
            if ok:
                if endpoint.scheme == "http":
                    try:
                        allowed = await self.repo.users.platform_git_http_host_authorized(
                            endpoint.authority
                        )
                    except Exception:
                        return None
                    if not allowed:
                        return None
                scope = _endpoint_scope(endpoint)
                credential = await self.repo.users.git_http_credential_for_host(user_id, scope)
                if credential is not None:
                    ctx = with_http_credentials(
                        ctx,
                        {
                            scope: HTTPCredential(
                                username=_credential_username(credential),
                                token=getattr(credential, "token", "") or "",
                            )
                        },
                    )
        try:
            await require_new_work_branch_on_remote(ctx, remote, branch)
        except ErrWorkBranchExists as exc:
            return exc
        except Exception:
            return None
        return None

    async def _sop_ssh_known_hosts(self, ctx):
        fn = getattr(self, "with_ssh_known_hosts", None)
        if fn is not None:
            return await _maybe_await(fn(ctx))
        return with_ssh_known_hosts_lookup(ctx, None)

    async def sop_work_branch_execution(self, ec, candidates: list, executor: str):
        for candidate in candidates or []:
            runner = getattr(candidate, "runner", None)
            if runner is None:
                continue
            if not runner_supports_conversation_cli(runner) or not runner_supports_cli_settings(runner):
                continue
            bind = getattr(candidate, "bind", None)
            target = bind(ec) if callable(bind) else ec
            access_fn = getattr(self, "sop_executor_access", None)
            if access_fn is None:
                continue
            access = await _maybe_await(access_fn(target))
            configured = getattr(access, "configured", None)
            if callable(configured) and configured(executor):
                return target
        return ec

    async def _run_sop_work_branch(self, ctx, request: SOPWorkBranchRequest, validate) -> tuple[str, BaseException | None]:
        callback = getattr(self, "GenerateSOPWorkBranch", None)
        if callback is None:
            callback = getattr(self, "generate_sop_work_branch", None)
        if callback is None:
            return "", ValueError("AI 分支命名不可用，请检查 LOOP 执行器")
        invalid: BaseException | None = None
        deadline = time.monotonic() + 60.0
        for _ in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "", TimeoutError("context deadline exceeded")
            try:
                branch = await asyncio.wait_for(
                    _maybe_await(callback(ctx, request)), timeout=remaining
                )
            except TimeoutError:
                return "", TimeoutError("context deadline exceeded")
            branch = (branch or "").strip()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "", TimeoutError("context deadline exceeded")
            try:
                invalid = await asyncio.wait_for(
                    _maybe_await(validate(ctx, branch)), timeout=remaining
                )
            except TimeoutError:
                return "", TimeoutError("context deadline exceeded")
            if isinstance(invalid, str):
                invalid = ValueError(invalid) if invalid else None
            if invalid is None:
                return branch, None
            request.feedback = str(invalid)
        return "", invalid


__all__ = [
    "SOPWorkBranchRequest",
    "SopWorkBranchMixin",
    "assign_work_branches",
    "validate_sop_work_branch",
]