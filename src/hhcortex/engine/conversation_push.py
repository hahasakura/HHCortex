"""Push conversation workspace branches without a LOOP delivery node."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from hhcortex import gitwork
from hhcortex.domain.constants import (
    RepositoryProviderSSH,
    RunnerTaskActionPushWorkBranch,
    RunnerTaskQueued,
    RunnerTaskSuccess,
    RunnerVersionSharedPush,
    RunnerWorkspaceLayoutShared,
)
from hhcortex.domain.models import (
    RunnerInvocation,
    RunnerTask,
    RunnerWorkBranchHead,
    TelemetryEvent,
)
from hhcortex.domain.run import run_repository_contexts
from hhcortex.domain.runner import (
    runner_invocation_git_ssh_remotes,
    runner_supports_shared_push,
)
from hhcortex.runtime.core import RunCredentials

from ._common import maybe_await, repo_call, safe_runner_path
from .git_auth import (
    apply_workspace_git_auth,
    apply_workspace_git_identity,
    explain_git_auth_failure,
    ssh_repository_urls,
    with_git_identity,
    with_repository_git,
    with_run_git_credentials,
)
from .repository_workspace import repository_base_branch, repository_workspace_path
from .workspace_owner import workspace_run_id

CONVERSATION_PUSH_NODE = "_push"
CONVERSATION_PUSH_TIMEOUT = 180.0
conversationPushNode = CONVERSATION_PUSH_NODE
conversationPushTimeout = CONVERSATION_PUSH_TIMEOUT


def truncate_commit_message(message: str) -> str:
    if len(message) > 2000:
        return message[:2000]
    return message


truncateCommitMessage = truncate_commit_message


def _unwrap_found(value: Any) -> tuple[Any, bool]:
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], bool):
        return value[0], value[1]
    return value, value is not None


def _head_from_wire(item: Any) -> RunnerWorkBranchHead:
    if isinstance(item, RunnerWorkBranchHead):
        return item
    from_wire = getattr(RunnerWorkBranchHead, "from_wire", None)
    if callable(from_wire):
        return from_wire(item)
    if not isinstance(item, dict):
        item = {}
    return RunnerWorkBranchHead(
        repository_id=str(item.get("repositoryId", item.get("repository_id", "")) or ""),
        name=str(item.get("name", "") or ""),
        work_branch=str(item.get("workBranch", item.get("work_branch", "")) or ""),
        head=str(item.get("head", "") or ""),
        shared_branch=str(item.get("sharedBranch", item.get("shared_branch", "")) or ""),
        shared_head=str(item.get("sharedHead", item.get("shared_head", "")) or ""),
    )


class ConversationPushMixin:
    """Engine methods for conversation push."""

    async def push_conversation_workspace(
        self,
        ctx: Any,
        run_id: str,
        requester_id: int,
        git_user_name: str,
        git_user_email: str,
        message: str,
        shared_target: str,
    ) -> list[RunnerWorkBranchHead]:
        run = await repo_call(self.repo, "run_state", run_id, domain="runs")
        run, ok = _unwrap_found(run)
        if not ok or run is None:
            raise RuntimeError("运行不存在")
        if workspace_run_id(run) != run.id:
            raise RuntimeError("子 LOOP 共享父任务工作区，请从父任务提交")
        repositories = []
        for rc in run_repository_contexts(run):
            if rc.read_only or not (rc.clone_url or "").strip() or not (rc.work_branch or "").strip():
                continue
            repositories.append(rc)
        if not repositories:
            raise RuntimeError("当前任务没有绑定可推送的代码仓库")
        ssh_keys = await repo_call(
            self.repo,
            "git_ssh_keys_for_remotes",
            requester_id,
            ssh_repository_urls(repositories),
            domain="users",
        )
        ssh_keys = ssh_keys or {}
        for rc in repositories:
            if rc.provider == RepositoryProviderSSH and not ssh_keys.get(rc.clone_url, ""):
                raise RuntimeError(f"{rc.name}: {gitwork.ErrSSHKeyRequired()}")
        message = (message or "").strip()
        if message == "":
            message = "HHCortex: " + (getattr(run, "input", "") or "").strip()
        message = truncate_commit_message(message)
        shared_target = (shared_target or "").strip()
        async with asyncio.timeout(CONVERSATION_PUSH_TIMEOUT):
            secrets = await repo_call(
                self.repo, "git_http_credential_secrets", requester_id, domain="users"
            )
            ctx = with_run_git_credentials(
                ctx, RunCredentials(git_http_credentials=secrets or {})
            )
            ctx = with_git_identity(ctx, git_user_name, git_user_email)
            ctx = gitwork.with_ssh_keys(await maybe_await(self.with_ssh_known_hosts(ctx)), ssh_keys)
            runner_id = await maybe_await(self.default_execution_runner(run))
            if runner_id:
                return await self.push_conversation_on_runner(
                    ctx,
                    runner_id,
                    run,
                    repositories,
                    requester_id,
                    git_user_name,
                    git_user_email,
                    message,
                    shared_target,
                )
            root_result = await maybe_await(self.local_run_workspace(run))
            if isinstance(root_result, tuple) and len(root_result) == 2:
                root, reason = root_result
            else:
                root, reason = root_result, ""
            if reason:
                raise RuntimeError(str(reason))
            heads: list[RunnerWorkBranchHead] = []
            for rc in repositories:
                rc_ctx = with_repository_git(ctx, rc)
                directory = repository_workspace_path(root, rc)
                if not await gitwork.has_work(rc_ctx, directory, repository_base_branch(rc)):
                    continue
                try:
                    await gitwork.require_on_work_branch(rc_ctx, directory, rc.work_branch)
                except Exception as err:
                    raise RuntimeError(f"{rc.name}: {err}") from err
                await apply_workspace_git_auth(rc_ctx, directory)
                await apply_workspace_git_identity(rc_ctx, directory)
                await maybe_await(self.ensure_git_identity(rc_ctx, directory))
                try:
                    if rc.require_existing_work_branch:
                        head = await gitwork.push_existing_work_branch(
                            rc_ctx, directory, rc.work_branch, message
                        )
                    else:
                        head = await gitwork.push_work_branch(
                            rc_ctx, directory, rc.work_branch, message
                        )
                except Exception as err:
                    wrapped = RuntimeError(f"{rc.name}: git push {rc.work_branch}: {err}")
                    wrapped.__cause__ = err
                    raise explain_git_auth_failure(wrapped, True)
                if not head:
                    head, _ = await gitwork.rev_parse(rc_ctx, directory, "HEAD")
                entry = RunnerWorkBranchHead(
                    repository_id=rc.repository_id,
                    name=rc.name,
                    work_branch=rc.work_branch,
                    head=head,
                )
                if shared_target:
                    try:
                        merged, conflicts = await gitwork.merge_work_into_shared_branch(
                            rc_ctx, directory, rc.work_branch, shared_target
                        )
                    except Exception as merge_err:
                        wrapped = RuntimeError(
                            f"{rc.name}: 直推 {shared_target}: {merge_err}"
                        )
                        wrapped.__cause__ = merge_err
                        raise explain_git_auth_failure(wrapped, True)
                    if conflicts:
                        raise RuntimeError(
                            f"{rc.name}: 合并 {rc.work_branch} 进 {shared_target} 有冲突，没有推送："
                            + ", ".join(conflicts)
                        )
                    entry.shared_branch = shared_target
                    entry.shared_head = merged
                heads.append(entry)
            await maybe_await(self.observe_conversation_push(run.id, heads, ""))
            return heads

    async def push_conversation_on_runner(
        self,
        ctx: Any,
        runner_id: str,
        run: Any,
        repositories: list[Any],
        requester_id: int,
        git_user_name: str,
        git_user_email: str,
        message: str,
        shared_target: str,
    ) -> list[RunnerWorkBranchHead]:
        from .runner_dispatch import bind_runner_repositories, runner_workspace_rel

        execution_context = getattr(run, "execution_context", None)
        if getattr(execution_context, "runner_workspace_layout", "") != RunnerWorkspaceLayoutShared:
            raise RuntimeError("该任务的执行机器工作区不是共享布局，暂不支持直接提交 MR")
        runner, ok = _unwrap_found(
            await repo_call(self.repo, "runner", runner_id, domain="runners")
        )
        if not ok or runner is None:
            raise RuntimeError(f"执行机器 {runner_id} 不存在")
        await maybe_await(self.require_runner_repository_capabilities(runner_id, repositories))
        if shared_target and not runner_supports_shared_push(runner):
            version = (getattr(runner, "runner_version", "") or "").strip()
            raise RuntimeError(
                f"执行机器 {runner_id} 的 runner 版本是 {version}，还不支持直推共享分支"
                f"（需要 {RunnerVersionSharedPush} 及以上）；请先升级 runner，或改用 MR 提交"
            )
        invocation = RunnerInvocation(run_id=run.id, node_id=CONVERSATION_PUSH_NODE)
        bind_runner_repositories(invocation, run, git_user_name, git_user_email)
        invocation.git_http_user_id = requester_id
        invocation.repository = None
        wanted: set[tuple[str, str]] = set()
        for rc in repositories:
            wanted.add((rc.repository_id, rc.workspace_dir))
        kept = []
        for repo in invocation.repositories:
            if (repo.repository_id, repo.dir) in wanted:
                repo.sync_work_branch = True
                repo.shared_push_target = shared_target
                kept.append(repo)
        invocation.repositories = kept
        if runner_invocation_git_ssh_remotes(invocation):
            invocation.git_ssh_user_id = requester_id
        else:
            invocation.git_ssh_user_id = 0
        task = RunnerTask(
            id=f"rt-{time.time_ns()}-{safe_runner_path(run.id)}-push",
            runner_id=runner_id,
            provider="terminal",
            action=RunnerTaskActionPushWorkBranch,
            work_branch_message=message,
            workspace=runner_workspace_rel(run, CONVERSATION_PUSH_NODE),
            status=RunnerTaskQueued,
            max_attempts=1,
            run_id=run.id,
            node_id=CONVERSATION_PUSH_NODE,
            invocation=invocation,
        )
        await repo_call(self.repo, "put_runner_task", task, domain="runners")
        await maybe_await(self.notify_runner_dispatch("terminal"))
        final = await self.await_runner_task(ctx, task.id, None)
        if getattr(final, "status", "") != RunnerTaskSuccess:
            msg = (getattr(final, "error", "") or "").strip()
            if msg == "":
                msg = f"执行机器推送工作分支失败（{getattr(final, 'status', '')}）"
            wrapped = RuntimeError(f"git push: {msg}")
            raise explain_git_auth_failure(wrapped, True)
        heads: list[RunnerWorkBranchHead] = []
        result = getattr(final, "result", "") or ""
        if result.strip():
            try:
                decoded = json.loads(result)
                if isinstance(decoded, list):
                    heads = [_head_from_wire(item) for item in decoded]
            except Exception as err:
                raise RuntimeError(f"decode push result: {err}") from err
        await maybe_await(self.observe_conversation_push(run.id, heads, runner_id))
        return heads

    async def observe_conversation_push(
        self, run_id: str, heads: list[RunnerWorkBranchHead], runner_id: str
    ) -> None:
        for head in heads:
            await maybe_await(
                self.observe(
                    run_id,
                    "",
                    TelemetryEvent(
                        category="sandbox",
                        name="work_branch.pushed",
                        phase="finish",
                        message=f"{head.name} @ {head.work_branch} → {head.head}",
                        attributes={
                            "repositoryId": head.repository_id,
                            "workBranch": head.work_branch,
                            "commit": head.head,
                            "runnerId": runner_id,
                        },
                    ),
                )
            )
            if head.shared_branch:
                await maybe_await(
                    self.observe(
                        run_id,
                        "",
                        TelemetryEvent(
                            category="sandbox",
                            name="work_branch.shared_pushed",
                            phase="finish",
                            message=(
                                f"{head.name} @ {head.work_branch} → "
                                f"{head.shared_branch} {head.shared_head}"
                            ),
                            attributes={
                                "repositoryId": head.repository_id,
                                "workBranch": head.work_branch,
                                "sharedBranch": head.shared_branch,
                                "commit": head.shared_head,
                                "runnerId": runner_id,
                            },
                        ),
                    )
                )


__all__ = [
    "CONVERSATION_PUSH_NODE",
    "CONVERSATION_PUSH_TIMEOUT",
    "ConversationPushMixin",
    "conversationPushNode",
    "conversationPushTimeout",
    "truncateCommitMessage",
    "truncate_commit_message",
]