"""Preview lifecycle, sessions, uploads and reconciliation.

Persistence calls accept the async ``PreviewsRepo`` in hhcortex.repo.previews as well as duck-typed fakes or synchronous compatibility stores.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import inspect
import logging
import os
import posixpath
import secrets
import tempfile
import threading
from typing import Any

from .. import domain
from ..domain import constants, repository_preview
from ..domain import preview as preview_rules
from ..domain.models import (
    PreviewSession,
    Run,
    RunnerPreviewArchiveSpec,
    RunPreview,
)
from .archive import archive_dir, inspect_tar_zst, read_tar_zst_member
from .config import (
    DEFAULT_FINALIZE_AFTER,
    DEFAULT_RETENTION,
    MAX_RETENTION,
    Config,
    load_config,
)
from .download import open_download as _open_download_impl
from .gateway import GatewayMixin, bundle_key, repository_preview_site
from .path import (
    ErrLimitExceeded,
    ErrMissingIndex,
    ErrPreviewBusy,
    ErrPreviewGone,
    ErrPreviewNotFound,
    ErrPreviewSiteNotFound,
    PreviewError,
    preview_base_path,
    sanitize_rel_path,
)
from .store import DBStore, Limits

log = logging.getLogger(__name__)


def _camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(part[:1].upper() + part[1:] for part in parts[1:])


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        camel = _camel(name)
        return obj.get(camel, default)
    if hasattr(obj, name):
        return getattr(obj, name)
    camel = _camel(name)
    if hasattr(obj, camel):
        return getattr(obj, camel)
    return default


def _find_method(obj: Any, *names: str):
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            return method
    return None


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _repo_call(repo: Any, *names: str, args: tuple = (), kwargs: dict | None = None, default: Any = None):
    method = _find_method(repo, *names)
    if method is None:
        return default
    return await _maybe_await(method(*args, **(kwargs or {})))


def _header(request: Any, name: str) -> str:
    if request is None:
        return ""
    headers = getattr(request, "headers", None)
    if headers is None:
        return ""
    value = headers.get(name)
    if value is not None:
        return str(value)
    lowered = name.lower()
    for key, val in headers.items():
        if str(key).lower() == lowered:
            return str(val)
    return ""


def _request_host(request: Any) -> str:
    if request is None:
        return ""
    host = _header(request, "Host")
    if host:
        return host
    host = getattr(request, "host", None)
    if isinstance(host, str) and host:
        return host
    url = getattr(request, "url", None)
    if url is not None:
        return getattr(url, "netloc", "") or ""
    return ""


def _request_tls(request: Any) -> Any:
    if request is None:
        return None
    if hasattr(request, "tls"):
        return request.tls
    scheme = getattr(request, "scheme", None)
    if isinstance(scheme, str):
        return object() if scheme == "https" else None
    url = getattr(request, "url", None)
    if url is not None:
        return object() if getattr(url, "scheme", "") == "https" else None
    return None


def _ctx_check(ctx: Any) -> None:
    if ctx is None:
        return
    fn = getattr(ctx, "raise_if_cancelled", None)
    if callable(fn):
        fn()
        return
    fn = getattr(ctx, "throw_if_cancelled", None)
    if callable(fn):
        fn()
        return
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        if cancelled():
            raise asyncio.CancelledError()
        return
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set) and is_set():
        raise asyncio.CancelledError()


def _clock_now(clock) -> dt.datetime:
    value = clock() if clock is not None else dt.datetime.now(dt.UTC)
    if value is None:
        value = dt.datetime.now(dt.UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def _align(value: dt.datetime | None, reference: dt.datetime) -> dt.datetime:
    if value is None:
        return reference
    if reference.tzinfo is not None and value.tzinfo is None:
        return value.replace(tzinfo=reference.tzinfo)
    if reference.tzinfo is None and value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _contract_static(contract) -> bool:
    return preview_rules.preview_contract_static(contract)


def _contract_index(contract) -> str:
    return preview_rules.preview_contract_index(contract)


def _contract_kind(contract) -> str:
    return preview_rules.preview_contract_kind_or_static(contract)


def _contract_source(contract) -> str:
    return preview_rules.preview_contract_source_or_dist(contract)


def _contract_retention(contract) -> float:
    return preview_rules.preview_contract_retention(contract).total_seconds()


def _preview_has_repository_sites(preview: RunPreview) -> bool:
    return repository_preview.run_preview_has_repository_sites(preview)


def _serveable(preview: RunPreview) -> bool:
    return preview_rules.run_preview_serveable(preview)


def new_opaque_token() -> tuple[str, str]:
    plain = secrets.token_hex(16)
    return plain, hash_token(plain)


def hash_token(plain: str) -> str:
    return hashlib.sha256((plain or "").encode("utf-8")).hexdigest()


def token_hash_equal(plain: str, expected: str) -> bool:
    return hash_token(plain) == expected


def clip_preview_error(msg: str) -> str:
    msg = (msg or "").strip()
    if len(msg) > 800:
        return msg[:800]
    return msg


def preview_entry_exists(workspace: str, contract) -> bool:
    if not (workspace or "").strip() or contract is None:
        return False
    try:
        source = sanitize_rel_path(_contract_source(contract))
        index = sanitize_rel_path(_contract_index(contract))
    except PreviewError:
        return False
    full = os.path.join(workspace, *source.split("/"), *index.split("/"))
    try:
        os.stat(full)
    except OSError:
        return False
    return True


class Service(GatewayMixin):
    """Preview service. Storage/repository operations are async."""

    def __init__(self, repo, store=None, cfg: Config | None = None, now=None) -> None:
        self.repo = repo
        if store is None and repo is not None:
            store = DBStore(repo)
        self.store = store
        self.cfg = cfg if cfg is not None else Config()
        self.host = None
        self.now = now
        self.archive_mu = threading.Lock()
        self.archiving: set[str] = set()
        self.routed_mu = threading.Lock()
        self.routed: dict[str, bool] = {}
        self._tasks: set[asyncio.Task] = set()

    @property
    def archiveMu(self):
        return self.archive_mu

    @property
    def routedMu(self):
        return self.routed_mu

    def set_host(self, host) -> None:
        self.host = host

    SetHost = set_host

    def enabled(self) -> bool:
        return self is not None

    Enabled = enabled

    def config(self) -> Config:
        if self is None:
            return Config()
        return self.cfg

    Config = config

    def clock(self) -> dt.datetime:
        return _clock_now(self.now)

    def limits(self) -> Limits:
        return Limits(
            max_files=self.cfg.max_files,
            max_compressed=self.cfg.max_compressed,
            max_expanded=self.cfg.max_expanded,
        )

    async def begin_finalization(self, run: Run) -> bool:
        return await self._begin_finalization(run, False)

    async def archive_built_preview(self, run: Run) -> bool:
        return await self._begin_finalization(run, True)

    BeginFinalization = begin_finalization
    ArchiveBuiltPreview = archive_built_preview

    async def _begin_finalization(self, run: Run, from_build: bool) -> bool:
        if self is None or not self.enabled():
            return False
        contract = run.workflow_snapshot.preview
        if not _contract_static(contract):
            return False
        source = repository_preview.run_built_preview_source(run)
        try:
            sanitize_rel_path(source)
        except PreviewError as exc:
            await self.fail_new(run, contract, exc)
            return False
        try:
            sanitize_rel_path(_contract_index(contract))
        except PreviewError as exc:
            await self.fail_new(run, contract, exc)
            return False
        now = self.clock()
        execution = run.execution_context
        preview = RunPreview(
            id=preview_rules.preview_id(run.id),
            run_id=run.id,
            project_id=run.workflow_snapshot.project_id,
            kind=_contract_kind(contract),
            status=constants.PreviewPending,
            source_path=source,
            entry_file=_contract_index(contract),
            spa_fallback=bool(contract.spa_fallback) if contract is not None else False,
            owner_runner_id=(execution.execution_runner_id or "").strip(),
            created_at=now,
            updated_at=now,
        )
        replaced_key = ""
        existing = await _repo_call(self.repo, "preview_by_run", "PreviewByRun", args=(run.id,))
        if existing is not None:
            if existing.status in (constants.PreviewPending, constants.PreviewArchiving):
                return preview_rules.run_preview_active_hold(existing)
            if existing.status in (
                constants.PreviewReady,
                constants.PreviewSkipped,
                constants.PreviewDeleted,
                constants.PreviewDeleting,
                constants.PreviewExpired,
            ):
                if not from_build:
                    return False
            if existing.status == constants.PreviewReady:
                replaced_key = existing.storage_key
            preview = existing
            preview.status = constants.PreviewPending
            preview.source_path = source
            preview.entry_file = _contract_index(contract)
            preview.spa_fallback = bool(contract.spa_fallback) if contract is not None else False
            preview.error_text = ""
            preview.storage_key = ""
            preview.content_sha256 = ""
            preview.compressed_size = 0
            preview.expanded_size = 0
            preview.file_count = 0
            preview.upload_token_hash = ""
            preview.archive_lease_until = None
            preview.created_at = now
            preview.updated_at = now
        if not from_build and not _preview_has_repository_sites(preview) and self.host is not None:
            facts, facts_ok = await self._host_facts(run.id)
            if facts_ok:
                skip = not bool(_get(facts, "frontend", False))
            else:
                workspace = await self._host_workspace(run.id)
                skip = self.should_skip_non_frontend(run, workspace)
            if skip:
                await self.skip(run, "工作区没有前端工程，已跳过预览")
                return False
        try:
            await _repo_call(self.repo, "put_preview", "PutPreview", args=(preview,))
        except Exception as exc:
            log.warning("preview create %s: %s", run.id, exc)
            return False
        if replaced_key and self.store is not None:
            try:
                n = await _repo_call(
                    self.repo, "count_ready_storage_key", "CountReadyStorageKey", args=(replaced_key,), default=0
                )
                if n == 0:
                    try:
                        await self._store_delete(replaced_key)
                    except Exception as exc:
                        log.warning("preview replace blob %s: %s", run.id, exc)
            except Exception:
                pass
        until = now + dt.timedelta(seconds=self.cfg.finalization_timeout or 0.0)
        try:
            await _repo_call(
                self.repo, "set_run_workspace_cleanup_hold", "SetRunWorkspaceCleanupHold", args=(run.id, until)
            )
        except Exception as exc:
            log.warning("preview hold %s: %s", run.id, exc)
            return False
        await self._event(run.id, "preview.archive.queued", "preview finalizer queued for " + source)
        if self.host is None:
            return True
        runner_id = (execution.execution_runner_id or "").strip()
        if runner_id and execution.execution_mode == constants.ExecutionModeRunner:
            try:
                token, token_hash = new_opaque_token()
            except Exception as exc:
                await self.fail(preview, exc)
                return False
            preview.status = constants.PreviewArchiving
            preview.upload_token_hash = token_hash
            preview.upload_max_bytes = self.cfg.max_compressed
            preview.upload_expires_at = until
            preview.owner_runner_id = runner_id
            try:
                await _repo_call(self.repo, "put_preview", "PutPreview", args=(preview,))
            except Exception as exc:
                await self.fail(preview, exc)
                return False
            spec = RunnerPreviewArchiveSpec(
                preview_id=preview.id,
                run_id=run.id,
                source_path=source,
                index_file=_contract_index(contract),
                spa_fallback=bool(contract.spa_fallback) if contract is not None else False,
                max_files=self.cfg.max_files,
                max_bytes=self.cfg.max_compressed,
                upload_url="/runners/previews/" + preview.id + "/content",
                upload_token=token,
            )
            try:
                await self._host_call("queue_preview_archive", "QueuePreviewArchive", run, spec)
            except Exception as exc:
                await self.fail(preview, exc)
                return False
            await self._event(run.id, "preview.archive.started", "waiting for runner to archive " + source)
            return True
        task = asyncio.create_task(self.finalize_local(run, preview))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    def _try_local_archive(self, preview_id: str) -> bool:
        with self.archive_mu:
            if preview_id in self.archiving:
                return False
            self.archiving.add(preview_id)
            return True

    def _end_local_archive(self, preview_id: str) -> None:
        with self.archive_mu:
            self.archiving.discard(preview_id)

    async def finalize_local(self, run: Run, preview: RunPreview) -> None:
        workspace = ""
        if self.host is not None:
            workspace = await self._host_workspace(run.id)
        try:
            await self.archive_local(run, preview, workspace)
        except Exception as exc:
            if not isinstance(exc, (ErrPreviewBusy, ErrPreviewGone)):
                await self.fail(preview, exc)

    async def archive_local(self, run: Run, preview: RunPreview, workspace: str, ctx: Any = None) -> None:
        if not (workspace or "").strip():
            raise PreviewError("run workspace is not available for preview archive")
        if not self._try_local_archive(preview.id):
            raise ErrPreviewBusy()
        try:
            lease = self.cfg.finalization_timeout or DEFAULT_FINALIZE_AFTER
            now = self.clock()
            live, claimed = await self._repo_claim(preview.id, now, now + dt.timedelta(seconds=lease))
            if not claimed:
                raise ErrPreviewBusy()
            preview = live
            await self._event(run.id, "preview.archive.started", "archiving " + preview.source_path)
            tmp = tempfile.NamedTemporaryFile(prefix="preview-", suffix=".tar.zst", delete=False)
            tmp_name = tmp.name
            try:
                result = archive_dir(workspace, preview.source_path, preview.entry_file, self.limits(), tmp)
                tmp.flush()
                tmp.seek(0)
                await self._store_put(result.storage_key, tmp, result.compressed_size, result.sha256, ctx)
                await self.mark_ready(preview, result, run)
            except Exception as exc:
                if isinstance(exc, ErrMissingIndex) and not _preview_has_repository_sites(preview):
                    if await self.skip_if_non_frontend(run, workspace, exc):
                        return
                raise
            finally:
                try:
                    tmp.close()
                except Exception:
                    pass
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass
        finally:
            self._end_local_archive(preview.id)

    ArchiveLocal = archive_local

    async def accept_upload(self, preview_id: str, runner_id: str, token: str, body: Any, ctx: Any = None) -> None:
        preview = await _repo_call(self.repo, "preview", "Preview", args=(preview_id,))
        if preview is None:
            raise PreviewError("preview not found")
        if preview.owner_runner_id and preview.owner_runner_id != runner_id:
            raise PreviewError("preview upload runner mismatch")
        if not preview.upload_token_hash or not token_hash_equal(token, preview.upload_token_hash):
            raise PreviewError("preview upload token mismatch")
        now = self.clock()
        if not _is_zero_time(preview.upload_expires_at) and now > _align(preview.upload_expires_at, now):
            raise PreviewError("preview upload token expired")
        if preview.status not in (constants.PreviewPending, constants.PreviewArchiving):
            raise PreviewError("preview is not accepting uploads")
        await self._event(preview.run_id, "preview.archive.uploading", "receiving preview bundle")
        tmp = tempfile.NamedTemporaryFile(prefix="preview-upload-", suffix=".tar.zst", delete=False)
        tmp_name = tmp.name
        try:
            limit = preview.upload_max_bytes or self.cfg.max_compressed
            data = await self._read_upload_body(body)
            if limit > 0 and len(data) > limit:
                raise ErrLimitExceeded("compressed size")
            tmp.write(data)
            tmp.flush()
            tmp.seek(0)
            result = inspect_tar_zst(tmp, preview.entry_file, self.limits())
            tmp.seek(0)
            await self._store_put(result.storage_key, tmp, result.compressed_size, result.sha256, ctx)
            run = await _repo_call(self.repo, "run", "Run", args=(preview.run_id,))
            if run is None:
                run = Run(id=preview.run_id)
            await self.mark_ready(preview, result, run)
        finally:
            try:
                tmp.close()
            except Exception:
                pass
            try:
                os.remove(tmp_name)
            except OSError:
                pass

    AcceptUpload = accept_upload

    async def _read_upload_body(self, body: Any) -> bytes:
        if body is None:
            return b""
        if isinstance(body, (bytes, bytearray, memoryview)):
            return bytes(body)
        if isinstance(body, str):
            return body.encode("utf-8")
        if hasattr(body, "read"):
            value = body.read()
            value = await _maybe_await(value)
            if isinstance(value, str):
                return value.encode("utf-8")
            return bytes(value or b"")
        chunks: list[bytes] = []
        async for chunk in body:
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            chunks.append(bytes(chunk))
        return b"".join(chunks)

    async def mark_ready(self, preview: RunPreview, result, run: Run) -> None:
        now = self.clock()
        retention = self.cfg.default_retention
        contract = run.workflow_snapshot.preview if run is not None else None
        if contract is not None:
            custom = _contract_retention(contract)
            if custom > 0:
                retention = custom
        if retention <= 0 or retention > MAX_RETENTION:
            retention = DEFAULT_RETENTION
        preview.status = constants.PreviewReady
        preview.storage_key = result.storage_key
        preview.content_sha256 = result.sha256
        preview.compressed_size = result.compressed_size
        preview.expanded_size = result.expanded_size
        preview.file_count = result.file_count
        preview.entry_file = result.entry_file
        preview.error_text = ""
        preview.upload_token_hash = ""
        preview.archive_lease_until = None
        preview.expires_at = now + dt.timedelta(seconds=retention)
        preview.updated_at = now
        ok = await _repo_call(
            self.repo,
            "mark_preview_ready_if_archiving",
            "MarkPreviewReadyIfArchiving",
            args=(preview,),
            default=False,
        )
        if not ok:
            raise ErrPreviewGone()
        try:
            await _repo_call(
                self.repo, "clear_run_workspace_cleanup_hold", "ClearRunWorkspaceCleanupHold", args=(preview.run_id,)
            )
        except Exception:
            pass
        await self._event(preview.run_id, "preview.archive.ready", "static preview ready")
        if self.host is not None:
            await self._host_call("release_workspace", "ReleaseWorkspace", preview.run_id)

    def should_skip_non_frontend(self, run: Run, workspace: str) -> bool:
        if not (workspace or "").strip():
            return False
        found, _ = domain.preview_detect.detect_frontend_project(workspace)
        if found:
            return False
        return not preview_entry_exists(workspace, run.workflow_snapshot.preview)

    async def skip_if_non_frontend(self, run: Run, workspace: str, err: BaseException | None) -> bool:
        if err is None or not isinstance(err, ErrMissingIndex):
            return False
        found, _ = domain.preview_detect.detect_frontend_project(workspace)
        if found:
            return False
        await self.skip(run, "工作区没有前端工程，已跳过预览")
        if self.host is not None:
            await self._host_call("release_workspace", "ReleaseWorkspace", run.id)
        return True

    async def skip(self, run: Run, reason: str) -> None:
        if self is None or not self.enabled():
            return
        contract = run.workflow_snapshot.preview
        now = self.clock()
        reason = clip_preview_error(reason)
        if not reason:
            reason = "工作区没有前端工程，已跳过预览"
        preview = RunPreview(
            id=preview_rules.preview_id(run.id),
            run_id=run.id,
            project_id=run.workflow_snapshot.project_id,
            kind=_contract_kind(contract),
            status=constants.PreviewSkipped,
            source_path=_get(contract, "source_path", "") if contract is not None else "",
            entry_file=_contract_index(contract),
            spa_fallback=bool(_get(contract, "spa_fallback", False)) if contract is not None else False,
            error_text=reason,
            created_at=now,
            updated_at=now,
        )
        existing = await _repo_call(self.repo, "preview_by_run", "PreviewByRun", args=(run.id,))
        if existing is not None:
            if existing.status in (
                constants.PreviewReady,
                constants.PreviewSkipped,
                constants.PreviewDeleted,
                constants.PreviewDeleting,
                constants.PreviewExpired,
            ):
                return
            preview = existing
            preview.status = constants.PreviewSkipped
            preview.error_text = reason
            preview.upload_token_hash = ""
            preview.archive_lease_until = None
            preview.updated_at = now
        try:
            await _repo_call(self.repo, "put_preview", "PutPreview", args=(preview,))
        except Exception as exc:
            log.warning("preview skip %s: %s", run.id, exc)
            return
        try:
            await _repo_call(
                self.repo, "clear_run_workspace_cleanup_hold", "ClearRunWorkspaceCleanupHold", args=(preview.run_id,)
            )
        except Exception:
            pass
        if self.host is not None:
            await self._host_call("cancel_preview_archive", "CancelPreviewArchive", preview.run_id)
        await self._event(preview.run_id, "preview.skipped", reason)

    Skip = skip

    async def fail(self, preview: RunPreview, err: BaseException | None) -> None:
        if err is None or isinstance(err, (ErrPreviewBusy, ErrPreviewGone)):
            return
        msg = clip_preview_error(str(err))
        try:
            ok = await _repo_call(
                self.repo,
                "fail_preview_if_open",
                "FailPreviewIfOpen",
                args=(preview.id, msg, self.clock()),
                default=False,
            )
        except Exception as exc:
            log.warning("preview fail persist %s: %s", preview.id, exc)
            return
        if not ok:
            return
        try:
            await _repo_call(
                self.repo, "clear_run_workspace_cleanup_hold", "ClearRunWorkspaceCleanupHold", args=(preview.run_id,)
            )
        except Exception:
            pass
        await self._event(preview.run_id, "preview.archive.failed", msg)
        if self.host is not None:
            await self._host_call("release_workspace", "ReleaseWorkspace", preview.run_id)

    Fail = fail

    async def fail_new(self, run: Run, contract, err: BaseException) -> None:
        now = self.clock()
        preview = RunPreview(
            id=preview_rules.preview_id(run.id),
            run_id=run.id,
            project_id=run.workflow_snapshot.project_id,
            kind=_contract_kind(contract),
            status=constants.PreviewFailed,
            source_path=_get(contract, "source_path", "") if contract is not None else "",
            entry_file=_contract_index(contract),
            error_text=clip_preview_error(str(err)),
            created_at=now,
            updated_at=now,
        )
        try:
            await _repo_call(self.repo, "put_preview", "PutPreview", args=(preview,))
        except Exception:
            pass
        await self._event(run.id, "preview.archive.failed", preview.error_text)

    async def on_archive_task_completed(self, task) -> None:
        if task.action != constants.RunnerTaskActionArchivePreview:
            return
        preview = await _repo_call(self.repo, "preview_by_run", "PreviewByRun", args=(task.run_id,))
        if preview is None:
            return
        if preview.status == constants.PreviewReady:
            try:
                await _repo_call(
                    self.repo,
                    "clear_run_workspace_cleanup_hold",
                    "ClearRunWorkspaceCleanupHold",
                    args=(preview.run_id,),
                )
            except Exception:
                pass
            if self.host is not None:
                await self._host_call("release_workspace", "ReleaseWorkspace", preview.run_id)
            return
        if task.status == constants.RunnerTaskSuccess:
            return
        await self.fail(preview, PreviewError((task.error or "").strip()))

    OnArchiveTaskCompleted = on_archive_task_completed

    async def reconcile(self) -> None:
        if self is None or not self.enabled():
            return
        now = self.clock()
        pending = await _repo_call(
            self.repo, "previews_by_status", "PreviewsByStatus", args=(constants.PreviewPending,), default=[]
        ) or []
        for preview in pending:
            await self.reconcile_one(preview, now)
        archiving = await _repo_call(
            self.repo, "previews_by_status", "PreviewsByStatus", args=(constants.PreviewArchiving,), default=[]
        ) or []
        for preview in archiving:
            await self.reconcile_one(preview, now)
        expired = await _repo_call(
            self.repo, "expired_ready_previews", "ExpiredReadyPreviews", args=(now,), default=[]
        ) or []
        for preview in expired:
            await self.expire(preview)
        await self.sweep_orphans(now)

    Reconcile = reconcile

    async def reconcile_one(self, preview: RunPreview, now: dt.datetime) -> None:
        run = await _repo_call(self.repo, "run", "Run", args=(preview.run_id,))
        if run is None:
            await self.fail(preview, PreviewError("run missing during preview reconcile"))
            return
        created = preview.created_at if preview.created_at is not None else dt.datetime.min
        timeout_at = _align(created, now) + dt.timedelta(seconds=self.cfg.finalization_timeout or 0.0)
        if not _is_zero_time(preview.upload_expires_at):
            exp = _align(preview.upload_expires_at, now)
            timeout_at = min(timeout_at, exp)
        if now > timeout_at:
            await self.fail(preview, PreviewError("preview finalization timed out"))
            return
        execution = run.execution_context
        if preview.owner_runner_id and execution.execution_mode == constants.ExecutionModeRunner:
            return
        if self.host is None:
            return
        workspace = await self._host_workspace(run.id)
        try:
            await self.archive_local(run, preview, workspace)
        except Exception as exc:
            if isinstance(exc, (ErrPreviewBusy, ErrPreviewGone)):
                return
            await self.fail(preview, exc)

    async def expire(self, preview: RunPreview) -> None:
        preview.status = constants.PreviewDeleting
        preview.updated_at = self.clock()
        try:
            await _repo_call(self.repo, "put_preview", "PutPreview", args=(preview,))
        except Exception:
            pass
        if preview.storage_key:
            try:
                n = await _repo_call(
                    self.repo, "count_ready_storage_key", "CountReadyStorageKey", args=(preview.storage_key,), default=0
                )
                if n == 0:
                    try:
                        await self._store_delete(preview.storage_key)
                    except Exception:
                        pass
            except Exception:
                pass
        preview.status = constants.PreviewExpired
        preview.storage_key = ""
        try:
            await _repo_call(self.repo, "put_preview", "PutPreview", args=(preview,))
        except Exception:
            pass
        await self._event(preview.run_id, "preview.expired", "preview bundle expired")

    async def sweep_orphans(self, now: dt.datetime) -> None:
        _ = now

    async def create_session(self, preview: RunPreview, req: Any, backend_url: str = "") -> tuple[PreviewSession, str]:
        if not _serveable(preview):
            raise PreviewError("preview is not ready")
        if not (backend_url or "").strip() and (preview.backend_url or "").strip():
            backend_url = preview.backend_url.strip()
        normalized = preview_rules.normalize_preview_backend_url(backend_url)
        token, token_hash = new_opaque_token()
        now = self.clock()
        session = PreviewSession(
            preview_id=preview.id,
            token_hash=token_hash,
            backend_url=normalized,
            expires_at=now + dt.timedelta(seconds=self.cfg.session_ttl or 0.0),
            created_at=now,
        )
        await _repo_call(self.repo, "put_preview_session", "PutPreviewSession", args=(session,))
        stored = await _repo_call(
            self.repo, "preview_session_by_token_hash", "PreviewSessionByTokenHash", args=(token_hash,)
        )
        if stored is not None:
            session = stored
        try:
            await _repo_call(self.repo, "mark_preview_accessed", "MarkPreviewAccessed", args=(preview.id, now))
        except Exception:
            pass
        return session, self.public_url(token, req)

    CreateSession = create_session

    async def set_preview_backend(self, preview_id: str, backend_url: str) -> RunPreview:
        preview = await _repo_call(self.repo, "preview", "Preview", args=(preview_id,))
        if preview is None:
            raise ErrPreviewNotFound()
        normalized = preview_rules.normalize_preview_backend_url(backend_url)
        await _repo_call(
            self.repo, "update_preview_backend_url", "UpdatePreviewBackendURL", args=(preview.id, normalized)
        )
        preview.backend_url = normalized
        return preview

    SetPreviewBackend = set_preview_backend

    async def set_preview_site_backend(self, p: RunPreview, site: str, backend_url: str, ctx: Any = None) -> RunPreview:
        if not _preview_has_repository_sites(p) or site == "" or repository_preview_site(site) != site:
            raise ErrPreviewSiteNotFound()
        if not _serveable(p):
            raise PreviewError("preview is not ready")
        normalized = preview_rules.normalize_preview_backend_url(backend_url)
        try:
            await self.read_member(p, posixpath.join(site, p.entry_file))
        except FileNotFoundError:
            raise ErrPreviewSiteNotFound() from None
        except ErrPreviewNotFound:
            raise
        return await _repo_call(
            self.repo,
            "update_preview_site_backend",
            "UpdatePreviewSiteBackend",
            args=(p, site, normalized),
        )

    SetPreviewSiteBackend = set_preview_site_backend

    async def lookup_session(self, token: str) -> tuple[PreviewSession, RunPreview, bool]:
        token_hash = hash_token(token)
        session = await _repo_call(
            self.repo, "preview_session_by_token_hash", "PreviewSessionByTokenHash", args=(token_hash,)
        )
        if session is None or not preview_rules.preview_session_live(session, self.clock()):
            return PreviewSession(), RunPreview(), False
        preview = await _repo_call(self.repo, "preview", "Preview", args=(session.preview_id,))
        if preview is None or not _serveable(preview):
            return PreviewSession(), RunPreview(), False
        run = await _repo_call(self.repo, "run", "Run", args=(preview.run_id,))
        if run is None:
            return PreviewSession(), RunPreview(), False
        return session, preview, True

    LookupSession = lookup_session

    async def renew_session(self, session: PreviewSession) -> None:
        now = self.clock()
        try:
            await _repo_call(
                self.repo,
                "touch_preview_session",
                "TouchPreviewSession",
                args=(session.id, now + dt.timedelta(seconds=self.cfg.session_ttl or 0.0), now),
            )
            await _repo_call(self.repo, "mark_preview_accessed", "MarkPreviewAccessed", args=(session.preview_id, now))
        except Exception:
            pass

    RenewSession = renew_session

    async def revoke_session(self, session_id: str) -> None:
        await _repo_call(
            self.repo, "revoke_preview_session", "RevokePreviewSession", args=(session_id, self.clock())
        )

    RevokeSession = revoke_session

    async def delete_preview(self, preview: RunPreview) -> None:
        preview.status = constants.PreviewDeleting
        await _repo_call(self.repo, "put_preview", "PutPreview", args=(preview,))
        if preview.storage_key:
            try:
                n = await _repo_call(
                    self.repo, "count_ready_storage_key", "CountReadyStorageKey", args=(preview.storage_key,), default=0
                )
                if n == 0:
                    try:
                        await self._store_delete(preview.storage_key)
                    except Exception:
                        pass
            except Exception:
                pass
        await _repo_call(self.repo, "delete_preview", "DeletePreview", args=(preview.id,))
        await self._event(preview.run_id, "preview.deleted", "preview deleted")

    DeletePreview = delete_preview

    async def delete_for_run(self, run_id: str) -> None:
        if self is None or not self.enabled():
            return
        preview = await _repo_call(self.repo, "preview_by_run", "PreviewByRun", args=(run_id,))
        if preview is None:
            return
        if self.host is not None:
            await self._host_call("cancel_preview_archive", "CancelPreviewArchive", run_id)
        try:
            await _repo_call(
                self.repo, "clear_run_workspace_cleanup_hold", "ClearRunWorkspaceCleanupHold", args=(run_id,)
            )
        except Exception:
            pass
        await self.delete_preview(preview)

    DeleteForRun = delete_for_run

    def public_url(self, token: str, req: Any) -> str:
        scheme, host = self.public_origin(req)
        return scheme + "://" + host + preview_base_path(token) + "/"

    PublicURL = public_url

    def public_origin(self, req: Any) -> tuple[str, str]:
        scheme = self.cfg.public_scheme or "https"
        if req is not None:
            proto = _header(req, "X-Forwarded-Proto").strip()
            if proto:
                scheme = proto.split(",")[0].strip()
            elif _request_tls(req) is None:
                scheme = "http"
        host = (self.cfg.public_host or "").strip()
        if not host and req is not None:
            host = _request_host(req)
        if not host:
            host = "127.0.0.1"
        return scheme, host

    async def _event(self, run_id: str, typ: str, msg: str) -> None:
        if self.host is None:
            return
        await self._host_call("append_run_event", "AppendRunEvent", run_id, typ, msg)

    async def _host_call(self, snake: str, camel: str, *args) -> Any:
        method = _find_method(self.host, snake, camel)
        if method is None:
            return None
        return await _maybe_await(method(*args))

    async def _host_workspace(self, run_id: str) -> str:
        value = await self._host_call("run_workspace", "RunWorkspace", run_id)
        return value or ""

    async def _host_facts(self, run_id: str):
        method = _find_method(self.host, "run_workspace_facts", "RunWorkspaceFacts")
        if method is None:
            return None, False
        value = await _maybe_await(method(run_id))
        if isinstance(value, tuple) and len(value) == 2:
            return value[0], bool(value[1])
        if value is None:
            return None, False
        return value, True

    async def _repo_claim(self, preview_id: str, now: dt.datetime, until: dt.datetime):
        method = _find_method(self.repo, "claim_preview_archive", "ClaimPreviewArchive")
        if method is None:
            return RunPreview(), False
        value = await _maybe_await(method(preview_id, now, until))
        if isinstance(value, tuple) and len(value) == 2:
            return value[0], bool(value[1])
        return RunPreview(), False

    async def _store_put(self, key: str, src, size: int, sha: str, ctx: Any = None) -> None:
        _ctx_check(ctx)
        method = _find_method(self.store, "put", "Put")
        if method is None:
            raise PreviewError("preview store is not configured")
        if ctx is not None:
            try:
                value = method(key, src, size, sha, ctx=ctx)
            except TypeError:
                value = method(key, src, size, sha)
        else:
            try:
                value = method(key, src, size, sha)
            except TypeError:
                value = method(ctx, key, src, size, sha)
        await _maybe_await(value)

    async def _store_open(self, key: str):
        method = _find_method(self.store, "open", "Open")
        if method is None:
            raise PreviewError("preview store is not configured")
        return await _maybe_await(method(key))

    async def _store_delete(self, key: str) -> None:
        method = _find_method(self.store, "delete", "Delete")
        if method is None:
            return
        await _maybe_await(method(key))

    async def open_download(self, preview: RunPreview, ctx: Any = None):
        return await _open_download_impl(self, preview, ctx)

    OpenDownload = open_download

    async def read_member(self, preview: RunPreview, name: str) -> bytes:
        key = bundle_key(preview)
        if not key:
            raise FileNotFoundError(name)
        obj, _ = await self._store_open(key)
        try:
            return read_tar_zst_member(obj, name, self.limits())
        finally:
            close = getattr(obj, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass

    async def _routed_bundle(self, request: Any, preview: RunPreview, site: str) -> bool:
        key = bundle_key(preview)
        cache_key = key + ":" + site
        with self.routed_mu:
            if cache_key in self.routed:
                return self.routed[cache_key]
        try:
            obj, _ = await self._store_open(key)
        except Exception:
            return True
        try:
            from .archive import uses_history_api

            routed = uses_history_api(obj, self.limits(), site)
        except Exception:
            routed = True
        finally:
            close = getattr(obj, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass
        with self.routed_mu:
            self.routed[cache_key] = routed
        return routed


NewService = Service


def loadConfig() -> Config:
    return load_config()


def clipPreviewError(msg: str) -> str:
    return clip_preview_error(msg)


def hashToken(plain: str) -> str:
    return hash_token(plain)


def newOpaqueToken() -> tuple[str, str]:
    return new_opaque_token()


def tokenHashEqual(plain: str, expected: str) -> bool:
    return token_hash_equal(plain, expected)


def previewEntryExists(workspace: str, contract) -> bool:
    return preview_entry_exists(workspace, contract)


__all__ = [
    "Config",
    "NewService",
    "Service",
    "clipPreviewError",
    "clip_preview_error",
    "hashToken",
    "hash_token",
    "loadConfig",
    "newOpaqueToken",
    "new_opaque_token",
    "previewEntryExists",
    "preview_entry_exists",
    "tokenHashEqual",
    "token_hash_equal",
]
