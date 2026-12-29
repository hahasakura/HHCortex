"""Workspace cleanup, sandbox reclamation and orphan settlement."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import time
from typing import Any

from hhcortex.domain.constants import (
    DefaultWorkBranchPrefix,
    FreeCollaborationWorkflowID,
    RunnerTaskActionArchivePreview,
    RunnerTaskCanceled,
    RunnerTaskFailed,
    RunnerWorkspaceOperationReclaim,
)
from hhcortex.domain.models import RunnerWorkspaceFacts, RunnerWorkspaceRequest
from hhcortex.domain.mr import resolve_run_delivery_mrs
from hhcortex.domain.preview import preview_contract_static
from hhcortex.domain.run import (
    run_has_active_node,
    run_is_workspace,
    run_repository_contexts,
)
from hhcortex.domain.user import git_username
from hhcortex.gitwork import (
    HTTPCredential,
    cleanup_local_sop_branch,
    delete_remote_work_branch,
    git_http_remote_endpoint,
    uses_ssh,
    with_http_credentials,
    with_ssh_keys,
)
from hhcortex.repo.errors import WorkspaceInUseError

from ._common import (
    ensure_utc,
    is_zero_time,
    maybe_await,
    repo_call,
    safe_runner_path,
    utcnow,
)
from .conversation_sop import borrows_conversation_workspace
from .conversation_workspace import conversation_workspace_idle_timeout, idle_sop_status
from .git_auth import with_repository_git
from .lifecycle import orphan_settle_status
from .repository_workspace import repository_checkout_remote
from .run_state import is_live_status
from .workspace_checkpoint_stream import workspace_checkpoint_response_error
from .workspace_owner import shares_workspace, workspace_run_id

_log = logging.getLogger(__name__)

# A run can keep its workspace for a retry, a human decision, or another
# checkpoint attempt. Idle containers can be recreated over that checkout
# when it is next used.
IDLE_TERMINAL_RUN_CONTAINER_TTL = dt.timedelta(minutes=30)
IDLE_WAITING_RUN_CONTAINER_TTL = dt.timedelta(hours=2)

SANDBOX_SWEEP_INTERVAL = 20.0
WORKSPACE_RECLAIM_REQUEST_TIMEOUT = 30.0
CANCEL_BRANCH_CLEANUP_TIMEOUT = 15.0


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _aware(value: Any) -> Any:
    return ensure_utc(value)


def _before(a: Any, b: Any) -> bool:
    """Compare timestamps, treating None or zero as the zero time."""
    a = _aware(a)
    b = _aware(b)
    if b is None:
        return False
    if a is None:
        return True
    return a < b


def _after(a: Any, b: Any) -> bool:
    a = _aware(a)
    b = _aware(b)
    if a is None:
        return False
    if b is None:
        return True
    return a > b


def _add(value: Any, delta: dt.timedelta) -> Any:
    value = _aware(value)
    if value is None:
        return None
    return value + delta


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    if isinstance(ctx, dict):
        if ctx.get("cancelled"):
            return True
    for name in ("is_cancelled", "cancelled"):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                return bool(attr())
            except Exception:
                return False
        if attr is True:
            return True
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            return False
    return False


async def _maybe(coro: Any) -> Any:
    return await maybe_await(coro)


def _env_counter(env: Any, name: str) -> int:
    value = getattr(env, name, 0)
    for method_name in ("load", "Load"):
        fn = getattr(value, method_name, None)
        if callable(fn):
            try:
                value = fn()
            except Exception:
                value = 0
            break
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 1 if value else 0


def _split_result(value: Any, default: Any = None) -> tuple[Any, BaseException | None]:
    """Split a ``(value, err)`` tuple from sync/async repo or runtime helpers."""
    if isinstance(value, tuple) and len(value) == 2:
        return value[0], value[1]
    return value, default


def _looks_like_run_id(value: Any) -> bool:
    return value is not None and bool(getattr(value, "id", "") or "")


def run_container_idle(run: Any, now: Any) -> bool:
    if (
        not is_zero_time(getattr(run, "workspace_cleaned_at", None))
        or _before(now, getattr(run, "workspace_cleanup_not_before", None))
        or run_has_active_node(run)
    ):
        return False
    status = getattr(run, "status", "") or ""
    updated = getattr(run, "updated_at", None)
    if status in ("succeeded", "failed", "cancelled"):
        return not _after(updated, _add(now, -IDLE_TERMINAL_RUN_CONTAINER_TTL))
    if status == "waiting":
        return not _after(updated, _add(now, -IDLE_WAITING_RUN_CONTAINER_TTL))
    return False


RunContainerIdle = run_container_idle
WorkspaceRunID = workspace_run_id


class WorkspaceCleanupMixin:
    """Engine methods for workspace cleanup."""

    async def run_workspace(self, run_id: str) -> str:
        if self.sandboxes is None:
            return ""
        run = None
        try:
            run = await repo_call(self.repo, "run_state", run_id, domain="runs")
        except Exception:
            run = None
        if run is not None and _looks_like_run_id(run):
            return self.sandboxes.run_workspace(workspace_run_id(run))
        return self.sandboxes.run_workspace(run_id)

    RunWorkspace = run_workspace

    def run_workspace_facts(self, run_id: str) -> tuple[Any, bool]:
        with self.run_env_mu:
            facts = self.workspace_facts.get(run_id) if self.workspace_facts is not None else None
            ok = self.workspace_facts is not None and run_id in self.workspace_facts
        if not ok:
            return RunnerWorkspaceFacts(), False
        return facts, True

    RunWorkspaceFacts = run_workspace_facts

    async def queue_preview_archive(self, run: Any, spec: Any) -> None:
        await maybe_await(self.queue_runner_preview_archive(run, spec))

    QueuePreviewArchive = queue_preview_archive

    async def cancel_preview_archive(self, run_id: str) -> None:
        try:
            tasks = await repo_call(
                self.repo, "active_runner_tasks_for_run", run_id, domain="runners"
            )
        except Exception as err:
            _log.warning("list preview archive tasks %s: %s", run_id, err)
            return
        now = utcnow()
        for task in tasks or []:
            if getattr(task, "action", "") != RunnerTaskActionArchivePreview:
                continue
            try:
                await repo_call(self.repo, "cancel_runner_task", task.id, now, domain="runners")
            except Exception as err:
                _log.warning("cancel preview archive %s: %s", task.id, err)
                continue
            self.notify_runner_task_changed(task.id)
            updated = None
            try:
                updated = await repo_call(self.repo, "runner_task", task.id, domain="runners")
            except Exception:
                updated = None
            if updated is not None:
                self.notify_runner_control(
                    getattr(updated, "lease_owner", "") or "",
                    updated.id,
                    getattr(updated, "desired_state", "") or "",
                )

    CancelPreviewArchive = cancel_preview_archive

    async def release_workspace(self, run_id: str) -> None:
        await maybe_await(self.cleanup_run_workspace(run_id))

    ReleaseWorkspace = release_workspace

    async def sandbox_sweep(self, ctx: Any = None) -> None:
        deadline = time.monotonic() + SANDBOX_SWEEP_INTERVAL
        try:
            while True:
                if _ctx_cancelled(ctx):
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(remaining, 0.25))
            # Ticker tick.
            self._sweep_tick_checkpoint_transfers()
            if self.preview is not None:
                try:
                    await maybe_await(self.recover_built_preview_archives())
                    await maybe_await(self.recover_missing_preview_finalizers())
                    reconcile = getattr(self.preview, "reconcile", None)
                    if callable(reconcile):
                        await maybe_await(reconcile())
                except Exception as exc:
                    _log.warning("sandbox sweep preview reconcile: %s", exc)
            try:
                await maybe_await(self.reconcile_terminal_workspace_cleanup())
                await maybe_await(self.reclaim_sandboxes())
            except Exception as exc:
                _log.warning("sandbox sweep tick: %s", exc)
            deadline = time.monotonic() + SANDBOX_SWEEP_INTERVAL
        except asyncio.CancelledError:
            self._close_checkpoint_transfers()
            raise
        finally:
            if _ctx_cancelled(ctx):
                self._close_checkpoint_transfers()

    SandboxSweep = sandbox_sweep

    def _sweep_tick_checkpoint_transfers(self) -> None:
        transfers = getattr(self, "checkpoint_transfers", None)
        if transfers is None:
            return
        sweep = getattr(transfers, "sweep", None)
        if callable(sweep):
            try:
                sweep(time.time())
            except Exception as exc:
                _log.warning("checkpoint transfer sweep: %s", exc)

    def _close_checkpoint_transfers(self) -> None:
        transfers = getattr(self, "checkpoint_transfers", None)
        if transfers is None:
            return
        close = getattr(transfers, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    async def reconcile_terminal_workspace_cleanup(self) -> None:
        now = utcnow()
        seen: set[str] = set()

        async def visit(run: Any) -> None:
            run_id = getattr(run, "id", "") or ""
            if run_id in seen:
                return
            seen.add(run_id)
            if is_zero_time(getattr(run, "workspace_cleaned_at", None)):
                try:
                    run = await repo_call(self.repo, "run_with_nodes", run_id, domain="runs")
                except Exception:
                    return
                if run is None or not (getattr(run, "id", "") or ""):
                    return
            await maybe_await(self.cleanup_workspace(run, now))

        try:
            terminal_runs = await repo_call(
                self.repo, "terminal_workspace_cleanup_runs", domain="runs"
            )
        except Exception as err:
            _log.warning("list terminal workspace cleanup runs: %s", err)
            terminal_runs = None
        for run in terminal_runs or []:
            await visit(run)
        try:
            checkpoint_ids = await repo_call(
                self.repo, "checkpoint_workspace_run_ids", domain="runs"
            )
        except Exception as err:
            _log.warning("list checkpoint workspace runs: %s", err)
            checkpoint_ids = None
        from hhcortex.domain.models import Run

        for run_id in checkpoint_ids or []:
            await visit(Run(id=run_id))
        try:
            idle_runs = await repo_call(
                self.repo,
                "idle_reclaimable_sop_runs",
                _add(now, -conversation_workspace_idle_timeout()),
                domain="runs",
            )
        except Exception as err:
            _log.warning("list idle reclaimable SOP runs: %s", err)
            idle_runs = None
        for run in idle_runs or []:
            await visit(run)
        try:
            cleaned_runs = await repo_call(
                self.repo, "cleaned_sop_runs_holding_admission", domain="runs"
            )
        except Exception as err:
            _log.warning("list cleaned SOP runs holding admission: %s", err)
            cleaned_runs = None
        for run in cleaned_runs or []:
            await visit(run)

    ReconcileTerminalWorkspaceCleanup = reconcile_terminal_workspace_cleanup

    # recoverBuiltPreviewArchives covers a finished preview build that never
    # wrote a preview row: the run is still waiting on a later gate, or the
    # process restarted before the archive was queued. It runs before the
    # succeeded-run sweep so a runner workspace is not judged from the empty
    # control-plane checkout and then skipped.
    async def recover_built_preview_archives(self) -> None:
        if self.preview is None:
            return
        try:
            run_ids = await repo_call(self.repo, "runs_awaiting_built_preview", domain="runs")
        except Exception as err:
            _log.warning("list runs awaiting built preview: %s", err)
            return
        for run_id in run_ids or []:
            try:
                run = await repo_call(self.repo, "run_state", run_id, domain="runs")
            except Exception:
                run = None
            if (
                run is None
                or not preview_contract_static(getattr(getattr(run, "workflow_snapshot", None), "preview", None))
                or not is_zero_time(getattr(run, "workspace_cleaned_at", None))
            ):
                continue
            try:
                existing = await repo_call(self.repo, "preview_by_run", run.id, domain="previews")
            except Exception:
                existing = None
            if existing is not None:
                continue
            try:
                await maybe_await(self.preview.archive_built_preview(run))
            except Exception:
                pass

    RecoverBuiltPreviewArchives = recover_built_preview_archives

    # recoverMissingPreviewFinalizers covers the crash window after a run is
    # persisted as succeeded but before BeginFinalization wrote the preview row
    # and cleanup hold. Sweep must run this before terminal workspace cleanup.
    async def recover_missing_preview_finalizers(self) -> None:
        if self.preview is None:
            return
        try:
            runs = await repo_call(self.repo, "terminal_workspace_cleanup_runs", domain="runs")
        except Exception as err:
            _log.warning("list terminal runs for preview finalizers: %s", err)
            return
        for run in runs or []:
            if (getattr(run, "status", "") or "") != "succeeded" or not is_zero_time(
                getattr(run, "workspace_cleaned_at", None)
            ):
                continue
            if not preview_contract_static(getattr(getattr(run, "workflow_snapshot", None), "preview", None)):
                continue
            try:
                existing = await repo_call(self.repo, "preview_by_run", run.id, domain="previews")
            except Exception:
                existing = None
            if existing is not None:
                continue
            try:
                await maybe_await(self.preview.begin_finalization(run))
            except Exception:
                pass

    RecoverMissingPreviewFinalizers = recover_missing_preview_finalizers

    async def cleanup_run_workspace(self, run_id: str) -> None:
        try:
            run = await repo_call(self.repo, "run_state", run_id, domain="runs")
        except Exception:
            run = None
        if run is None:
            return
        await maybe_await(self.cleanup_workspace(run, utcnow()))

    CleanupRunWorkspace = cleanup_run_workspace

    async def cleanup_workspace(self, run: Any, now: Any) -> None:
        status = getattr(run, "status", "") or ""
        if status in ("running", "queued"):
            return
        runner_id = await maybe_await(self.default_execution_runner(run))
        if not is_zero_time(getattr(run, "workspace_cleaned_at", None)):
            # A checkpoint claim marks the workspace before its files are
            # removed. Only its lease holder may release the slot while cleanup
            # is in flight.
            try:
                meta = await repo_call(self.repo, "workspace_checkpoint", run.id, domain="runs")
            except Exception:
                meta = None
            if (
                meta is not None
                and getattr(meta, "lease_until", None) is not None
                and _after(meta.lease_until, now)
            ):
                return
            if runner_id != "":
                task_id = "rt-cleanup-" + safe_runner_path(run.id)
                try:
                    task = await repo_call(self.repo, "runner_task", task_id, domain="runners")
                except Exception:
                    task = None
                runner_exists = False
                try:
                    runner_exists = (
                        await repo_call(self.repo, "runner", runner_id, domain="runners")
                    ) is not None
                except Exception:
                    runner_exists = False
                exists = task is not None
                # Deregistration removes the workspace itself. A registered
                # Runner with a missing or failed cleanup task needs another
                # cleanup pass.
                if (not exists and runner_exists) or (
                    task is not None
                    and getattr(task, "status", "") in (RunnerTaskFailed, RunnerTaskCanceled)
                ):
                    try:
                        await repo_call(
                            self.repo,
                            "reset_settled_run_workspace_cleanup",
                            run.id,
                            getattr(run, "workspace_cleaned_at", None),
                            now,
                            domain="runs",
                        )
                    except Exception as err:
                        _log.warning("reset failed Runner workspace cleanup %s: %s", run.id, err)
                    return
            if (
                runner_id == ""
                and not await maybe_await(self.foreign_workspace_bind(run))
                and status in ("succeeded", "cancelled")
            ):
                if self.sandboxes is not None:
                    try:
                        err = await maybe_await(self.sandboxes.discard_run_dependency_cache(run.id))
                    except Exception as exc:
                        err = exc
                    if err is not None:
                        _log.warning("remove dependency cache for %s: %s", run.id, err)
            await maybe_await(self.release_cleaned_run_admission(run, ""))
            return
        if (
            borrows_conversation_workspace(run)
            and shares_workspace(run)
            and idle_sop_status(run)
        ):
            if (
                (getattr(run, "admission_state", "") or "") in ("released", "unstarted")
                or _before(now, _add(getattr(run, "updated_at", None), conversation_workspace_idle_timeout()))
                or _before(now, getattr(run, "workspace_cleanup_not_before", None))
                or not await maybe_await(self.sop_workspace_tree_idle(run))
            ):
                return
            try:
                released = bool(
                    await repo_call(
                        self.repo,
                        "release_idle_borrowed_sop_admission",
                        run.id,
                        int(getattr(run, "revision", 0) or 0),
                        now,
                        domain="runs",
                    )
                )
            except Exception as err:
                _log.warning("release borrowed LOOP admission %s: %s", run.id, err)
                return
            if released:
                await maybe_await(self.publish(run.id))
                self.wake_run_claim_loop()
            return
        claimed_result = await maybe_await(self.claim_idle_conversation_workspace(run, now))
        managed, checkpoint_claimed, release_checkpoint, checkpoint_err = claimed_result
        try:
            if checkpoint_err is not None:
                _log.warning("preserve workspace %s: %s", run.id, checkpoint_err)
                return
            if managed and not checkpoint_claimed:
                return
            claimed = bool(checkpoint_claimed)
            if not managed:
                try:
                    claimed = bool(
                        await repo_call(
                            self.repo, "claim_run_workspace_cleanup", run.id, now, domain="runs"
                        )
                    )
                except Exception as err:
                    _log.warning("claim workspace cleanup %s: %s", run.id, err)
                    return
            if not claimed:
                return

            async def reset(cleanup_err: Any) -> None:
                _log.warning("cleanup workspace %s: %s", run.id, cleanup_err)
                try:
                    await repo_call(
                        self.repo, "reset_run_workspace_cleanup", run.id, domain="runs"
                    )
                except Exception as reset_err:
                    _log.warning("reset workspace cleanup %s: %s", run.id, reset_err)

            if (
                runner_id == ""
                and not shares_workspace(run)
                and await maybe_await(self.foreign_workspace_bind(run))
            ):
                if not checkpoint_claimed:
                    await reset(
                        RuntimeError(
                            f"workspace belongs to {getattr(run, 'workspace_host', '')}:"
                            f"{getattr(run, 'workspace_root', '')}"
                        )
                    )
                    return
                try:
                    meta = await repo_call(self.repo, "workspace_checkpoint", run.id, domain="runs")
                except Exception:
                    meta = None
                lease_token = getattr(meta, "lease_token", "") if meta is not None else ""
                lease_token = lease_token or ""
                request = RunnerWorkspaceRequest(
                    run_id=run.id,
                    operation=RunnerWorkspaceOperationReclaim,
                    checkpoint_lease=lease_token,
                )
                try:
                    response, err = _split_result(
                        await asyncio.wait_for(
                            maybe_await(self.request_workspace_checkpoint(None, run, request)),
                            timeout=WORKSPACE_RECLAIM_REQUEST_TIMEOUT,
                        )
                    )
                except TimeoutError:
                    response, err = None, RuntimeError("context deadline exceeded")
                except Exception as exc:
                    response, err = None, exc
                if err is None:
                    err = workspace_checkpoint_response_error(response)
                # The Worker may have removed the checkout before the reply failed.
                if err is not None:
                    try:
                        missing = bool(
                            await maybe_await(self.worker_workspace_missing(None, run, lease_token))
                        )
                    except Exception:
                        missing = False
                    if not missing:
                        await reset(err)
                        return
            else:
                retain_cache = checkpoint_claimed and status not in ("succeeded", "cancelled")
                err = await maybe_await(self.reclaim_local_run_workspace(run.id, retain_cache))
                if err is not None:
                    await reset(err)
                    return
                if runner_id != "":
                    try:
                        await maybe_await(self.queue_runner_run_cleanup(run))
                    except Exception as exc:
                        await reset(exc)
                        return
            if status == "cancelled":
                await maybe_await(self.cleanup_cancelled_run_branches(run))
            message = ""
            if idle_sop_status(run):
                message = "工作区已达到空闲时限，已归档回收并释放运行名额"
            await maybe_await(self.release_cleaned_run_admission(run, message))
            _log.info("cleaned workspace %s", run.id)
        finally:
            if release_checkpoint is not None:
                try:
                    await maybe_await(release_checkpoint())
                except Exception:
                    pass

    CleanupWorkspace = cleanup_workspace

    async def cleanup_cancelled_run_branches(self, run: Any) -> None:
        if len(resolve_run_delivery_mrs(run, None)) > 0:
            return
        deadline = time.monotonic() + CANCEL_BRANCH_CLEANUP_TIMEOUT

        async def run_with_deadline(fn: Any, *args: Any) -> Any:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("context deadline exceeded")
            return await asyncio.wait_for(maybe_await(fn(*args)), timeout=remaining)

        shared = shares_workspace(run)
        owner_root = ""
        if shared:
            if self.sandboxes is not None:
                owner_root = self.sandboxes.run_workspace(workspace_run_id(run))
            if owner_root == "":
                _host, owner_root = await maybe_await(self.workspace_bind(run))
        ec = getattr(run, "execution_context", None)
        user_id = int(getattr(ec, "responsible_user_id", 0) or 0)
        for rc in run_repository_contexts(run):
            branch = (getattr(rc, "work_branch", "") or "").strip()
            base_branch = getattr(rc, "base_branch", "") or ""
            if (
                branch == ""
                or bool(getattr(rc, "read_only", False))
                or bool(getattr(rc, "require_existing_work_branch", False))
                or branch == base_branch.strip()
            ):
                continue
            if not bool(getattr(rc, "create_new_work_branch", False)) and not branch.startswith(
                DefaultWorkBranchPrefix
            ):
                continue
            if shared and owner_root != "":
                directory = owner_root
                sub = (getattr(rc, "workspace_dir", "") or "").strip()
                if sub != "":
                    directory = os.path.join(owner_root, sub)
                try:
                    os.stat(os.path.join(directory, ".git"))
                    has_git = True
                except OSError:
                    has_git = False
                if has_git:
                    try:
                        deleted = bool(
                            await run_with_deadline(
                                cleanup_local_sop_branch, None, directory, branch, base_branch
                            )
                        )
                    except Exception as err:
                        _log.warning(
                            "cleanup cancelled local branch %s in %s: %s",
                            branch,
                            directory,
                            err,
                        )
                    else:
                        if deleted:
                            _log.info("cleaned cancelled local branch %s in %s", branch, directory)
            remote = repository_checkout_remote(rc)
            if remote == "":
                continue
            git_ctx = await maybe_await(
                self.git_context_for_repository(None, user_id, rc, remote)
            )
            try:
                deleted = bool(
                    await run_with_deadline(delete_remote_work_branch, git_ctx, remote, branch)
                )
            except Exception as err:
                _log.warning(
                    "cleanup cancelled remote branch %s on %s: %s",
                    branch,
                    getattr(rc, "name", "") or "",
                    err,
                )
            else:
                if deleted:
                    _log.info(
                        "cleaned cancelled remote branch %s on %s",
                        branch,
                        getattr(rc, "name", "") or "",
                    )

    CleanupCancelledRunBranches = cleanup_cancelled_run_branches

    async def _platform_git_http_host_authorized(self, authority: str) -> bool:
        repo = self.repo
        holders = (
            getattr(repo, "git_http_hosts", None),
            getattr(getattr(repo, "users", None), "git_http_hosts", None),
            getattr(repo, "users", None),
            repo,
        )
        for holder in holders:
            if holder is None:
                continue
            fn = getattr(holder, "platform_git_http_host_authorized", None)
            if callable(fn):
                return bool(await maybe_await(fn(authority)))
        return False

    async def git_context_for_repository(
        self, ctx: Any, user_id: int, repository: Any, remote: str
    ) -> Any:
        ctx = with_repository_git(ctx, repository)
        if uses_ssh(ctx):
            keys: Any = {}
            try:
                keys = await repo_call(
                    self.repo, "git_ssh_keys_for_remotes", user_id, [remote], domain="users"
                )
            except Exception:
                keys = {}
            known_hosts = getattr(self, "with_ssh_known_hosts", None)
            if callable(known_hosts):
                try:
                    ctx = await maybe_await(known_hosts(ctx))
                except Exception:
                    pass
            return with_ssh_keys(ctx, keys or {})
        endpoint, ok = git_http_remote_endpoint(remote)
        if ok:
            if endpoint.scheme == "http":
                try:
                    allowed = await self._platform_git_http_host_authorized(endpoint.authority)
                except Exception:
                    return ctx
                if not allowed:
                    return ctx
            scope_fn = getattr(endpoint, "scope", None)
            if callable(scope_fn):
                scope = scope_fn()
            elif endpoint.scheme == "http":
                scope = f"{endpoint.scheme}://{endpoint.authority}"
            else:
                scope = endpoint.authority
            credential = None
            try:
                credential = await repo_call(
                    self.repo, "git_http_credential_for_host", user_id, scope, domain="users"
                )
            except Exception:
                credential = None
            if credential is not None:
                return with_http_credentials(
                    ctx,
                    {
                        scope: HTTPCredential(
                            username=git_username(credential),
                            token=getattr(credential, "token", "") or "",
                        )
                    },
                )
        return ctx

    GitContextForRepository = git_context_for_repository

    async def reclaim_local_run_workspace(
        self, run_id: str, retain_cache: bool
    ) -> BaseException | None:
        remove_workspace = None
        if self.sandboxes is not None:
            remove_workspace = self.sandboxes.recycle_run if retain_cache else self.sandboxes.destroy_run
        try:
            err = await maybe_await(self.close_run_environment(run_id, remove_workspace))
        except Exception as exc:
            return exc
        if err is not None:
            return err
        if self.sandboxes is None:
            return None
        # The sandbox manager skips directories still locked by another process.
        # A skipped directory has not finished reclamation yet.
        try:
            os.lstat(self.sandboxes.run_workspace(run_id))
        except FileNotFoundError:
            return None
        except OSError as exc:
            return exc
        return WorkspaceInUseError()

    ReclaimLocalRunWorkspace = reclaim_local_run_workspace

    async def release_cleaned_run_admission(self, run: Any, message: str) -> None:
        ec = getattr(run, "execution_context", None)
        if (
            run_is_workspace(run)
            or (getattr(run, "workflow_id", "") or "") == FreeCollaborationWorkflowID
            or (getattr(ec, "parent_run_id", "") or "") != ""
            or (getattr(run, "admission_state", "") or "") in ("released", "unstarted")
        ):
            return
        try:
            released = bool(
                await repo_call(
                    self.repo, "release_cleaned_run_admission", run.id, message, domain="runs"
                )
            )
        except Exception as err:
            _log.warning("release cleaned run admission %s: %s", run.id, err)
            return
        if released:
            await maybe_await(self.publish(run.id))
            self.wake_run_claim_loop()

    ReleaseCleanedRunAdmission = release_cleaned_run_admission

    async def live_sandbox_run_ids(self) -> list[str]:
        try:
            ids = list(
                await repo_call(self.repo, "live_sandbox_run_ids", domain="runs") or []
            )
        except Exception:
            ids = []
        seen: dict[str, bool] = {}
        for run_id in ids:
            seen[run_id] = True
        # A not-yet-reclaimed managed workspace, including one with a failed
        # save, stays protected from the lower-level orphan directory/container
        # sweeps.
        try:
            sessions = await repo_call(
                self.repo, "list_shared_assistant_sessions", domain="assistant"
            )
        except Exception:
            sessions = None
        for session in sessions or []:
            session_run_id = getattr(session, "run_id", "") or ""
            if seen.get(session_run_id):
                continue
            try:
                run = await repo_call(self.repo, "run_state", session_run_id, domain="runs")
            except Exception:
                run = None
            if run is not None and is_zero_time(getattr(run, "workspace_cleaned_at", None)):
                ids.append(run.id)
                seen[run.id] = True
        try:
            checkpoint_ids = await repo_call(
                self.repo, "checkpoint_workspace_run_ids", domain="runs"
            )
        except Exception:
            checkpoint_ids = None
        for run_id in checkpoint_ids or []:
            if not seen.get(run_id):
                try:
                    run = await repo_call(self.repo, "run_state", run_id, domain="runs")
                except Exception:
                    run = None
                if run is not None and is_zero_time(getattr(run, "workspace_cleaned_at", None)):
                    ids.append(run_id)
                    seen[run_id] = True
        return ids

    LiveSandboxRunIDs = live_sandbox_run_ids

    # SupersedeIssueRuns releases the sandbox containers of an issue's earlier
    # settled runs once a new dispatch has replaced them.
    #
    # Re-dispatching from scratch is not a retry: it allocates a new run ID and
    # a new container, and never touches the old one. The old run stays failed,
    # and failed runs deliberately keep their workspace so they can be retried —
    # which also kept their container alive indefinitely, each holding a writable
    # layer that had grown to gigabytes. The workspace is left in place so the
    # previous attempt can still be inspected; only the container is reclaimable.
    async def supersede_issue_runs(self, issue_id: str, keep_run_id: str) -> None:
        if not self.executes():
            return
        try:
            kept = await repo_call(self.repo, "run_state", keep_run_id, domain="runs")
        except Exception:
            kept = None
        kept_found = kept is not None
        try:
            run_ids = await repo_call(
                self.repo, "superseded_issue_run_ids", issue_id, keep_run_id, domain="runs"
            )
        except Exception:
            run_ids = None
        for run_id in run_ids or []:
            try:
                run = await repo_call(self.repo, "run_state", run_id, domain="runs")
            except Exception:
                run = None
            if run is None or await maybe_await(self.foreign_workspace_bind(run)):
                continue
            # Another LOOP of the same issue does not replace this run; it may still be retried.
            if kept_found and (getattr(run, "workflow_id", "") or "") != (
                getattr(kept, "workflow_id", "") or ""
            ):
                continue
            try:
                err = await maybe_await(self.release_run_environment(run_id, False))
            except Exception as exc:
                err = exc
            if err is not None:
                _log.warning("supersede run sandbox %s: %s", run_id, err)
            if self.sandboxes is not None:
                try:
                    await maybe_await(self.sandboxes.discard_run_container(None, run_id))
                except Exception:
                    pass

    SupersedeIssueRuns = supersede_issue_runs

    async def destroy_sandbox(self, run_id: str) -> None:
        try:
            err = await maybe_await(self.release_run_environment(run_id, True))
        except Exception as exc:
            err = exc
        if err is not None:
            _log.warning("destroy sandbox %s: %s", run_id, err)

    DestroySandbox = destroy_sandbox

    # DeleteRun removes a settled run only after its local execution environment
    # has been destroyed and any runner-owned workspace cleanup has been durably
    # queued. Failed runs normally keep their workspace for retry; an explicit
    # delete must therefore clean both hosts.
    async def delete_run(self, run_id: str) -> None:
        try:
            run = await repo_call(self.repo, "run_state", run_id, domain="runs")
        except Exception:
            run = None
        if run is None:
            raise LookupError("run not found")
        status = getattr(run, "status", "") or ""
        if status in ("running", "waiting", "queued"):
            raise ValueError(f"run {run_id} is {status}: cancel it before deleting")
        if run_has_active_node(run):
            raise ValueError(f"运行 {run_id} 仍有未结束的节点，请先停止后再删除")
        if run_is_workspace(run):
            try:
                in_use = bool(
                    await repo_call(self.repo, "has_workspace_sop_runs", run.id, domain="runs")
                )
            except Exception as err:
                raise err
            if in_use:
                raise WorkspaceInUseError(
                    f"工作区仍有关联的 LOOP 运行：{WorkspaceInUseError.DEFAULT_MESSAGE}"
                )
        token = await maybe_await(self.begin_workspace_use_after_cleanup(None, run_id))
        try:
            active = getattr(self, "workspace_active", None)
            if active is None:
                active = getattr(self, "WorkspaceActive", None)
            if (active is not None and await maybe_await(active(run))) or await maybe_await(
                self.conversation_generation_running(run)
            ):
                raise ValueError("工作区仍在使用，请先停止")
            run = await maybe_await(self.claim_settled_workspace_deletion(run, token))
            # Preserve the terminal outcome on the durable Task before removing
            # the Run. Otherwise a later task sync can only see a dangling RunID
            # and has no way to distinguish a deleted success/failure from a
            # deleted cancellation.
            await maybe_await(self.settle_deleted_run_tasks(run))
            if self.preview is not None:
                try:
                    await maybe_await(self.preview.delete_for_run(run_id))
                except Exception as exc:
                    raise RuntimeError(f"delete run preview: {exc}") from exc
            try:
                await maybe_await(self.queue_runner_run_cleanup(run))
            except Exception as exc:
                raise RuntimeError(f"queue runner workspace cleanup: {exc}") from exc
            try:
                err = await maybe_await(self.release_run_environment(run_id, True))
            except Exception as exc:
                err = exc
            if err is not None:
                raise RuntimeError(f"destroy run sandbox: {err}")
            try:
                await repo_call(self.repo, "delete_run", run_id, domain="runs")
            except Exception as err:
                raise err
            if (
                (getattr(run, "admission_state", "") or "") == "held"
                and (getattr(getattr(run, "execution_context", None), "parent_run_id", "") or "") == ""
                and not run_is_workspace(run)
            ):
                await maybe_await(self.promote_queued_runs_async())
        finally:
            try:
                await maybe_await(
                    repo_call(
                        self.repo,
                        "finish_workspace_use",
                        run_id,
                        token,
                        utcnow(),
                        None,
                        "",
                        domain="runs",
                    )
                )
            except Exception:
                pass

    DeleteRun = delete_run

    async def claim_settled_workspace_deletion(self, run: Any, token: str) -> Any:
        # Cancellation may publish the terminal status before the worker's last
        # metadata write. Read the latest revision under the workspace lease,
        # but stop if a retry or another action has moved the run past this
        # outcome.
        previous_revision = -1
        for _attempt in range(3):
            try:
                current = await repo_call(self.repo, "run_state", run.id, domain="runs")
            except Exception as err:
                raise err
            if (
                current is None
                or (getattr(current, "status", "") or "") != (getattr(run, "status", "") or "")
                or int(getattr(current, "generation", 0) or 0)
                != int(getattr(run, "generation", 0) or 0)
                or run_has_active_node(current)
                or int(getattr(current, "revision", 0) or 0) == previous_revision
            ):
                break
            revision = int(getattr(current, "revision", 0) or 0)
            try:
                await maybe_await(
                    repo_call(
                        self.repo,
                        "claim_workspace_deletion",
                        run.id,
                        token,
                        revision,
                        int(getattr(current, "generation", 0) or 0),
                        utcnow(),
                        domain="runs",
                    )
                )
            except WorkspaceInUseError:
                previous_revision = revision
                continue
            return current
        raise WorkspaceInUseError()

    ClaimSettledWorkspaceDeletion = claim_settled_workspace_deletion

    async def settle_deleted_run_tasks(self, run: Any) -> None:
        status = {
            "succeeded": "completed",
            "failed": "failed",
            "cancelled": "cancelled",
        }.get(getattr(run, "status", "") or "", "")
        if status == "":
            return
        ec = getattr(run, "execution_context", None)
        context_task_id = (getattr(ec, "task_id", "") or "").strip()
        try:
            tasks = await repo_call(self.repo, "tasks", domain="tasks")
        except Exception as err:
            raise err
        for task in tasks or []:
            if (getattr(task, "run_id", "") or "") != run.id and (
                context_task_id == "" or (getattr(task, "id", "") or "") != context_task_id
            ):
                continue
            if (getattr(task, "status", "") or "") == status:
                continue
            try:
                await repo_call(self.repo, "update_task_status", task, status, domain="tasks")
            except Exception as err:
                raise RuntimeError(
                    f"settle task {getattr(task, 'id', '')} before deleting run {run.id}: {err}"
                ) from err

    SettleDeletedRunTasks = settle_deleted_run_tasks

    async def reclaim_sandboxes(self, ctx: Any = None) -> None:
        if self.sandboxes is None:
            return
        live = await maybe_await(self.live_sandbox_run_ids())
        try:
            err = await maybe_await(self.sandboxes.reclaim_dependency_caches(live, time.time()))
        except Exception as exc:
            err = exc
        if err is not None:
            _log.warning("reclaim sandbox dependency caches: %s", err)
        try:
            n, err = _split_result(await maybe_await(self.sandboxes.reclaim_except(live)))
        except Exception as exc:
            n, err = 0, exc
        if err is not None:
            _log.warning("reclaim sandboxes: %s", err)
        elif int(n or 0) > 0:
            _log.info("reclaimed %d finished sandbox workspace(s)", int(n))
        # Containers outlive the directory sweep above: a run whose workspace
        # was already reclaimed, or one deleted outright, still has a container
        # holding gigabytes of writable layer that only an explicit docker rm
        # can release.
        try:
            containers, err = _split_result(
                await maybe_await(self.sandboxes.reclaim_docker_sandboxes(None, live))
            )
        except Exception as exc:
            containers, err = 0, exc
        if err is not None:
            _log.warning("reclaim docker sandboxes: %s", err)
            return
        if int(containers or 0) > 0:
            _log.info("reclaimed %d finished sandbox container(s)", int(containers))
        idle = await maybe_await(self.discard_idle_run_containers(None, utcnow()))
        if int(idle or 0) > 0:
            _log.info("discarded %d idle run environment(s)", int(idle))
        try:
            live_dockerfiles = await repo_call(self.repo, "live_sandbox_dockerfiles", domain="runs")
        except Exception as exc:
            live_dockerfiles = None
            _log.warning("skip cached docker image cleanup: load run Dockerfiles: %s", exc)
            return
        if live_dockerfiles is None:
            _log.warning(
                "skip cached docker image cleanup: load run Dockerfiles: %s",
                "database error",
            )
            return
        try:
            catalog_dockerfiles = await repo_call(
                self.repo, "sandbox_dockerfiles", domain="catalog"
            )
        except Exception as exc:
            catalog_dockerfiles = None
            _log.warning("skip cached docker image cleanup: load catalog Dockerfiles: %s", exc)
            return
        if catalog_dockerfiles is None:
            _log.warning(
                "skip cached docker image cleanup: load catalog Dockerfiles: %s",
                "database error",
            )
            return
        try:
            images, err = _split_result(
                await maybe_await(
                    self.sandboxes.reclaim_cached_docker_images(
                        None, list(live_dockerfiles or []) + list(catalog_dockerfiles or [])
                    )
                )
            )
        except Exception as exc:
            images, err = 0, exc
        if err is not None:
            _log.warning("reclaim cached docker images: %s", err)
        if int(images or 0) > 0:
            _log.info("reclaimed %d unused docker image cache tag(s)", int(images))

    ReclaimSandboxes = reclaim_sandboxes

    async def discard_idle_run_containers(self, ctx: Any, now: Any) -> int:
        if not self.executes() or self.sandboxes is None:
            return 0
        try:
            candidates = await repo_call(
                self.repo,
                "idle_sandbox_run_ids",
                _add(now, -IDLE_TERMINAL_RUN_CONTAINER_TTL),
                _add(now, -IDLE_WAITING_RUN_CONTAINER_TTL),
                domain="runs",
            )
        except Exception as exc:
            _log.warning("list idle run sandboxes: %s", exc)
            candidates = None
        candidates = list(candidates or [])
        if not candidates:
            return 0
        discarded: set[str] = set()
        # An in-process handle holds the workspace flock, which the docker scan
        # below treats as busy, so those runs are released first.
        for run_id in candidates:
            with self.run_env_mu:
                held = run_id in self.run_envs
            if held and await maybe_await(self.discard_idle_run_container(ctx, run_id, now)):
                discarded.add(run_id)
        try:
            with_container, err = _split_result(
                await maybe_await(self.sandboxes.runs_with_idle_docker_sandbox(ctx, candidates))
            )
        except Exception as exc:
            with_container, err = None, exc
        if err is not None:
            _log.warning("list idle run sandboxes: %s", err)
        for run_id in with_container or []:
            if run_id in discarded:
                continue
            if await maybe_await(self.discard_idle_run_container(ctx, run_id, now)):
                discarded.add(run_id)
        return len(discarded)

    DiscardIdleRunContainers = discard_idle_run_containers

    # discardLocalSandbox removes this host's sandbox container after the run
    # moves to a pool runner. The workspace stays for inspection.
    async def discard_local_sandbox(self, run_id: str) -> None:
        try:
            err = await maybe_await(self.release_run_environment(run_id, False))
        except Exception as exc:
            err = exc
        if err is not None:
            _log.warning("release local sandbox %s after pool bind: %s", run_id, err)
        if self.sandboxes is not None:
            try:
                await maybe_await(self.sandboxes.discard_run_container(None, run_id))
            except Exception:
                pass

    DiscardLocalSandbox = discard_local_sandbox

    async def discard_idle_run_container(self, ctx: Any, run_id: str, now: Any) -> bool:
        # Retry and Approve take this lock before resuming a run.
        async with self.state_mu:
            try:
                run = await repo_call(self.repo, "run_with_nodes", run_id, domain="runs")
            except Exception:
                return False
            if (
                run is None
                or not (getattr(run, "id", "") or "")
                or not run_container_idle(run, now)
                or await maybe_await(self.foreign_workspace_bind(run))
            ):
                return False
            # Checkpoint errors and backoff govern file reclamation. An active
            # lease or follow-up window also protects the environment from idle
            # teardown.
            try:
                meta = await repo_call(self.repo, "workspace_checkpoint", run_id, domain="runs")
            except Exception:
                meta = None
            if meta is not None:
                lease_until = getattr(meta, "lease_until", None)
                if lease_until is not None and _after(lease_until, now):
                    return False
                if bool(getattr(meta, "follow_up", False)) and _before(
                    now,
                    _add(
                        getattr(meta, "last_used_at", None),
                        conversation_workspace_idle_timeout(),
                    ),
                ):
                    return False
            terminals = getattr(self, "workspace_terminals", None)
            has_scope = getattr(terminals, "has_run_scope", None) if terminals is not None else None
            if callable(has_scope) and await maybe_await(has_scope(run_id)):
                return False
            active = getattr(self, "workspace_active", None)
            if active is None:
                active = getattr(self, "WorkspaceActive", None)
            if active is not None and await maybe_await(active(run)):
                return False
            with self.run_env_mu:
                env = self.run_envs.get(run_id)
            if env is None:
                if self.sandboxes is None:
                    return False
                return bool(
                    await maybe_await(self.sandboxes.discard_idle_run_container(ctx, run_id))
                )
            if _env_counter(env, "preparing") > 0 or _env_counter(env, "active_executions") > 0:
                return False
            try:
                err = await maybe_await(self.release_run_environment(run_id, False))
            except Exception as exc:
                err = exc
            if err is not None:
                _log.warning("release idle run sandbox %s: %s", run_id, err)
            return True

    DiscardIdleRunContainer = discard_idle_run_container

    # settleOrphan marks an unowned run and its in-flight nodes as failed.
    # updateRun already serialises on stateMu and publishes the new snapshot.
    async def settle_orphan(self, run_id: str, reason: str) -> None:
        self.stop_run_scheduler(run_id)
        status = orphan_settle_status(reason)

        def mutate(r: Any) -> None:
            now = utcnow()
            for nr in (getattr(r, "nodes", None) or {}).values():
                if nr is None:
                    continue
                if (getattr(nr, "status", "") or "") in ("running", "pending_input") or (
                    status == "cancelled" and (getattr(nr, "status", "") or "") == "waiting_approval"
                ):
                    if status == "cancelled":
                        nr.status = "cancelled"
                        nr.error = ""
                        nr.finished_at = now
                        nr.activity = "已由用户取消"
                    else:
                        nr.status = "failed"
                        nr.error = reason
                        nr.finished_at = now
            r.status = status
            self.event(r, "", "run." + status, reason)

        await maybe_await(self.update_run(run_id, mutate))
        if status == "cancelled":
            await maybe_await(self.cleanup_run_workspace(run_id))

    SettleOrphan = settle_orphan

    IsLiveStatus = staticmethod(is_live_status)


IsLiveStatus = is_live_status

__all__ = [
    "CANCEL_BRANCH_CLEANUP_TIMEOUT",
    "IDLE_TERMINAL_RUN_CONTAINER_TTL",
    "IDLE_WAITING_RUN_CONTAINER_TTL",
    "SANDBOX_SWEEP_INTERVAL",
    "WORKSPACE_RECLAIM_REQUEST_TIMEOUT",
    "IsLiveStatus",
    "RunContainerIdle",
    "WorkspaceCleanupMixin",
    "WorkspaceRunID",
    "is_live_status",
    "run_container_idle",
    "workspace_run_id",
]
