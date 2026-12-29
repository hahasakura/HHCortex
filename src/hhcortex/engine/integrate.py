"""Scheduled merge of work branches into shared integration branches."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import logging
import posixpath
from collections.abc import Callable
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.run import run_repository_contexts
from hhcortex.domain.runner import runner_supports_integrate
from hhcortex.domain.workflow import normalize_integrate_branch
from hhcortex.gitwork.context import Context
from hhcortex.gitwork.git import c as git_c
from hhcortex.gitwork.integrate import (
    ensure_identity,
    merge_latest_integration,
    merge_latest_remote_branch,
)
from hhcortex.gitwork.ssh import with_ssh_keys
from hhcortex.gofmt import go_quote

from .align import lock_integration as _lock_integration
from .git_auth import (
    apply_workspace_git_auth,
    with_git_identity,
    with_repository_git,
    with_run_git_credentials,
)
from .repository_patch import (
    looks_like_git_diff,
    repository_patch_apply_body,
)
from .repository_workspace import repository_workspace_path
from .run_events import append_control_telemetry
from .workflow_graph import descendants, workflow_for_run

log = logging.getLogger(__name__)

MAX_INTEGRATION_REWORKS = 3
maxIntegrationReworks = MAX_INTEGRATION_REWORKS
INTEGRATION_LOCK_WAIT = dt.timedelta(minutes=10)
integrationLockWait = INTEGRATION_LOCK_WAIT

_INTEGRATION_LOCKS: dict[str, asyncio.Lock] = {}


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _maybe_call(fn: Any, *args: Any) -> Any:
    if not callable(fn):
        return None
    return await _maybe_await(fn(*args))


def should_seed_integrate_branch(r: Any, b: str) -> bool:
    integrate = (getattr(r, "integrate_branch", "") or "").strip()
    return integrate != "" and integrate == (b or "").strip()


async def ensure_git_identity(ctx: Any, w: str) -> None:
    await ensure_identity(ctx, w)


async def publish_integrate_branch(ctx: Any, w: str, b: str) -> None:
    await ensure_git_identity(ctx, w)
    await git_c(ctx, w, "checkout", "-B", b)
    await git_c(ctx, w, "push", "-u", "origin", b)


async def lock_integration(locks: Any, repository_id: str) -> Callable[[], Any]:
    if locks is None:
        key = (repository_id or "").strip()
        lock = _INTEGRATION_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _INTEGRATION_LOCKS[key] = lock
        await lock.acquire()
        return lock.release
    release = await _lock_integration(locks, repository_id)
    if not callable(release):
        return lambda: None

    def unlock() -> Any:
        result = release()
        if inspect.isawaitable(result):
            return result
        return None

    return unlock


class IntegrateMixin:
    """Engine methods for integration."""

    async def integrate_scheduled_run(self, id: str) -> tuple[bool, BaseException | None]:
        r = await self.repo.runs.run_state(id)
        if r is None:
            return False, None
        ec = r.execution_context
        if (getattr(ec, "schedule_job_id", "") or "").strip() == "":
            return False, None
        repositories = run_repository_contexts(r)
        if len(repositories) == 0:
            return False, None
        run_env_mu = getattr(self, "run_env_mu", None)
        run_envs = getattr(self, "run_envs", {})
        if run_env_mu is not None:
            with run_env_mu:
                env = run_envs.get(id)
        else:
            env = run_envs.get(id)
        if env is None:
            return False, RuntimeError("run sandbox missing")
        snapshot_fn = getattr(env, "credential_snapshot", None)
        if callable(snapshot_fn):
            credentials = snapshot_fn()
        else:
            credentials = getattr(env, "credentials", None)
        user_name = getattr(credentials, "git_user_name", "") or getattr(credentials, "GitUserName", "") or ""
        user_email = getattr(credentials, "git_user_email", "") or getattr(credentials, "GitUserEmail", "") or ""
        ctx = with_git_identity(Context(), user_name, user_email)
        ctx = with_run_git_credentials(ctx, credentials)
        known_hosts_ctx = ctx
        ssh_known_hosts = getattr(self, "with_ssh_known_hosts", None)
        if callable(ssh_known_hosts):
            known_hosts_ctx = await _maybe_await(ssh_known_hosts(ctx))
        ssh_keys = getattr(credentials, "git_ssh_keys", None) or {}
        ctx = with_ssh_keys(known_hosts_ctx, ssh_keys)
        runner, on_runner, err = await self.integration_runner(r)
        if err is not None:
            return False, err
        if not on_runner:
            workspace = env.workspace
            if callable(workspace):
                workspace = workspace()
            missing = await self.verify_delivery_completeness(r, workspace)
            if missing:
                joined = ", ".join(missing)

                def append_incomplete(c: Any) -> None:
                    self.event(
                        c,
                        "",
                        "delivery.incomplete",
                        "交付完整性警告: 以下文件在上游节点产物中产出但未进入交付工作区"
                        "（可能因跨实例接管丢失），请人工核对 MR 是否包含全部交付物: "
                        + joined,
                    )

                await _maybe_await(self.update_run(id, append_incomplete))
        for rc in repositories:
            repo_ctx = with_repository_git(ctx, rc)
            b = (rc.integrate_branch or "").strip()
            w = (rc.work_branch or "").strip()
            if b == "" or w == "":
                continue
            unlock = await lock_integration(self.repo, rc.repository_id)
            conflicts: list[str] = []
            push_direct: Callable[[], Any] | None = None
            try:
                if on_runner:
                    conflicts, err = await self.integrate_on_runner(repo_ctx, runner, r, rc, False)
                    if err is None:
                        async def push_direct_runner(repo_ctx=repo_ctx, runner=runner, r=r, rc=rc) -> None:
                            _c, perr = await self.integrate_on_runner(repo_ctx, runner, r, rc, True)
                            if perr is not None:
                                raise perr if isinstance(perr, BaseException) else RuntimeError(str(perr))

                        push_direct = push_direct_runner
                else:
                    workspace_root = env.workspace
                    if callable(workspace_root):
                        workspace_root = workspace_root()
                    workspace = repository_workspace_path(workspace_root, rc)
                    conflicts, err = await integrate_locally(repo_ctx, r, workspace, rc)
                    if err is None:
                        async def push_direct_local(repo_ctx=repo_ctx, workspace=workspace, b=b) -> None:
                            await git_c(repo_ctx, workspace, "push", "origin", "HEAD:refs/heads/" + b)

                        push_direct = push_direct_local
                if err is None and len(conflicts) > 0:
                    requeue_err = await self.requeue_integration_conflict(
                        id, rc.integrate_branch, conflicts
                    )
                    return requeue_err is None, requeue_err
                if err is None and push_direct is not None:
                    err = await self.merge_work_branch_into_integrate(
                        id, r, rc, w, b, push_direct
                    )
            finally:
                await _maybe_await(unlock())
            if err is not None:
                return False, err
        return False, None

    async def integration_runner(self, r: Any) -> tuple[Any, bool, BaseException | None]:
        default_fn = getattr(self, "default_execution_runner", None)
        runner_id = ""
        if callable(default_fn):
            runner_id = (await _maybe_await(default_fn(r)) or "").strip()
        if runner_id == "" or (
            r.execution_context.workspace_layout
            != getattr(domain_constants, "RunnerWorkspaceLayoutShared", "shared")
        ):
            return None, False, None
        runners = getattr(self.repo, "runners", None)
        runner = None
        fn = getattr(runners, "runner", None)
        if callable(fn):
            try:
                runner = await _maybe_await(fn(runner_id))
            except Exception:
                runner = None
        if runner is None:
            return None, False, RuntimeError(f"执行机器 {runner_id} 不存在")
        return runner, bool(runner_supports_integrate(runner)), None

    async def merge_work_branch_into_integrate(
        self,
        id: str,
        r: Any,
        rc: Any,
        work: str,
        integrate: str,
        push_direct: Callable[[], Any],
    ) -> BaseException | None:
        provider = getattr(rc, "provider", "")
        gongfeng_project_id = (getattr(rc, "gongfeng_project_id", "") or "").strip()
        merge_into_branch = getattr(self, "merge_into_branch", None)
        if not callable(merge_into_branch):
            alt = getattr(self, "MergeIntoBranch", None)
            if callable(alt):
                merge_into_branch = alt
        if (
            provider != getattr(domain_constants, "RepositoryProviderSSH", "ssh")
            and callable(merge_into_branch)
            and gongfeng_project_id != ""
        ):
            title = integrate_mr_title(r, rc, work, integrate)
            description = integrate_mr_description(r, work, integrate)
            ref: Any = None
            err: BaseException | None = None
            try:
                result = await _maybe_await(
                    merge_into_branch(gongfeng_project_id, work, integrate, title, description)
                )
                if isinstance(result, tuple) and len(result) == 2 and (
                    result[1] is None or isinstance(result[1], BaseException)
                ):
                    ref, err = result
                else:
                    ref = result
            except Exception as exc:
                err = exc
            if err is not None:
                message = (
                    f"已推送仓库 {rc.name} 的工作分支 {work}，基线 MR（{work} → {integrate}）"
                    f"自动合并失败（不会直推基线）: {err}"
                )

                def record_failure(c: Any) -> None:
                    self.event(c, "", "mr.auto_merge_failed", message)

                await _maybe_await(self.update_run(id, record_failure))
                return RuntimeError(f"merge integrate MR {work} → {integrate}: {err}")
            ref_text = str(ref or "")

            def record_success(c: Any) -> None:
                self.event(
                    c,
                    "",
                    "integration.succeeded",
                    f"仓库 {rc.name} 已通过 MR {ref_text} 合入 {integrate}（{title}）",
                )

            await _maybe_await(self.update_run(id, record_success))
            return None
        try:
            await push_direct()
        except Exception as exc:
            return RuntimeError(f"push integration branch {integrate}: {exc}")

        def record_direct(c: Any) -> None:
            self.event(
                c,
                "",
                "integration.succeeded",
                "已直推合入 " + integrate + "（未配置 PR 合入集成）",
            )

        await _maybe_await(self.update_run(id, record_direct))
        return None

    async def requeue_integration_conflict(
        self, id: str, target_branch: str, files: list[str]
    ) -> BaseException | None:
        r = await self.repo.runs.run_state(id)
        if r is None:
            return RuntimeError("run not found")
        if (r.repository.integration_reworks or 0) >= MAX_INTEGRATION_REWORKS:
            return RuntimeError(
                f"integration conflict unresolved after {MAX_INTEGRATION_REWORKS} attempts: "
                + ",".join(files)
            )
        wf = r.workflow_snapshot or workflow_for_run(self.repo, r)
        target = integration_repair_node(wf)
        if target == "" or (r.nodes or {}).get(target) is None:
            return RuntimeError("workflow has no repair agent")
        reset = set(descendants(wf, target))
        reset.add(target)
        target_branch = target_branch.strip()
        if target_branch == "":
            target_branch = r.repository.integrate_branch or ""
        feedback = (
            f"合入 {target_branch} 时发生冲突（第 {(r.repository.integration_reworks or 0) + 1}/"
            f"{MAX_INTEGRATION_REWORKS} 次）：{','.join(files)}。"
            "请保留前序需求的有效实现，解决全部 Git 冲突并完成 git add/commit；"
            "下游评审、测试和 MR 会重新执行。"
        )
        stale: list[str] = []

        def mutate(c: Any) -> None:
            stale.clear()
            c.repository.integration_reworks = (c.repository.integration_reworks or 0) + 1
            for n in reset:
                nr = (c.nodes or {}).get(n)
                if nr is None:
                    continue
                stale.append(nr.child_run_id or "")
                nr.status = "pending"
                nr.route_decision = None
                nr.skip_reason = ""
                nr.error = ""
                nr.output = ""
                nr.child_run_id = ""
                nr.finished_at = dt.datetime.min.replace(tzinfo=dt.UTC)
                if n == target:
                    nr.rework_count = (nr.rework_count or 0) + 1
                    nr.feedback = feedback
                else:
                    nr.feedback = ""
            c.status = "running"
            self.event(c, target, "integration.conflict", feedback)
            append_control_telemetry(c, target, "integration.conflict", feedback)

        await _maybe_await(self.update_run(id, mutate))
        for child in stale:
            cancel = getattr(self, "cancel_live_child_runs", None)
            if callable(cancel):
                await _maybe_await(cancel([child]))
        return None

    async def verify_delivery_completeness(self, r: Any, workspace: str) -> list[str]:
        expected: dict[str, dict[str, str]] = {}
        for a in getattr(r, "artifacts", None) or []:
            body = repository_patch_apply_body(a)
            if body == "":
                body = a.content or ""
            if a.name != "repository-patch" or (body or "").strip() == "":
                continue
            dir_name = (a.repository_dir or "").strip()
            bucket = expected.setdefault(dir_name, {})
            for path in patch_new_files(body):
                if path not in bucket or a.node_id == "mr":
                    bucket[path] = a.node_id
        if len(expected) == 0:
            return []
        known_dirs: dict[str, str] = {}
        for rc in run_repository_contexts(r):
            known_dirs[rc.workspace_dir] = repository_workspace_path(workspace, rc)
        missing: list[str] = []
        for dir_name, paths in expected.items():
            repo_workspace = known_dirs.get(dir_name)
            if repo_workspace is None:
                from hhcortex.domain.models import RepositoryContext

                repo_workspace = repository_workspace_path(
                    workspace, RepositoryContext(workspace_dir=dir_name)
                )
            try:
                out = await git_c(Context(), repo_workspace, "ls-tree", "-r", "--name-only", "HEAD")
            except Exception:
                continue
            present = {line.strip() for line in str(out).split("\n") if line.strip() != ""}
            for path, node in paths.items():
                if path in present:
                    continue
                label = path
                if dir_name != "":
                    label = dir_name + "/" + path
                missing.append(f"{label} (produced by {node})")
        missing.sort()
        return missing


async def integrate_locally(
    ctx: Any, r: Any, workspace: str, rc: Any
) -> tuple[list[str], BaseException | None]:
    try:
        await _maybe_await(apply_workspace_git_auth(ctx, workspace))
    except Exception as exc:
        return [], exc
    await ensure_git_identity(ctx, workspace)
    try:
        conflicts = await _maybe_await(
            merge_latest_integration(
                ctx,
                workspace,
                rc.work_branch,
                rc.integrate_branch,
                integration_commit_label(r),
            )
        )
    except Exception as exc:
        return [], exc
    if conflicts:
        return conflicts, None
    try:
        await git_c(ctx, workspace, "push", "origin", rc.work_branch)
    except Exception as exc:
        return [], RuntimeError(f"push work branch {rc.work_branch}: {exc}")
    return [], None


def integrate_mr_title(r: Any, rc: Any, work: str, integrate: str) -> str:
    if getattr(rc, "align_only", False):
        default = (getattr(rc, "default_branch", "") or "").strip()
        if default == "":
            default = work
        return f"HHCortex: 对齐 {default} → {integrate}"
    label = integration_commit_label(r)
    if label == "" or label == "scheduled LOOP work":
        return f"HHCortex: {work} → {integrate}"
    return f"HHCortex: {label} → {integrate}"


def integrate_mr_description(r: Any, work: str, integrate: str) -> str:
    if getattr(r.repository, "align_only", False):
        return (
            "Align the configured main branch into the shared integration baseline.\n\n"
            f"- run: {r.id}\n"
            f"- source: `{work}`\n"
            f"- target: `{integrate}`\n"
        )
    parts = ["Scheduled LOOP merge of an issue work branch into the integration baseline.\n\n"]
    number = getattr(r.execution_context, "issue_number", 0) or 0
    if number > 0:
        parts.append(f"- issue: #{number}\n")
    parts.append(f"- run: {r.id}\n")
    parts.append(f"- source: `{work}`\n")
    parts.append(f"- target: `{integrate}`\n")
    parts.append(
        "\nLOOP report files are excluded from the baseline. The work branch is kept for history.\n"
    )
    return "".join(parts)


def integration_commit_label(r: Any) -> str:
    number = getattr(r.execution_context, "issue_number", 0) or 0
    first_line = (r.input or "").split("\n", 1)[0].strip()
    title = first_line[:72]
    work = (getattr(r.repository, "work_branch", "") or "").strip()
    if number > 0 and title != "":
        return f"issue #{number} {title}"
    if number > 0:
        return f"issue #{number}"
    if work != "":
        return work
    return "scheduled LOOP work"


async def merge_latest_remote(ctx: Any, w: str, branch: str) -> list[str]:
    return await _maybe_await(merge_latest_remote_branch(ctx, w, branch))


def integration_repair_node(w: Any) -> str:
    nodes = list(getattr(w, "nodes", None) or [])
    by = {n.id: n for n in nodes}
    for node in reversed(nodes):
        target_ref = (getattr(node, "reject_to", "") or "").strip()
        target = by.get(target_ref)
        if target is not None and target.type == "agent":
            return target.id
    for pattern in ("fix", "implement", "develop", "repair", "code", "change"):
        for node in nodes:
            if node.type == "agent" and pattern in (node.id or "").lower():
                return node.id
    for node in nodes:
        if node.type == "agent":
            return node.id
    return ""


def patch_new_files(diff: str) -> list[str]:
    if not looks_like_git_diff(diff):
        files: list[str] = []
        for line in (diff or "").split("\n"):
            fields = line.split("\t")
            if len(fields) >= 2 and fields[0] == "A" and fields[1].strip() != "":
                files.append(fields[1])
        return files
    files = []
    current = ""
    for line in (diff or "").split("\n"):
        if line.startswith("diff --git "):
            current = ""
            a = line.find(" a/")
            if a >= 0:
                b = line.find(" b/", a + 1)
                if b > a:
                    current = line[a + 3 : b].strip()
        elif current != "" and line.startswith("new file mode"):
            files.append(current)
            current = ""
    return files


shouldSeedIntegrateBranch = should_seed_integrate_branch
publishIntegrateBranch = publish_integrate_branch
ensureGitIdentity = ensure_git_identity
lockIntegration = lock_integration
integrateLocally = integrate_locally
integrateMRTitle = integrate_mr_title
integrateMRDescription = integrate_mr_description
integrationCommitLabel = integration_commit_label
mergeLatestIntegration = merge_latest_integration
mergeLatestRemoteBranch = merge_latest_remote_branch
integrationRepairNode = integration_repair_node
patchNewFiles = patch_new_files
integrate_scheduled_run = IntegrateMixin.integrate_scheduled_run

__all__ = [
    "INTEGRATION_LOCK_WAIT",
    "MAX_INTEGRATION_REWORKS",
    "IntegrateMixin",
    "ensureGitIdentity",
    "ensure_git_identity",
    "integrateLocally",
    "integrateMRDescription",
    "integrateMRTitle",
    "integrate_locally",
    "integrate_mr_description",
    "integrate_mr_title",
    "integrate_scheduled_run",
    "integrationCommitLabel",
    "integrationRepairNode",
    "integration_commit_label",
    "integration_repair_node",
    "lockIntegration",
    "lock_integration",
    "mergeLatestIntegration",
    "mergeLatestRemoteBranch",
    "merge_latest_integration",
    "merge_latest_remote",
    "merge_latest_remote_branch",
    "patchNewFiles",
    "patch_new_files",
    "publishIntegrateBranch",
    "publish_integrate_branch",
    "shouldSeedIntegrateBranch",
    "should_seed_integrate_branch",
]

_ = (go_quote, posixpath, normalize_integrate_branch, with_ssh_keys)