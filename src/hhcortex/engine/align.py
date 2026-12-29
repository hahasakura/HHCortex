"""Baseline alignment of shared integration branches."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import os
import shutil
import tempfile
from datetime import timedelta
from typing import Any

from hhcortex import locale
from hhcortex.domain.conflict_blocks import extract_conflict_blocks, parse_conflict_markers
from hhcortex.domain.constants import (
    BaselineAlignAgentID,
    BaselineAlignWorkflowID,
    RepositoryProviderSSH,
)
from hhcortex.domain.models import ConflictBlock, RepositoryContext
from hhcortex.domain.mr import normalize_branch_name, same_git_branch
from hhcortex.domain.run import run_repository_contexts
from hhcortex.domain.workflow import normalize_integrate_branch
from hhcortex.gitwork.context import Context
from hhcortex.gitwork.git import c as git_c
from hhcortex.gitwork.http_credentials import HTTPCredential, with_http_credentials, with_http_remote
from hhcortex.gitwork.integrate import ensure_identity, merge_latest_remote_branch
from hhcortex.gitwork.ssh import with_ssh_remote
from hhcortex.gitwork.ssh_remote import is_ssh_reference
from hhcortex.repo.catalog import built_in_executor

__all__ = [
    "AlignConflictError",
    "BaselineAlignAgentID",
    "BaselineAlignWorkflowID",
    "align_integrate_baseline",
    "align_only_run",
    "align_run_waiting_approval",
    "auto_succeed_align_approvals",
    "configure_baseline_align_cli",
    "extract_conflict_blocks",
    "parse_conflict_markers",
    "should_align_integrate",
    "with_repository_git",
    "with_run_git_credentials",
]

_INTEGRATION_LOCK_WAIT = timedelta(minutes=10)
_LOCAL_LOCKS: dict[str, asyncio.Lock] = {}


async def _await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def configure_baseline_align_cli(wf):
    if wf.id != BaselineAlignWorkflowID:
        return wf, None
    executor_id = (os.environ.get("AGENTFLOW_BASELINE_ALIGN_EXECUTOR") or "").strip()
    if executor_id == "":
        return wf, None
    if built_in_executor(executor_id) is None:
        return wf, ValueError(f'AGENTFLOW_BASELINE_ALIGN_EXECUTOR: unsupported executor "{executor_id}"')
    nodes = []
    for node in wf.nodes or []:
        if node.type == "agent" and node.agent_id == BaselineAlignAgentID:
            node = dataclasses.replace(node, executor_id=executor_id)
        nodes.append(node)
    return dataclasses.replace(wf, nodes=nodes), None


class AlignConflictError(Exception):
    """The shared integrate branch and the repository default branch diverged."""

    def __init__(
        self,
        integrate: str = "",
        default: str = "",
        files: list[str] | None = None,
        blocks: list[ConflictBlock] | None = None,
    ) -> None:
        self.integrate = integrate
        self.default = default
        self.files = list(files or [])
        self.blocks = list(blocks or [])
        super().__init__(self._message())

    def _message(self) -> str:
        files = ", ".join(self.files)
        if files == "":
            files = "unknown"
        return (
            f"集成分支 {self.integrate} 与默认分支 {self.default} 存在冲突（{files}）。"
            "已暂停该仓库的定时派发；对齐 Agent 正在自动解决并合入基线，完成后定时任务会继续"
        )

    def __str__(self) -> str:
        return self._message()

    def render_blocks(self, lang: str) -> str:
        if not self.blocks:
            return ""
        parts: list[str] = []
        for blk in self.blocks:
            parts.append(
                locale.text(
                    lang,
                    "\n### 冲突文件 %s\n```text\n<<<<<<< ours（集成分支 %s）\n%s\n=======\n%s\n"
                    ">>>>>>> theirs（默认分支 %s）\n```\n",
                    "\n### Conflicting file %s\n```text\n<<<<<<< ours (integration branch %s)\n%s\n"
                    "=======\n%s\n>>>>>>> theirs (default branch %s)\n```\n",
                )
                % (blk.file, self.integrate, blk.ours, blk.theirs, self.default)
            )
        return "".join(parts)


def align_only_run(r) -> bool:
    if r.workflow_id == BaselineAlignWorkflowID or (
        r.workflow_snapshot is not None and r.workflow_snapshot.id == BaselineAlignWorkflowID
    ):
        return True
    if r.repository is not None and r.repository.align_only:
        return True
    for rc in run_repository_contexts(r):
        if rc.align_only:
            return True
    return False


def align_run_waiting_approval(r) -> bool:
    if not align_only_run(r):
        return False
    snapshot = r.workflow_snapshot
    if snapshot is None:
        return False
    for node in snapshot.nodes or []:
        if node.type != "approval":
            continue
        nr = (r.nodes or {}).get(node.id)
        if nr is not None and nr.status == "waiting_approval":
            return True
    return False


def auto_succeed_align_approvals(r, now) -> bool:
    if r is None or not align_only_run(r):
        return False
    changed = False
    snapshot = r.workflow_snapshot
    if snapshot is None:
        return False
    for node in snapshot.nodes or []:
        if node.type != "approval":
            continue
        nr = (r.nodes or {}).get(node.id)
        if nr is None or nr.status != "waiting_approval":
            continue
        nr.status = "succeeded"
        nr.finished_at = now
        changed = True
    if changed:
        r.status = "running"
    return changed


def should_align_integrate(r: RepositoryContext) -> bool:
    integ = normalize_branch_name(r.integrate_branch)
    default = normalize_branch_name(r.default_branch)
    return integ != "" and default != "" and not same_git_branch(integ, default)


ShouldAlignIntegrate = should_align_integrate


def with_repository_git(ctx: Any, repository: RepositoryContext) -> Context:
    if repository.provider == RepositoryProviderSSH or is_ssh_reference(repository.clone_url):
        return with_ssh_remote(ctx, repository.clone_url)
    return with_http_remote(ctx, repository.clone_url)


def _credential_username(credential) -> str:
    getter = getattr(credential, "git_username", None)
    if callable(getter):
        return getter()
    username = (getattr(credential, "username", "") or "").strip()
    if username:
        return username
    from hhcortex.domain.constants import GitTokenHTTPUser

    return GitTokenHTTPUser


def with_run_git_credentials(ctx: Any, credentials) -> Context:
    hosts: dict[str, HTTPCredential] = {}
    source = getattr(credentials, "git_http_credentials", None) or {}
    for host, credential in source.items():
        hosts[host] = HTTPCredential(
            username=_credential_username(credential),
            token=getattr(credential, "token", "") or "",
        )
    return with_http_credentials(ctx, hosts)


def _resolve_cross_lane(name: str, *fallback_modules: str):
    for module_name in fallback_modules:
        try:
            module = __import__(module_name, fromlist=[name])
        except Exception:
            continue
        fn = getattr(module, name, None)
        if fn is not None:
            return fn
    return None


async def prepare_repository(ctx: Any, workspace: str, repository: RepositoryContext) -> None:
    fn = _resolve_cross_lane(
        "prepare_repository",
        "hhcortex.engine.engine",
        "hhcortex.engine.repository_workspace",
    )
    if fn is None:
        raise RuntimeError("prepare_repository is not available in this build")
    result = fn(ctx, workspace, repository)
    await _await(result)


async def lock_integration(locks: Any, repository_id: str) -> Any:
    if locks is None:
        key = (repository_id or "").strip()
        lock = _LOCAL_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _LOCAL_LOCKS[key] = lock
        await lock.acquire()
        return lock.release
    locker = getattr(locks, "lock_integration", None)
    if locker is None:
        locker = getattr(locks, "LockIntegration", None)
    if locker is None:
        delivery = getattr(locks, "delivery", None)
        if delivery is not None:
            locker = getattr(delivery, "lock_integration", None)
    if locker is None:
        raise RuntimeError("integration locker does not implement lock_integration")
    release = await _await(locker(repository_id, _INTEGRATION_LOCK_WAIT))
    if isinstance(release, tuple):
        release, err = release
        if err is not None:
            raise err if isinstance(err, BaseException) else RuntimeError(str(err))
    return release


async def _release(unlock) -> None:
    if unlock is None:
        return
    await _await(unlock())


def align_integrate_baseline(repository: RepositoryContext, credentials, locks):
    return _align_integrate_baseline(with_run_git_credentials(Context(), credentials), repository, locks)


AlignIntegrateBaseline = align_integrate_baseline


async def _align_integrate_baseline(ctx: Any, repository: RepositoryContext, locks) -> None:
    if not should_align_integrate(repository):
        return
    if (repository.clone_url or "").strip() == "" and (repository.local_path or "").strip() == "":
        return
    directory = tempfile.mkdtemp(prefix="agentflow-align-")
    try:
        work = dataclasses.replace(repository)
        work.work_branch = ""
        work.integrate_branch = normalize_integrate_branch(repository.integrate_branch)
        work.base_branch = work.integrate_branch
        ctx = with_repository_git(ctx, work)
        await prepare_repository(ctx, directory, work)
        unlock = await lock_integration(locks, repository.repository_id)
        try:
            await _await(ensure_identity(ctx, directory))
            conflicts, err = await _call_merge_remote(ctx, directory, work.default_branch)
            if err is not None:
                message = f"merge {work.default_branch} into {work.integrate_branch}: {err}"
                if isinstance(err, BaseException):
                    raise RuntimeError(message) from err
                raise RuntimeError(message)
            if conflicts:
                blocks = extract_conflict_blocks(directory, conflicts)
                try:
                    await git_c(ctx, directory, "merge", "--abort")
                except Exception:
                    pass
                raise AlignConflictError(
                    integrate=work.integrate_branch,
                    default=work.default_branch,
                    files=conflicts,
                    blocks=blocks,
                )
            try:
                await git_c(
                    ctx,
                    directory,
                    "push",
                    "origin",
                    "HEAD:refs/heads/" + work.integrate_branch,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"push aligned integration branch {work.integrate_branch}: {exc}"
                ) from exc
        finally:
            await _release(unlock)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


async def _call_merge_remote(ctx: Any, directory: str, branch: str):
    try:
        result = merge_latest_remote_branch(ctx, directory, branch)
        if inspect.isawaitable(result):
            result = await result
        return result, None
    except Exception as exc:
        return None, exc


class AlignMixin:
    """Mixin for align engine methods (helpers are module-level)."""



