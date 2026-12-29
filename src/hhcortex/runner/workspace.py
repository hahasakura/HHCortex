"""Runner workspace browsing, editing, git queries and request dispatch."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import datetime as dt
import importlib
import os
import posixpath
import stat
from contextlib import ExitStack
from typing import Any

from hhcortex.domain.constants import (
    RunKindWorkspace,
    RunnerWorkspaceLayoutShared,
    RunnerWorkspaceOperationArtifacts,
    RunnerWorkspaceOperationBrowser,
    RunnerWorkspaceOperationCheckouts,
    RunnerWorkspaceOperationCheckpoint,
    RunnerWorkspaceOperationCheckpointCommit,
    RunnerWorkspaceOperationCheckpointExport,
    RunnerWorkspaceOperationCheckpointStatus,
    RunnerWorkspaceOperationCommit,
    RunnerWorkspaceOperationConversationCLI,
    RunnerWorkspaceOperationDiff,
    RunnerWorkspaceOperationFile,
    RunnerWorkspaceOperationInfo,
    RunnerWorkspaceOperationLog,
    RunnerWorkspaceOperationLoginModels,
    RunnerWorkspaceOperationPreparationRecord,
    RunnerWorkspaceOperationPreparationStatus,
    RunnerWorkspaceOperationPrepare,
    RunnerWorkspaceOperationPreviewService,
    RunnerWorkspaceOperationRestore,
    RunnerWorkspaceOperationReviewDiff,
    RunnerWorkspaceOperationRootSettings,
    RunnerWorkspaceOperationSearch,
    RunnerWorkspaceOperationSSHHostKeyProbe,
    RunnerWorkspaceOperationTerminal,
    RunnerWorkspaceOperationTree,
    RunnerWorkspaceOperationWrite,
)
from hhcortex.domain.models import RunnerWorkspaceResponse
from hhcortex.domain.runner_workspace import (
    is_workspace_checkpoint_transfer_operation,
    runner_workspace_request_reads_git,
)

from .client import ctx_cancelled
from .workspace_edit_gate import (
    is_workspace_busy_error,
    request_gate,
    request_gate_key,
    runner_workspace_payload,
    workspace_busy_response,
    workspace_terminal_active_response,
)
from .workspace_roots import (
    bind_workspace,
    safe_workspace_component,
    valid_workspace_owner,
    workspace_base,
    workspace_root_settings,
)

runnerWorkspaceTreeLimit = 50000
runnerWorkspacePayload = runner_workspace_payload
runnerWorkspaceFileLimit = 1024 * 1024
runnerWorkspaceLogLimit = 80

runnerBrowserReads = {"": True, "status": True, "frame": True}


def _wire_time(value: dt.datetime | None) -> str:
    if value is None:
        return "0001-01-01T00:00:00Z"
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def _wire_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        if hasattr(value, "to_wire"):
            return _wire_value(value.to_wire())
        return _wire_value(dataclasses.asdict(value))
    if hasattr(value, "to_wire"):
        return _wire_value(value.to_wire())
    if isinstance(value, dict):
        return {key: _wire_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_value(item) for item in value]
    return value


def _to_slash(path: str) -> str:
    return path.replace(os.sep, "/")


def _slash_join(*parts: str) -> str:
    return _to_slash(os.path.join(*parts))


@dataclasses.dataclass
class RunnerWorkspaceEntry:
    path: str = ""
    name: str = ""
    type: str = ""
    size: int = 0
    modified_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"path": self.path, "name": self.name, "type": self.type}
        if self.size:
            out["size"] = self.size
        if self.modified_at is not None:
            out["modifiedAt"] = _wire_time(self.modified_at)
        return out


@dataclasses.dataclass
class RunnerWorkspaceChange:
    path: str = ""
    repository: str = ""
    index: str = ""
    worktree: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"path": self.path}
        if self.repository:
            out["repository"] = self.repository
        out["index"] = self.index
        out["worktree"] = self.worktree
        return out


@dataclasses.dataclass
class RunnerWorkspaceSearchResult:
    path: str = ""
    line: int = 0
    preview: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {"path": self.path, "line": self.line, "preview": self.preview}


@dataclasses.dataclass
class RunnerWorkspaceCommit:
    id: str = ""
    parent_ids: list[str] = dataclasses.field(default_factory=list)
    message: str = ""
    author: str = ""
    timestamp: int = 0

    def to_wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "parentIds": list(self.parent_ids),
            "message": self.message,
            "author": self.author,
            "timestamp": self.timestamp,
        }


@dataclasses.dataclass
class RunnerWorkspaceCommitFile:
    path: str = ""
    status: str = ""

    def to_wire(self) -> dict[str, Any]:
        return {"path": self.path, "status": self.status}


@dataclasses.dataclass
class RunnerRepositoryRoot:
    path: str = ""
    label: str = ""


runnerWorkspaceEntry = RunnerWorkspaceEntry
runnerWorkspaceChange = RunnerWorkspaceChange
runnerWorkspaceSearchResult = RunnerWorkspaceSearchResult
runnerWorkspaceCommit = RunnerWorkspaceCommit
runnerWorkspaceCommitFile = RunnerWorkspaceCommitFile
runnerRepositoryRoot = RunnerRepositoryRoot


async def ensure_runner_browser(daemon: Any, ctx: Any, request: Any) -> str:
    from hhcortex.runtime import browser as browser_runtime

    if not browser_runtime.browser_enabled():
        return "平台已关闭 Agent 浏览器"
    try:
        root = daemon.runner_workspace_root(request)
    except Exception as exc:
        return "无法定位任务工作区：" + str(exc)
    try:
        info = os.stat(root)
    except OSError:
        info = None
    if info is None or not stat.S_ISDIR(info.st_mode):
        return "任务工作区不在这台执行机上或已被回收；阶段 Agent 下次执行时会自动准备浏览器"
    try:
        task = await _maybe_await(daemon.workspace_sandbox_task(root, request))
    except Exception as exc:
        return "执行机无法打开该任务的沙箱：" + str(exc)
    sb, release, err = await _maybe_await(daemon.acquire_task_sandbox(ctx, task))
    if err is not None:
        return "执行机无法打开该任务的沙箱：" + str(err)
    try:
        result = await browser_runtime.ensure_sandbox_browser(ctx, sb, root, request.run_id, None)
    finally:
        if release is not None:
            release()
    if result is None:
        return "Agent 浏览器启动失败：当前运行环境不支持，或 Chromium 不可用"
    return ""


async def handle_runner_workspace_browser(daemon: Any, ctx: Any, request: Any) -> RunnerWorkspaceResponse:
    from hhcortex.runtime import browser as browser_runtime
    from hhcortex.runtime import browser_view

    browser_req = request.browser
    if browser_req is None:
        return RunnerWorkspaceResponse(status=400, error="invalid browser request")
    if browser_req.ensure and not await browser_runtime.browser_running(ctx, request.run_id):
        reason = await ensure_runner_browser(daemon, ctx, request)
        if reason != "":
            state = browser_view.BrowserState(available=False, reason=reason)
            return runner_workspace_payload(_wire_value(state))
    if not runnerBrowserReads.get(browser_req.operation or "", False):
        daemon.touch_run_sandboxes(request.run_id)
    if isinstance(browser_req, browser_view.BrowserRequest):
        req_for_runtime = browser_req
    elif hasattr(browser_req, "to_wire"):
        req_for_runtime = browser_view.BrowserRequest.from_wire(browser_req.to_wire())
    else:
        req_for_runtime = browser_view.BrowserRequest.from_wire(browser_req)
    state, err = await browser_view.handle_browser(ctx, request.run_id, req_for_runtime)
    if err is not None:
        return RunnerWorkspaceResponse(status=409, error=str(err))
    return runner_workspace_payload(_wire_value(state))


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


async def _read_git(ctx: Any, directory: str, *args: str, timeout: float) -> bytes:
    from hhcortex.gitwork.workspace_exec import read_workspace_git

    result = read_workspace_git(ctx, directory, *args)
    return await asyncio.wait_for(result, timeout=timeout)


async def read_runner_workspace(daemon: Any, ctx: Any, request: Any) -> RunnerWorkspaceResponse:
    daemon.update_mu.rlock()
    try:
        if daemon.update_ready:
            return RunnerWorkspaceResponse(status=409, error="Runner 即将重启，请稍后重试")
        operation = request.operation
        if operation == RunnerWorkspaceOperationRootSettings:
            response = workspace_root_settings(daemon, ctx, request.workspace_root_settings)
            if hasattr(response, "__await__"):
                response = await response
            return _normalize_response(response)
        ctx = daemon.with_docker_runner_helper_wait(ctx)
        from hhcortex.gitwork.ssh import with_ssh_known_hosts

        ctx = with_ssh_known_hosts(ctx, request.git_ssh_known_hosts)
        if operation == RunnerWorkspaceOperationConversationCLI:
            return await daemon.conversation_process(ctx, request)
        if operation == RunnerWorkspaceOperationLoginModels:
            from .login_models import runner_login_models

            return await runner_login_models(daemon, ctx, request.model_provider)
        if operation == RunnerWorkspaceOperationSSHHostKeyProbe:
            from hhcortex.gitwork.ssh_host_probe import probe_ssh_host_public_key

            try:
                key = await probe_ssh_host_public_key(ctx, request.ssh_host_key_address)
            except Exception as exc:
                return RunnerWorkspaceResponse(status=502, error=str(exc))
            return runner_workspace_payload(_wire_value(key))
        if operation == RunnerWorkspaceOperationBrowser:
            return await handle_runner_workspace_browser(daemon, ctx, request)
        try:
            root = daemon.runner_workspace_root(request)
            if hasattr(root, "__await__"):
                root = await root
        except Exception as exc:
            return runner_workspace_error(exc)
        if operation == RunnerWorkspaceOperationCheckpointStatus:
            from hhcortex.runtime.workspace_checkpoint_transfer import workspace_checkpoint_status

            gate = request_gate(daemon, request)
            if not gate.try_lock():
                return workspace_busy_response("workspace is still in use")
            try:
                return _normalize_response(workspace_checkpoint_status(root))
            finally:
                gate.unlock()
        if is_workspace_checkpoint_transfer_operation(operation):
            if operation in (RunnerWorkspaceOperationCheckpointExport, RunnerWorkspaceOperationCheckpointCommit):
                if daemon.workspace_terminals.has_run_scope(request.run_id):
                    return workspace_terminal_active_response("workspace terminal is still active")
                gate = request_gate(daemon, request)
                if not gate.try_lock():
                    return workspace_busy_response("workspace is still in use")
                try:
                    if operation == RunnerWorkspaceOperationCheckpointCommit:
                        from hhcortex.runtime.workspace_checkpoint import workspace_dir_has_content

                        try:
                            has_content = workspace_dir_has_content(root)
                        except Exception:
                            has_content = True
                        if not has_content:
                            await daemon.close_run_sandboxes(ctx, request.run_id)
                    return await daemon.checkpoint_transfers.handle(ctx, root, request)
                finally:
                    gate.unlock()
            return await daemon.checkpoint_transfers.handle(ctx, root, request)
        if operation in (RunnerWorkspaceOperationRestore, RunnerWorkspaceOperationCheckpoint):
            if daemon.workspace_terminals.has_run_scope(request.run_id):
                return workspace_terminal_active_response("workspace terminal is still active")
        if operation == RunnerWorkspaceOperationRestore:
            from hhcortex.runtime.workspace_checkpoint import (
                restore_workspace_checkpoint,
                workspace_dir_has_content,
            )

            gate = request_gate(daemon, request)
            if not gate.try_lock():
                return workspace_busy_response("workspace is still in use")
            try:
                try:
                    has_content = workspace_dir_has_content(root)
                except Exception:
                    has_content = True
                if not has_content:
                    await daemon.close_run_sandboxes(ctx, request.run_id)
                try:
                    await restore_workspace_checkpoint(root, request.checkpoint)
                except Exception as exc:
                    return runner_workspace_error(exc)
                return runner_workspace_payload({"restored": True})
            finally:
                gate.unlock()
        if operation == RunnerWorkspaceOperationPrepare:
            return await daemon.prepare_runner_workspace(ctx, root, request)
        try:
            info = os.stat(root)
        except OSError as exc:
            return runner_workspace_error(exc)
        if not stat.S_ISDIR(info.st_mode):
            return runner_workspace_error(ValueError("workspace is not a directory"))

        if operation == RunnerWorkspaceOperationPreparationRecord:
            return await daemon.record_runner_workspace_preparation(ctx, root, request)
        if operation == RunnerWorkspaceOperationPreparationStatus:
            status = await _maybe_await(daemon.runner_workspace_preparation_status(ctx, root, request))
            return runner_workspace_payload(_wire_value(status))
        if operation == RunnerWorkspaceOperationPreviewService:
            return await daemon.workspace_preview_service(ctx, root, request)

        releases = ExitStack()
        try:
            if (
                request.run_kind == RunKindWorkspace
                and runner_workspace_request_reads_git(request)
                and request.sandbox is not None
                and len(request.repositories or []) == 0
            ):
                from hhcortex.runtime.core import RunCredentials
                from hhcortex.runtime.workspace_git import with_sandbox_git

                checkouts_module = importlib.import_module("hhcortex.gitwork.checkouts")
                discovered = checkouts_module.unbound_workspace_repositories(root)
                if discovered:
                    try:
                        task = await _maybe_await(daemon.workspace_sandbox_task(root, request))
                        sb, release, err = await _maybe_await(daemon.acquire_task_sandbox(ctx, task))
                        if err is not None:
                            return runner_workspace_error(err)
                    except Exception as exc:
                        return runner_workspace_error(exc)
                    releases.callback(release)
                    ctx = with_sandbox_git(ctx, sb, RunCredentials())
                    try:
                        request.repositories = discovered
                    except Exception:
                        pass

            live_workspace = request.run_kind == RunKindWorkspace and request.run_status in (
                "running",
                "waiting",
            )
            concurrent_edit = bool(request.concurrent_edit) and not live_workspace
            workspace_write = live_workspace or concurrent_edit

            if operation == RunnerWorkspaceOperationArtifacts:
                from hhcortex.runtime.workspace_artifacts import restore_missing_workspace_artifacts

                if concurrent_edit:
                    gate = request_gate(daemon, request)
                    if not gate.try_rlock():
                        return workspace_busy_response("workspace is still in use")
                    releases.callback(gate.unlock)
                if not workspace_write:
                    gate = request_gate(daemon, request)
                    if not gate.try_lock():
                        return workspace_busy_response("workspace is still in use")
                    releases.callback(gate.unlock)
                    if request.run_status in ("running", "queued"):
                        return RunnerWorkspaceResponse(
                            status=409,
                            error="run must be stopped before restoring archived outputs",
                        )
                try:
                    restored = restore_missing_workspace_artifacts(root, request.artifact_files or [])
                except Exception as exc:
                    return runner_workspace_error(exc)
                return runner_workspace_payload({"restoredArtifacts": restored})

            if operation == RunnerWorkspaceOperationCheckpoint:
                from hhcortex.runtime.workspace_checkpoint import create_workspace_checkpoint_context

                gate = request_gate(daemon, request)
                if not gate.try_lock():
                    return workspace_busy_response("workspace is still in use")
                releases.callback(gate.unlock)
                try:
                    archive = await create_workspace_checkpoint_context(ctx, root)
                except Exception as exc:
                    return runner_workspace_error(exc)
                return runner_workspace_payload({"checkpoint": archive})

            if operation == RunnerWorkspaceOperationTerminal:
                if request.terminal is None or request.terminal_owner <= 0:
                    return RunnerWorkspaceResponse(status=400, error="invalid terminal request")
                scope = f"{request.run_id}:{request.terminal_owner}"
                if request.terminal.operation == "close-all":
                    daemon.workspace_terminals.close_scope(scope)
                    return runner_workspace_payload({"ok": True})
                if not workspace_write and request.run_status not in (
                    "waiting",
                    "succeeded",
                    "failed",
                    "cancelled",
                ):
                    return RunnerWorkspaceResponse(status=409, error="stop execution before editing")
                result, err = await daemon.handle_runner_workspace_terminal(
                    ctx, root, scope, request, workspace_write
                )
                if err is not None:
                    if is_workspace_busy_error(err):
                        return workspace_busy_response(str(err))
                    return RunnerWorkspaceResponse(status=409, error=str(err))
                return runner_workspace_payload(_wire_value(result))

            if operation == RunnerWorkspaceOperationWrite:
                from hhcortex.runtime.workspace_edit import write_workspace_file

                scope = f"{request.run_id}:{request.terminal_owner}"
                own_terminal = request.terminal_owner > 0 and daemon.workspace_terminals.has_scope(scope)
                if concurrent_edit and not own_terminal:
                    gate = request_gate(daemon, request)
                    if not gate.try_rlock():
                        return workspace_busy_response("workspace is being prepared, restored or saved")
                    releases.callback(gate.unlock)
                if not workspace_write and not own_terminal:
                    gate = request_gate(daemon, request)
                    if not gate.try_lock():
                        return workspace_busy_response("execution is still stopping")
                    releases.callback(gate.unlock)
                if not workspace_write and request.run_status not in (
                    "waiting",
                    "succeeded",
                    "failed",
                    "cancelled",
                ):
                    return RunnerWorkspaceResponse(status=409, error="run must be paused before editing")
                for task_id in daemon.active_task_ids():
                    if not workspace_write and request.run_id in task_id:
                        return workspace_busy_response("execution is still stopping")
                try:
                    sha = write_workspace_file(root, request.path, request.content, request.expected_sha256)
                except Exception as exc:
                    return RunnerWorkspaceResponse(status=409, error=str(exc))
                return runner_workspace_payload({"sha256": sha})

            if operation == RunnerWorkspaceOperationInfo:
                changes, warning = await runner_collect_workspace_changes(ctx, root, request.repositories or [])
                payload = {
                    "available": True,
                    "readOnly": True,
                    "runStatus": request.run_status,
                    "changes": _wire_value(changes),
                    "repositories": runner_collect_workspace_git_repositories(root, request.repositories or []),
                    "warning": warning,
                }
                response = runner_workspace_payload(payload)
                if request.include_host_path and response.error == "":
                    response.host_path = root
                return response

            if operation == RunnerWorkspaceOperationCheckouts:
                from hhcortex.runtime.workspace_git import sandbox_checkouts

                if request.sandbox is not None:
                    try:
                        task = await _maybe_await(daemon.workspace_sandbox_task(root, request))
                        sb, release, err = await _maybe_await(daemon.acquire_task_sandbox(ctx, task))
                        if err is not None:
                            return runner_workspace_error(err)
                    except Exception as exc:
                        return runner_workspace_error(exc)
                    releases.callback(release)
                    try:
                        values = await sandbox_checkouts(ctx, sb)
                    except Exception as exc:
                        return runner_workspace_error(exc)
                    return runner_workspace_payload({"checkouts": _wire_value(values)})
                checkouts_module = importlib.import_module("hhcortex.gitwork.checkouts")
                values = await checkouts_module.checkouts(ctx, root)
                return runner_workspace_payload({"checkouts": _wire_value(values)})

            if operation == RunnerWorkspaceOperationTree:
                try:
                    entries, truncated = runner_read_workspace_tree(root, request.path)
                except Exception as exc:
                    return runner_workspace_error(exc)
                return runner_workspace_payload(
                    {"entries": _wire_value(entries), "truncated": truncated}
                )

            if operation == RunnerWorkspaceOperationFile:
                if (request.path or "").strip() == "":
                    return RunnerWorkspaceResponse(status=400, error="path is required")
                if (request.ref or "").strip() != "":
                    try:
                        content, size = await runner_read_workspace_git_blob(
                            ctx, root, request.repositories or [], request.path, request.ref
                        )
                    except Exception as exc:
                        return runner_workspace_error(exc)
                    return runner_workspace_payload(
                        {
                            "path": _to_slash(request.path),
                            "content": content,
                            "size": size,
                            "ref": request.ref,
                        }
                    )
                try:
                    content, size = runner_read_workspace_file(root, request.path)
                except Exception as exc:
                    return runner_workspace_error(exc)
                from hhcortex.runtime.workspace_edit import workspace_content_sha

                return runner_workspace_payload(
                    {
                        "path": _to_slash(request.path),
                        "content": content,
                        "size": size,
                        "sha256": workspace_content_sha(content),
                    }
                )

            if operation == RunnerWorkspaceOperationLog:
                try:
                    log = await runner_collect_workspace_log(ctx, root, request.repositories or [], request.path)
                except Exception as exc:
                    return runner_workspace_error(exc)
                return runner_workspace_payload(_wire_value(log))

            if operation == RunnerWorkspaceOperationCommit:
                try:
                    files = await runner_collect_workspace_commit_files(
                        ctx, root, request.repositories or [], request.path, request.ref
                    )
                except Exception as exc:
                    return runner_workspace_error(exc)
                return runner_workspace_payload(
                    {"id": (request.ref or "").strip(), "files": _wire_value(files)}
                )

            if operation == RunnerWorkspaceOperationDiff:
                try:
                    diff, truncated = await runner_read_workspace_diff(
                        ctx, root, request.repositories or [], request.path
                    )
                except Exception as exc:
                    return runner_workspace_error(exc)
                if (request.path or "").strip() == "":
                    return runner_workspace_payload({"diff": diff, "truncated": truncated})
                try:
                    original, original_truncated = await runner_read_workspace_base_file(
                        ctx, root, request.repositories or [], request.path
                    )
                except Exception as exc:
                    return runner_workspace_error(exc)
                try:
                    modified, _ = runner_read_workspace_file(root, request.path)
                except Exception as exc:
                    return runner_workspace_error(exc)
                return runner_workspace_payload(
                    {
                        "diff": diff,
                        "original": original,
                        "modified": modified,
                        "truncated": bool(truncated or original_truncated),
                    }
                )

            if operation == RunnerWorkspaceOperationReviewDiff:
                from hhcortex.gitwork.review import workspace_review_diff

                diffs = await workspace_review_diff(ctx, root, request.repositories or [])
                return runner_workspace_payload(_wire_value(diffs))

            if operation == RunnerWorkspaceOperationSearch:
                if len((request.query or "").strip()) < 2:
                    return RunnerWorkspaceResponse(status=400, error="q must contain at least 2 characters")
                try:
                    results, truncated = runner_search_workspace(ctx, root, request.query)
                except Exception as exc:
                    return runner_workspace_error(exc)
                return runner_workspace_payload(
                    {"results": _wire_value(results), "truncated": truncated}
                )

            return RunnerWorkspaceResponse(status=400, error="unsupported workspace operation")
        finally:
            releases.close()
    finally:
        daemon.update_mu.unlock()


def _normalize_response(response: Any) -> RunnerWorkspaceResponse:
    if isinstance(response, RunnerWorkspaceResponse):
        if isinstance(response.payload, (dict, list, tuple, bytes, bytearray)) or hasattr(
            response.payload, "to_wire"
        ):
            normalized = RunnerWorkspaceResponse(
                payload=_wire_value(response.payload) if response.payload is not None else None,
                host_path=response.host_path,
                error=response.error,
                code=response.code,
                status=response.status,
            )
            return normalized
        return response
    return response


def runner_workspace_root(daemon: Any, request: Any) -> str:
    run_id = (request.run_id or "").strip()
    if not valid_workspace_owner(run_id):
        raise ValueError("invalid run id")
    owner_id = request_gate_key(request)
    if not valid_workspace_owner(owner_id):
        raise ValueError("invalid workspace owner run id")
    operation = request.operation
    if operation in (RunnerWorkspaceOperationPrepare, RunnerWorkspaceOperationConversationCLI):
        if (
            request.workspace_layout == RunnerWorkspaceLayoutShared
            and request.sandbox is not None
            and request.workflow is not None
        ):
            bind_workspace(daemon, owner_id, True)
    elif operation in (
        RunnerWorkspaceOperationRestore,
        "checkpoint_upload",
        RunnerWorkspaceOperationCheckpointCommit,
    ):
        bind_workspace(daemon, owner_id, False)
    root = os.path.abspath(workspace_base(daemon, owner_id))
    target = os.path.join(root, "runs", owner_id)
    if request.workspace_layout == RunnerWorkspaceLayoutShared:
        target = os.path.join(target, "workspace")
    try:
        rel = os.path.relpath(target, root)
    except ValueError as exc:
        raise ValueError("workspace escapes runner root") from exc
    if rel in (".", "..") or rel.startswith(".." + os.sep):
        raise ValueError("workspace escapes runner root")
    return target


def runner_workspace_error(err: BaseException) -> RunnerWorkspaceResponse:
    status = 404 if isinstance(err, FileNotFoundError) else 400
    return RunnerWorkspaceResponse(error=str(err), status=status)


def runner_resolve_workspace_path(root: str, raw: str, want_dir: bool) -> tuple[str, str]:
    raw = (raw or "").strip()
    if "\x00" in raw or os.path.isabs(raw) or raw.startswith(("/", "\\")):
        raise ValueError("invalid workspace path")
    rel = os.path.normpath(raw.replace("/", os.sep))
    if rel == ".":
        rel = ""
    slash = _to_slash(rel)
    if rel == ".." or rel.startswith(".." + os.sep) or runner_workspace_path_sensitive(slash):
        raise ValueError("workspace path is not accessible")
    target = os.path.join(root, rel)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        raise
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("symbolic links are not accessible")
    if want_dir and not stat.S_ISDIR(info.st_mode):
        raise ValueError("workspace path is not a directory")
    if not want_dir and not stat.S_ISREG(info.st_mode):
        raise ValueError("workspace path is not a regular file")
    resolved_root = os.path.realpath(root)
    resolved_target = os.path.realpath(target)
    contained = os.path.relpath(resolved_target, resolved_root)
    if contained == ".." or contained.startswith(".." + os.sep):
        raise ValueError("workspace path escapes its root")
    return target, slash


def runner_workspace_path_sensitive(rel: str) -> bool:
    parts = _to_slash(rel).lower().split("/")
    for index, part in enumerate(parts):
        if part in (".git", ".agentflow", ".ssh", ".gnupg", ".netrc", ".npmrc", "id_rsa", "id_ed25519"):
            return True
        if part in ("private-home", "runtime") and index > 0 and parts[index - 1] == ".agentflow":
            return True
        if part == ".env" or (part.startswith(".env.") and not part.endswith(".example")):
            return True
    return False


def runner_workspace_tree_skipped(rel: str, name: str, is_dir: bool) -> bool:
    if runner_workspace_path_sensitive(rel):
        return True
    if not is_dir:
        return False
    return name.lower() in (".agentflow", "node_modules", ".cache", "vendor")


def runner_read_workspace_tree(root: str, raw: str) -> tuple[list[RunnerWorkspaceEntry], bool]:
    start, _ = runner_resolve_workspace_path(root, raw, True)
    entries: list[RunnerWorkspaceEntry] = []
    truncated = False
    stop = False

    def walk(directory: str) -> None:
        nonlocal truncated, stop
        if stop:
            return
        try:
            children = list(os.scandir(directory))
        except OSError:
            return
        children.sort(key=lambda item: item.name)
        for child in children:
            if stop:
                return
            path = child.path
            try:
                rel = os.path.relpath(path, root)
            except ValueError:
                continue
            rel = _to_slash(rel)
            try:
                is_dir = child.is_dir(follow_symlinks=False)
                is_link = child.is_symlink()
            except OSError:
                continue
            if runner_workspace_tree_skipped(rel, child.name, is_dir):
                continue
            if is_link:
                continue
            if len(entries) >= runnerWorkspaceTreeLimit:
                truncated = True
                stop = True
                return
            try:
                info = child.stat(follow_symlinks=False)
            except OSError:
                continue
            kind = "directory" if is_dir else "file"
            entries.append(
                RunnerWorkspaceEntry(
                    path=rel,
                    name=child.name,
                    type=kind,
                    size=info.st_size,
                    modified_at=dt.datetime.fromtimestamp(info.st_mtime, dt.UTC).replace(tzinfo=None),
                )
            )
            if is_dir:
                walk(path)

    walk(start)
    visible_parents: set[str] = set()
    for entry in entries:
        if entry.type != "file":
            continue
        parent = posixpath.dirname(entry.path)
        while parent not in (".", ""):
            visible_parents.add(parent)
            parent = posixpath.dirname(parent)
    visible = [
        entry
        for entry in entries
        if entry.type != "directory" or entry.path in visible_parents
    ]
    visible.sort(key=lambda item: item.path)
    return visible, truncated


def runner_read_workspace_file(root: str, raw: str) -> tuple[str, int]:
    _, rel = runner_resolve_workspace_path(root, raw, False)
    target = os.path.join(root, rel.replace("/", os.sep))
    try:
        info = os.stat(target)
    except FileNotFoundError:
        raise
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("workspace path is not a regular file")
    if info.st_size > runnerWorkspaceFileLimit:
        raise ValueError("file exceeds the 1 MiB preview limit")
    with open(target, "rb") as handle:
        body = handle.read(runnerWorkspaceFileLimit + 1)
    if len(body) > runnerWorkspaceFileLimit:
        raise ValueError("file exceeds the 1 MiB preview limit")
    if b"\x00" in body:
        raise ValueError("binary files cannot be previewed")
    return body.decode("utf-8", errors="replace"), info.st_size


def runner_search_workspace(
    ctx: Any, root: str, query: str
) -> tuple[list[RunnerWorkspaceSearchResult], bool]:
    entries, tree_truncated = runner_read_workspace_tree(root, "")
    needle = (query or "").strip().lower()
    results: list[RunnerWorkspaceSearchResult] = []
    scanned = 0
    truncated = tree_truncated
    for entry in entries:
        if ctx_cancelled(ctx):
            raise RuntimeError("context canceled")
        if entry.type != "file" or entry.size > 256 * 1024:
            continue
        if scanned + entry.size > 20 * 1024 * 1024:
            truncated = True
            break
        scanned += entry.size
        try:
            content, _ = runner_read_workspace_file(root, entry.path)
        except Exception:
            continue
        for line_index, line in enumerate(content.split("\n")):
            if needle not in line.lower():
                continue
            preview = line.strip()
            if len(preview) > 240:
                preview = preview[:240] + "…"
            results.append(
                RunnerWorkspaceSearchResult(path=entry.path, line=line_index + 1, preview=preview)
            )
            if len(results) >= 100:
                return results, True
    return results, truncated


def runner_git_repository_name(label: str) -> str:
    label = (label or "").strip()
    if label in ("", "."):
        return "workspace"
    return label


def runner_git_repository_query(name: str) -> str:
    name = (name or "").strip()
    if name in ("", ".", "workspace"):
        return ""
    return name


def runner_workspace_repository_roots(root: str, repositories: list[Any]) -> list[RunnerRepositoryRoot]:
    if not repositories:
        return [RunnerRepositoryRoot(path=root, label="")]
    result: list[RunnerRepositoryRoot] = []
    for repository in repositories:
        raw = getattr(repository, "workspace_dir", "") or ""
        directory = os.path.normpath(raw.replace("/", os.sep))
        if directory == ".":
            directory = ""
        if directory == ".." or directory.startswith(".." + os.sep):
            continue
        result.append(
            RunnerRepositoryRoot(
                path=os.path.join(root, directory),
                label=_to_slash(directory),
            )
        )
    return result


def runner_collect_workspace_git_repositories(root: str, repositories: list[Any]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for repository in runner_workspace_repository_roots(root, repositories):
        if not os.path.exists(os.path.join(repository.path, ".git")):
            continue
        name = runner_git_repository_name(repository.label)
        if name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


async def runner_collect_workspace_changes(
    ctx: Any, root: str, repositories: list[Any]
) -> tuple[list[RunnerWorkspaceChange], str]:
    changes: list[RunnerWorkspaceChange] = []
    for repository in runner_workspace_repository_roots(root, repositories):
        if not os.path.exists(os.path.join(repository.path, ".git")):
            continue
        try:
            out = await _read_git(
                ctx,
                repository.path,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                timeout=4.0,
            )
        except Exception:
            return changes, "Git 状态读取失败"
        items = out.split(b"\x00")
        index = 0
        while index < len(items):
            item = items[index]
            index += 1
            if len(item) < 4:
                continue
            path = item[3:].decode("utf-8", errors="replace")
            full = _slash_join(repository.label, path)
            if runner_workspace_path_sensitive(full):
                continue
            idx_char = chr(item[0])
            work_char = chr(item[1])
            changes.append(
                RunnerWorkspaceChange(
                    path=full,
                    repository=runner_git_repository_name(repository.label),
                    index=idx_char,
                    worktree=work_char,
                )
            )
            if idx_char in ("R", "C") or work_char in ("R", "C"):
                index += 1
    changes.sort(key=lambda item: item.path)
    return changes, ""


async def runner_read_workspace_diff(
    ctx: Any, root: str, repositories: list[Any], raw: str
) -> tuple[str, bool]:
    raw = (raw or "").strip()
    if raw != "":
        runner_resolve_workspace_path(root, raw, False)
    combined = bytearray()
    for repository in runner_workspace_repository_roots(root, repositories):
        if not os.path.exists(os.path.join(repository.path, ".git")):
            continue
        rel = raw
        if repository.label != "":
            prefix = repository.label.rstrip("/") + "/"
            if raw != "" and not raw.startswith(prefix):
                continue
            rel = raw.removeprefix(prefix)
        args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD", "--"]
        if rel != "":
            args.append(rel.replace("/", os.sep))
        try:
            out = await _read_git(ctx, repository.path, *args, timeout=5.0)
        except Exception as exc:
            raise RuntimeError(f"read git diff: {exc}") from exc
        combined.extend(out)
        if len(combined) > runnerWorkspaceFileLimit:
            return bytes(combined[:runnerWorkspaceFileLimit]).decode("utf-8", errors="replace"), True
    return bytes(combined).decode("utf-8", errors="replace"), False


async def runner_read_workspace_base_file(
    ctx: Any, root: str, repositories: list[Any], raw: str
) -> tuple[str, bool]:
    _, workspace_rel = runner_resolve_workspace_path(root, raw, False)
    for repository in runner_workspace_repository_roots(root, repositories):
        rel = workspace_rel
        if repository.label != "":
            prefix = repository.label.rstrip("/") + "/"
            if not workspace_rel.startswith(prefix):
                continue
            rel = workspace_rel[len(prefix):]
        if not os.path.exists(os.path.join(repository.path, ".git")):
            continue
        try:
            await _read_git(
                ctx, repository.path, "cat-file", "-e", "HEAD:" + rel, timeout=5.0
            )
        except Exception:
            return "", False
        try:
            out = await _read_git(ctx, repository.path, "show", "HEAD:" + rel, timeout=5.0)
        except Exception as exc:
            raise RuntimeError(f"read base file: {exc}") from exc
        if len(out) > runnerWorkspaceFileLimit:
            return bytes(out[:runnerWorkspaceFileLimit]).decode("utf-8", errors="replace"), True
        if b"\x00" in out:
            raise ValueError("binary files cannot be previewed")
        return out.decode("utf-8", errors="replace"), False
    return "", False


def runner_safe_git_object_id(raw: str) -> tuple[str, bool]:
    raw = (raw or "").strip()
    if len(raw) < 7 or len(raw) > 64:
        return "", False
    for char in raw:
        if ("0" <= char <= "9") or ("a" <= char <= "f") or ("A" <= char <= "F"):
            continue
        return "", False
    return raw, True


def runner_workspace_logical_path(raw: str) -> str:
    raw = (raw or "").strip()
    if "\x00" in raw or os.path.isabs(raw) or raw.startswith(("/", "\\")):
        raise ValueError("invalid workspace path")
    rel = os.path.normpath(raw.replace("/", os.sep))
    if rel == ".":
        rel = ""
    slash = _to_slash(rel)
    if rel == ".." or rel.startswith(".." + os.sep) or runner_workspace_path_sensitive(slash):
        raise ValueError("workspace path is not accessible")
    return slash


def runner_find_workspace_repository(
    root: str, repositories: list[Any], name: str
) -> tuple[str, str, bool]:
    query = runner_git_repository_query(name)
    roots = runner_workspace_repository_roots(root, repositories)
    if query == "":
        for repository in roots:
            if repository.label == "":
                return repository.path, repository.label, True
        if len(roots) == 1:
            return roots[0].path, roots[0].label, True
        return "", "", False
    for repository in roots:
        if repository.label == query:
            return repository.path, repository.label, True
    return "", "", False


async def runner_collect_workspace_log(
    ctx: Any, root: str, repositories: list[Any], name: str
) -> dict[str, Any]:
    path, label, found = runner_find_workspace_repository(root, repositories, name)
    if not found:
        raise ValueError("repository not found")
    if not os.path.exists(os.path.join(path, ".git")):
        return {"repository": label, "branch": "", "head": "", "commits": []}
    branch_out = b""
    head_out = b""
    try:
        branch_out = await _read_git(ctx, path, "rev-parse", "--abbrev-ref", "HEAD", timeout=5.0)
    except Exception:
        branch_out = b""
    try:
        head_out = await _read_git(ctx, path, "rev-parse", "HEAD", timeout=5.0)
    except Exception:
        head_out = b""
    branch = branch_out.decode("utf-8", errors="replace").strip()
    head = head_out.decode("utf-8", errors="replace").strip()
    try:
        out = await _read_git(
            ctx,
            path,
            "log",
            "-n",
            str(runnerWorkspaceLogLimit),
            "--format=%H%x1f%P%x1f%s%x1f%an%x1f%at",
            timeout=5.0,
        )
    except Exception:
        return {"repository": label, "branch": branch, "head": head, "commits": []}
    commits: list[RunnerWorkspaceCommit] = []
    for line in out.decode("utf-8", errors="replace").split("\n"):
        if line.strip() == "":
            continue
        parts = line.split("\x1f")
        if len(parts) < 5:
            continue
        parents = [parent for parent in parts[1].split() if parent != ""]
        try:
            unix = int(parts[4].strip())
        except ValueError:
            unix = 0
        commits.append(
            RunnerWorkspaceCommit(
                id=parts[0].strip(),
                parent_ids=parents,
                message=parts[2],
                author=parts[3],
                timestamp=unix * 1000,
            )
        )
    return {"repository": label, "branch": branch, "head": head, "commits": commits}


async def runner_collect_workspace_commit_files(
    ctx: Any, root: str, repositories: list[Any], name: str, commit_id: str
) -> list[RunnerWorkspaceCommitFile]:
    commit, ok = runner_safe_git_object_id(commit_id)
    if not ok:
        raise ValueError("invalid commit id")
    path, label, found = runner_find_workspace_repository(root, repositories, name)
    if not found:
        raise ValueError("repository not found")
    if not os.path.exists(os.path.join(path, ".git")):
        return []
    try:
        out = await _read_git(
            ctx,
            path,
            "diff-tree",
            "--no-commit-id",
            "--name-status",
            "-r",
            "--root",
            "--no-renames",
            "-z",
            commit,
            timeout=5.0,
        )
    except Exception as exc:
        raise RuntimeError(f"read commit files: {exc}") from exc
    items = out.split(b"\x00")
    files: list[RunnerWorkspaceCommitFile] = []
    index = 0
    while index + 1 < len(items):
        status_value = items[index].decode("utf-8", errors="replace").strip()
        rel = items[index + 1].decode("utf-8", errors="replace").strip()
        index += 2
        if status_value == "" or rel == "":
            continue
        full = _slash_join(label, rel)
        if runner_workspace_path_sensitive(full):
            continue
        files.append(RunnerWorkspaceCommitFile(path=full, status=status_value[0]))
    return files


async def runner_read_workspace_git_blob(
    ctx: Any, root: str, repositories: list[Any], raw: str, ref: str
) -> tuple[str, int]:
    obj, ok = runner_safe_git_object_id(ref)
    if not ok:
        raise ValueError("invalid git ref")
    rel = runner_workspace_logical_path(raw)
    for repository in runner_workspace_repository_roots(root, repositories):
        file_rel = rel
        if repository.label != "":
            prefix = repository.label.rstrip("/") + "/"
            if not rel.startswith(prefix) and rel != repository.label:
                continue
            file_rel = rel.removeprefix(prefix)
        if not os.path.exists(os.path.join(repository.path, ".git")):
            continue
        try:
            out = await _read_git(ctx, repository.path, "show", obj + ":" + file_rel, timeout=5.0)
        except Exception:
            return "", 0
        if len(out) > runnerWorkspaceFileLimit:
            return (
                bytes(out[:runnerWorkspaceFileLimit]).decode("utf-8", errors="replace"),
                runnerWorkspaceFileLimit,
            )
        if b"\x00" in out:
            raise ValueError("binary files cannot be previewed")
        return out.decode("utf-8", errors="replace"), len(out)
    return "", 0


ensureRunnerBrowser = ensure_runner_browser
handleRunnerWorkspaceBrowser = handle_runner_workspace_browser
readRunnerWorkspace = read_runner_workspace
runnerWorkspaceRoot = runner_workspace_root
runnerWorkspaceError = runner_workspace_error
runnerResolveWorkspacePath = runner_resolve_workspace_path
runnerWorkspacePathSensitive = runner_workspace_path_sensitive
runnerWorkspaceTreeSkipped = runner_workspace_tree_skipped
runnerReadWorkspaceTree = runner_read_workspace_tree
runnerReadWorkspaceFile = runner_read_workspace_file
runnerSearchWorkspace = runner_search_workspace
runnerGitRepositoryName = runner_git_repository_name
runnerGitRepositoryQuery = runner_git_repository_query
runnerCollectWorkspaceGitRepositories = runner_collect_workspace_git_repositories
runnerWorkspaceRepositoryRoots = runner_workspace_repository_roots
runnerCollectWorkspaceChanges = runner_collect_workspace_changes
runnerReadWorkspaceDiff = runner_read_workspace_diff
runnerReadWorkspaceBaseFile = runner_read_workspace_base_file
runnerSafeGitObjectID = runner_safe_git_object_id
runnerWorkspaceLogicalPath = runner_workspace_logical_path
runnerFindWorkspaceRepository = runner_find_workspace_repository
runnerCollectWorkspaceLog = runner_collect_workspace_log
runnerCollectWorkspaceCommitFiles = runner_collect_workspace_commit_files
runnerReadWorkspaceGitBlob = runner_read_workspace_git_blob

__all__ = [
    "RunnerRepositoryRoot",
    "RunnerWorkspaceChange",
    "RunnerWorkspaceCommit",
    "RunnerWorkspaceCommitFile",
    "RunnerWorkspaceEntry",
    "RunnerWorkspaceSearchResult",
    "bind_workspace",
    "ensure_runner_browser",
    "handle_runner_workspace_browser",
    "read_runner_workspace",
    "runnerBrowserReads",
    "runnerGitRepositoryName",
    "runnerGitRepositoryQuery",
    "runnerRepositoryRoot",
    "runnerResolveWorkspacePath",
    "runnerSafeGitObjectID",
    "runnerSearchWorkspace",
    "runnerWorkspaceChange",
    "runnerWorkspaceCommit",
    "runnerWorkspaceCommitFile",
    "runnerWorkspaceEntry",
    "runnerWorkspaceError",
    "runnerWorkspaceFileLimit",
    "runnerWorkspaceLogLimit",
    "runnerWorkspaceLogicalPath",
    "runnerWorkspacePathSensitive",
    "runnerWorkspacePayload",
    "runnerWorkspaceRepositoryRoots",
    "runnerWorkspaceRoot",
    "runnerWorkspaceSearchResult",
    "runnerWorkspaceTreeLimit",
    "runnerWorkspaceTreeSkipped",
    "runner_collect_workspace_changes",
    "runner_collect_workspace_commit_files",
    "runner_collect_workspace_git_repositories",
    "runner_collect_workspace_log",
    "runner_find_workspace_repository",
    "runner_git_repository_name",
    "runner_git_repository_query",
    "runner_read_workspace_base_file",
    "runner_read_workspace_diff",
    "runner_read_workspace_file",
    "runner_read_workspace_git_blob",
    "runner_read_workspace_tree",
    "runner_resolve_workspace_path",
    "runner_safe_git_object_id",
    "runner_search_workspace",
    "runner_workspace_error",
    "runner_workspace_logical_path",
    "runner_workspace_path_sensitive",
    "runner_workspace_repository_roots",
    "runner_workspace_root",
    "runner_workspace_tree_skipped",
    "safe_workspace_component",
    "valid_workspace_owner",
    "workspace_base",
    "workspace_root_settings",
]