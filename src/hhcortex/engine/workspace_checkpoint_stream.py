"""Streaming conversation workspace checkpoint save and restore."""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import io
import os
import tempfile
from typing import Any

from hhcortex.domain.constants import (
    RunnerWorkspaceOperationCheckpoint,
    RunnerWorkspaceOperationCheckpointAppend,
    RunnerWorkspaceOperationCheckpointClose,
    RunnerWorkspaceOperationCheckpointCommit,
    RunnerWorkspaceOperationCheckpointExport,
    RunnerWorkspaceOperationCheckpointRead,
    RunnerWorkspaceOperationCheckpointStatus,
    RunnerWorkspaceOperationCheckpointUpload,
    RunnerWorkspaceOperationInfo,
    RunnerWorkspaceOperationRestore,
    WorkspaceErrorMissing,
    WorkspaceErrorTerminalActive,
)
from hhcortex.domain.models import (
    RunnerWorkspaceRequest,
    RunnerWorkspaceResponse,
    WorkspaceCheckpointTransfer,
)
from hhcortex.repo.errors import WorkspaceInUseError

from ._common import maybe_await, repo_call
from .conversation_sop import ERR_WORKSPACE_TERMINAL_ACTIVE
from .workspace_busy import runner_workspace_busy
from .workspace_owner import workspace_run_id

try:
    from hhcortex.runtime.workspace_checkpoint import (
        WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES,
        WORKSPACE_CHECKPOINT_CHUNK_BYTES,
        WORKSPACE_CHECKPOINT_MAX_BYTES,
    )
except Exception:
    WORKSPACE_CHECKPOINT_MAX_BYTES = 12 << 20
    WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES = 512 << 20
    WORKSPACE_CHECKPOINT_CHUNK_BYTES = 4 << 20

legacy_checkpoint_terminal_active = "workspace terminal is still active"


def legacy_checkpoint_missing_path(message: str) -> bool:
    return (
        (message or "").endswith(": no such file or directory")
        or (message or "").endswith(": The system cannot find the path specified.")
        or (message or "").endswith(": The system cannot find the file specified.")
    )


def workspace_checkpoint_response_error(response: Any) -> BaseException | None:
    error = getattr(response, "error", "") or ""
    status = int(getattr(response, "status", 0) or 0)
    if error == "" and status < 400:
        return None
    code = getattr(response, "code", "") or ""
    if code == WorkspaceErrorTerminalActive or error == legacy_checkpoint_terminal_active:
        return RuntimeError(f"{ERR_WORKSPACE_TERMINAL_ACTIVE}（{error}）")
    if runner_workspace_busy(response):
        return WorkspaceInUseError()
    if code == WorkspaceErrorMissing or status == 404:
        return FileNotFoundError(f"file does not exist: {error}")
    return RuntimeError(f"workspace checkpoint request failed (HTTP {status}): {error}")


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    if isinstance(ctx, dict):
        return bool(ctx.get("cancelled"))
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            return False
    return False


def _is_not_exist(err: BaseException) -> bool:
    if isinstance(err, FileNotFoundError):
        return True
    if isinstance(err, OSError) and getattr(err, "errno", None) == errno.ENOENT:
        return True
    return False


def _payload_dict(payload: Any) -> dict[str, Any]:
    if payload is None:
        return {}
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        import json

        if not payload.strip():
            return {}
        data = json.loads(payload)
        return data if isinstance(data, dict) else {}
    to_wire = getattr(payload, "to_wire", None)
    if callable(to_wire):
        data = to_wire()
        return data if isinstance(data, dict) else {}
    return {}


async def _unwrap_response(result: Any) -> tuple[Any, BaseException | None]:
    if isinstance(result, tuple) and len(result) == 2:
        response, error = result
        if error is not None:
            if isinstance(error, BaseException):
                return response, error
            return response, RuntimeError(str(error))
        return response, None
    return result, None


def _utcnow() -> Any:
    import datetime as dt

    return dt.datetime.now(dt.UTC)


class _HashWriter:
    def __init__(self, destination: Any, *args: Any, **kwargs: Any) -> None:
        self.destination = destination
        self._args = args
        self._kwargs = kwargs
        self.hasher = hashlib.sha256()

    def write(self, data: Any) -> Any:
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.hasher.update(data)
        return self.destination.write(data)

    def reset_hash(self) -> None:
        self.hasher = hashlib.sha256()

    def hexdigest(self) -> str:
        return self.hasher.hexdigest()


class _EmptyHashWriter:
    def __init__(self, destination: Any) -> None:
        self.destination = destination

    def write(self, data: Any) -> Any:
        return self.destination.write(data)

    def reset_hash(self) -> None:
        pass

    def hexdigest(self) -> str:
        return ""


def _write_all(destination: Any, data: bytes) -> None:
    result = destination.write(data)
    if isinstance(result, int) and result < len(data):
        remaining = data[result:]
        while remaining:
            written = destination.write(remaining)
            if not isinstance(written, int) or written <= 0:
                break
            remaining = remaining[written:]


class WorkspaceCheckpointStreamMixin:
    """Engine methods for workspace checkpoint streams."""

    async def save_conversation_workspace(
        self, ctx: Any, run: Any, token: str, previous: Any = None
    ) -> None:
        file = tempfile.TemporaryFile()
        try:
            destination: Any
            if previous is not None:
                destination = _HashWriter(file)
            else:
                destination = file
            runner_id = await maybe_await(self.default_execution_runner(run))
            foreign = False
            if not runner_id:
                foreign = bool(await maybe_await(self.foreign_workspace_bind(run)))
            if runner_id or foreign:
                try:
                    await maybe_await(self.download_conversation_checkpoint(ctx, run, destination))
                except BaseException as err:
                    if (
                        previous is not None
                        and not runner_id
                        and _is_not_exist(err)
                        and await maybe_await(self.worker_workspace_missing(ctx, run, token))
                    ):
                        return await maybe_await(
                            self.reuse_workspace_checkpoint(ctx, run.id, token, previous)
                        )
                    raise
                file.seek(0)
                from hhcortex.runtime.workspace_checkpoint import (
                    validate_workspace_checkpoint_from,
                )

                await maybe_await(validate_workspace_checkpoint_from(file))
            else:
                root_result = await maybe_await(self.local_run_workspace(run))
                if isinstance(root_result, tuple) and len(root_result) == 2:
                    root, reason = root_result
                else:
                    root, reason = root_result, ""
                if reason:
                    raise RuntimeError(str(reason))
                try:
                    from hhcortex.runtime.workspace_checkpoint import (
                        create_workspace_checkpoint_to_context,
                    )

                    await maybe_await(
                        create_workspace_checkpoint_to_context(ctx, root, destination)
                    )
                except BaseException as err:
                    if not _is_not_exist(err):
                        raise
                    try:
                        os.lstat(root)
                        root_exists = True
                    except OSError:
                        root_exists = False
                    if root_exists:
                        raise
                    if previous is not None:
                        return await maybe_await(
                            self.reuse_workspace_checkpoint(ctx, run.id, token, previous)
                        )
                    if getattr(run, "workspace_host", "") or "":
                        raise
                    meta = await repo_call(
                        self.repo, "workspace_checkpoint", run.id, domain="runs"
                    )
                    from .conversation_workspace import idle_sop_status

                    if (
                        idle_sop_status(run)
                        and meta is not None
                        and getattr(meta, "saved_at", None) is not None
                    ):
                        raise
                    file.truncate(0)
                    file.seek(0)
                    if isinstance(destination, _HashWriter):
                        destination.reset_hash()
                    from hhcortex.runtime.workspace_checkpoint import (
                        empty_workspace_checkpoint,
                    )

                    _write_all(destination, empty_workspace_checkpoint())
            digest_hex = (
                destination.hexdigest() if isinstance(destination, _HashWriter) else ""
            )
            if (
                previous is not None
                and digest_hex == (getattr(previous, "sha256", "") or "")
            ):
                try:
                    await maybe_await(
                        self.reuse_workspace_checkpoint(ctx, run.id, token, previous)
                    )
                    return None
                except Exception:
                    pass
            file.seek(0)
            return await repo_call(
                self.repo,
                "save_workspace_checkpoint_stream",
                run.id,
                token,
                _utcnow(),
                file,
                domain="runs",
            )
        finally:
            try:
                file.close()
            except Exception:
                pass

    async def reuse_workspace_checkpoint(
        self, ctx: Any, run_id: str, token: str, previous: Any
    ) -> None:
        await maybe_await(self.verify_stored_checkpoint(ctx, run_id))
        if (
            (getattr(previous, "error", "") or "")
            or getattr(previous, "save_retry_at", None) is not None
            or int(getattr(previous, "save_failures", 0) or 0) != 0
        ):
            await repo_call(
                self.repo,
                "clear_verified_workspace_checkpoint_error",
                run_id,
                token,
                getattr(previous, "sha256", "") or "",
                _utcnow(),
                domain="runs",
            )

    async def worker_workspace_missing(
        self, ctx: Any, run: Any, token: str
    ) -> bool:
        request = RunnerWorkspaceRequest(
            run_id=getattr(run, "id", "") or "",
            operation=RunnerWorkspaceOperationCheckpointStatus,
            checkpoint_lease=token,
        )
        try:
            result = await asyncio.wait_for(
                maybe_await(self.request_workspace_checkpoint(ctx, run, request)),
                timeout=5.0,
            )
        except Exception:
            return False
        status, error = await _unwrap_response(result)
        if error is not None or status is None:
            return False
        return (
            int(getattr(status, "status", 0) or 0) == 404
            and (getattr(status, "code", "") or "") == WorkspaceErrorMissing
        )

    async def close_checkpoint_transfer(self, ctx: Any, run: Any, transfer_id: str) -> None:
        if not transfer_id:
            return
        request = RunnerWorkspaceRequest(
            run_id=getattr(run, "id", "") or "",
            workspace_layout=getattr(
                getattr(run, "execution_context", None), "runner_workspace_layout", ""
            )
            or "",
            operation=RunnerWorkspaceOperationCheckpointClose,
            checkpoint_transfer=WorkspaceCheckpointTransfer(id=transfer_id),
        )
        try:
            await asyncio.wait_for(
                maybe_await(self.request_workspace_checkpoint(ctx, run, request)),
                timeout=1.0 if _ctx_cancelled(ctx) else 5.0,
            )
        except Exception:
            pass
        return

    async def checkpoint_transfer_request(
        self,
        ctx: Any,
        run: Any,
        op: str,
        transfer: WorkspaceCheckpointTransfer,
    ) -> tuple[WorkspaceCheckpointTransfer, BaseException | None]:
        request = RunnerWorkspaceRequest(
            run_id=getattr(run, "id", "") or "",
            run_status=getattr(run, "status", "") or "",
            workspace_layout=getattr(
                getattr(run, "execution_context", None), "runner_workspace_layout", ""
            )
            or "",
            operation=op,
            checkpoint_transfer=transfer,
        )
        response, err = await _unwrap_response(
            await maybe_await(self.request_workspace_checkpoint(ctx, run, request))
        )
        if err is not None:
            return WorkspaceCheckpointTransfer(), err
        mapped = workspace_checkpoint_response_error(response)
        if mapped is not None:
            return WorkspaceCheckpointTransfer(), mapped
        try:
            data = _payload_dict(getattr(response, "payload", None))
            return WorkspaceCheckpointTransfer.from_wire(data), None
        except Exception as exc:
            return WorkspaceCheckpointTransfer(), exc if isinstance(exc, BaseException) else RuntimeError(
                str(exc)
            )

    async def begin_checkpoint_export(
        self, ctx: Any, run: Any
    ) -> tuple[RunnerWorkspaceResponse, BaseException | None]:
        request = RunnerWorkspaceRequest(
            run_id=getattr(run, "id", "") or "",
            run_status=getattr(run, "status", "") or "",
            workspace_layout=getattr(
                getattr(run, "execution_context", None), "runner_workspace_layout", ""
            )
            or "",
            operation=RunnerWorkspaceOperationCheckpointExport,
        )
        response, err = await _unwrap_response(
            await maybe_await(self.request_workspace_checkpoint(ctx, run, request))
        )
        if err is not None:
            return response, err
        if int(getattr(response, "status", 0) or 0) == 400 or "unsupported" in (
            getattr(response, "error", "") or ""
        ):
            legacy_request = RunnerWorkspaceRequest(
                run_id=getattr(run, "id", "") or "",
                run_status=getattr(run, "status", "") or "",
                workspace_layout=getattr(
                    getattr(run, "execution_context", None), "runner_workspace_layout", ""
                )
                or "",
                operation=RunnerWorkspaceOperationCheckpoint,
            )
            response, err = await _unwrap_response(
                await maybe_await(self.request_workspace_checkpoint(ctx, run, legacy_request))
            )
            if err is not None:
                return response, err
        return response, None

    async def download_conversation_checkpoint(
        self, ctx: Any, run: Any, destination: Any
    ) -> None:
        response, err = await self.begin_checkpoint_export(ctx, run)
        if err is not None:
            raise err
        check_err = workspace_checkpoint_response_error(response)
        if check_err is not None:
            runner_id = await maybe_await(self.default_execution_runner(run))
            from .conversation_workspace import idle_sop_status

            if _is_not_exist(check_err) and idle_sop_status(run) and runner_id:
                meta = await repo_call(self.repo, "workspace_checkpoint", run.id, domain="runs")
                if meta is None or getattr(meta, "saved_at", None) is None:
                    probe_request = RunnerWorkspaceRequest(
                        run_id=getattr(run, "id", "") or "",
                        workspace_layout=getattr(
                            getattr(run, "execution_context", None),
                            "runner_workspace_layout",
                            "",
                        )
                        or "",
                        operation=RunnerWorkspaceOperationCheckpointStatus,
                    )
                    probe, probe_err = await _unwrap_response(
                        await maybe_await(
                            self.request_workspace_checkpoint(ctx, run, probe_request)
                        )
                    )
                    if probe_err is not None:
                        raise probe_err
                    if (
                        int(getattr(probe, "status", 0) or 0) == 404
                        and (getattr(probe, "code", "") or "") == WorkspaceErrorMissing
                    ):
                        from hhcortex.runtime.workspace_checkpoint import (
                            empty_workspace_checkpoint,
                        )

                        destination.write(empty_workspace_checkpoint())
                        check_err = None
            if check_err is not None:
                raise check_err
        data = _payload_dict(getattr(response, "payload", None))
        manifest = WorkspaceCheckpointTransfer.from_wire(data)
        if not manifest.id:
            raw_checkpoint = data.get("checkpoint")
            if isinstance(raw_checkpoint, str):
                try:
                    legacy_checkpoint = base64.b64decode(raw_checkpoint)
                except Exception as exc:
                    raise RuntimeError(str(exc)) from exc
            elif isinstance(raw_checkpoint, (bytes, bytearray)):
                legacy_checkpoint = bytes(raw_checkpoint)
            elif raw_checkpoint is None:
                legacy_checkpoint = b""
            else:
                raise RuntimeError("invalid legacy checkpoint payload")
            if not legacy_checkpoint or len(legacy_checkpoint) > WORKSPACE_CHECKPOINT_MAX_BYTES:
                raise RuntimeError("执行机器返回无效工作区快照；请更新执行器以支持分块快照")
            destination.write(legacy_checkpoint)
            return
        try:
            if (
                manifest.size <= 0
                or manifest.size > WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES
                or len(manifest.sha256) != 64
            ):
                raise RuntimeError("invalid checkpoint export manifest")
            hasher = hashlib.sha256()
            offset = 0
            while offset < manifest.size:
                chunk, chunk_err = await self.checkpoint_transfer_request(
                    ctx,
                    run,
                    RunnerWorkspaceOperationCheckpointRead,
                    WorkspaceCheckpointTransfer(id=manifest.id, offset=offset),
                )
                if chunk_err is not None:
                    raise chunk_err
                expected_len = min(WORKSPACE_CHECKPOINT_CHUNK_BYTES, manifest.size - offset)
                chunk_data = bytes(chunk.data or b"")
                if (
                    chunk.id != manifest.id
                    or chunk.offset != offset
                    or len(chunk_data) != expected_len
                ):
                    raise RuntimeError("invalid checkpoint download chunk")
                if _ctx_cancelled(ctx):
                    raise asyncio.CancelledError()
                destination.write(chunk_data)
                hasher.update(chunk_data)
                offset += len(chunk_data)
            if hasher.hexdigest() != manifest.sha256:
                raise RuntimeError("checkpoint download checksum mismatch")
        finally:
            await self.close_checkpoint_transfer(ctx, run, manifest.id)
        return

    async def restore_or_reuse_remote_conversation_checkpoint(
        self, ctx: Any, run: Any
    ) -> None:
        probe_request = RunnerWorkspaceRequest(
            run_id=getattr(run, "id", "") or "",
            run_status=getattr(run, "status", "") or "",
            workspace_layout=getattr(
                getattr(run, "execution_context", None), "runner_workspace_layout", ""
            )
            or "",
            operation=RunnerWorkspaceOperationCheckpointStatus,
        )
        probe, err = await _unwrap_response(
            await maybe_await(self.request_workspace_checkpoint(ctx, run, probe_request))
        )
        if err is not None:
            raise err
        if int(getattr(probe, "status", 0) or 0) == 400 or "unsupported" in (
            getattr(probe, "error", "") or ""
        ):
            probe, err = await self.begin_checkpoint_export(ctx, run)
            if err is not None:
                raise err
            check_err = workspace_checkpoint_response_error(probe)
            if check_err is None:
                transfer = WorkspaceCheckpointTransfer.from_wire(
                    _payload_dict(getattr(probe, "payload", None))
                )
                await self.close_checkpoint_transfer(ctx, run, transfer.id)
            elif legacy_checkpoint_missing_path(getattr(probe, "error", "") or ""):
                runner_id = await maybe_await(self.default_execution_runner(run))
                if runner_id:
                    info_request = RunnerWorkspaceRequest(
                        run_id=getattr(run, "id", "") or "",
                        workspace_layout=getattr(
                            getattr(run, "execution_context", None),
                            "runner_workspace_layout",
                            "",
                        )
                        or "",
                        operation=RunnerWorkspaceOperationInfo,
                    )
                    info, info_err = await _unwrap_response(
                        await maybe_await(
                            self.request_workspace_checkpoint(ctx, run, info_request)
                        )
                    )
                    if info_err is not None:
                        raise info_err
                    missing = workspace_checkpoint_response_error(info)
                    if _is_not_exist(missing) if missing is not None else False:
                        err = missing
                else:
                    root = os.path.join(
                        getattr(run, "workspace_root", "") or "",
                        _safe_runner_path(workspace_run_id(run)),
                    )
                    probe_error = getattr(probe, "error", "") or ""
                    if probe_error.startswith(f"lstat {root}: ") or probe_error.startswith(
                        f"stat {root}: "
                    ):
                        err = FileNotFoundError(root)
        else:
            err = workspace_checkpoint_response_error(probe)
            if err is None:
                payload = _payload_dict(getattr(probe, "payload", None))
                if payload and payload.get("empty") is True:
                    err = FileNotFoundError("workspace directory is empty")
        if err is None:
            return await maybe_await(self.verify_stored_checkpoint(ctx, run.id))
        if not _is_not_exist(err):
            raise err
        return await maybe_await(self.restore_conversation_checkpoint(ctx, run, ""))

    async def restore_conversation_checkpoint(
        self, ctx: Any, run: Any, root: str
    ) -> None:
        source = await repo_call(
            self.repo, "open_workspace_checkpoint_archive", run.id, domain="runs"
        )
        if isinstance(source, tuple) and len(source) == 2:
            source, source_err = source
            if source_err is not None:
                raise source_err
        if isinstance(source, (bytes, bytearray, memoryview)):
            archive_bytes = bytes(source)
        elif hasattr(source, "read"):
            data = source.read()
            archive_bytes = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        else:
            archive_bytes = b""
        if root:
            from hhcortex.runtime.workspace_checkpoint import (
                restore_workspace_checkpoint_from,
            )

            return await maybe_await(
                restore_workspace_checkpoint_from(root, io.BytesIO(archive_bytes))
            )
        meta = await repo_call(self.repo, "workspace_checkpoint", run.id, domain="runs")
        archive_bytes_len = (
            int(getattr(meta, "archive_bytes", 0) or 0) if meta is not None else len(archive_bytes)
        )
        if archive_bytes_len <= WORKSPACE_CHECKPOINT_MAX_BYTES:
            archive = archive_bytes[: WORKSPACE_CHECKPOINT_MAX_BYTES + 1]
            if len(archive) > WORKSPACE_CHECKPOINT_MAX_BYTES:
                raise RuntimeError("invalid inline checkpoint size")
            restore_request = RunnerWorkspaceRequest(
                run_id=getattr(run, "id", "") or "",
                run_status=getattr(run, "status", "") or "",
                workspace_layout=getattr(
                    getattr(run, "execution_context", None), "runner_workspace_layout", ""
                )
                or "",
                operation=RunnerWorkspaceOperationRestore,
                checkpoint=archive,
            )
            response, err = await _unwrap_response(
                await maybe_await(self.request_workspace_checkpoint(ctx, run, restore_request))
            )
            if err is not None:
                raise err
            check_err = workspace_checkpoint_response_error(response)
            if check_err is not None:
                raise check_err
            return None
        manifest, err = await self.checkpoint_transfer_request(
            ctx,
            run,
            RunnerWorkspaceOperationCheckpointUpload,
            WorkspaceCheckpointTransfer(
                size=archive_bytes_len,
                sha256=(getattr(meta, "sha256", "") or "") if meta is not None else "",
            ),
        )
        if err is not None:
            raise err
        try:
            if (
                not manifest.id
                or manifest.size != archive_bytes_len
                or manifest.sha256 != ((getattr(meta, "sha256", "") or "") if meta is not None else "")
            ):
                raise RuntimeError("invalid checkpoint upload response")
            if len(archive_bytes) < archive_bytes_len:
                raise EOFError("unexpected EOF")
            offset = 0
            while offset < archive_bytes_len:
                size = min(WORKSPACE_CHECKPOINT_CHUNK_BYTES, archive_bytes_len - offset)
                chunk = archive_bytes[offset : offset + size]
                if len(chunk) < size:
                    raise EOFError("unexpected EOF")
                ack, ack_err = await self.checkpoint_transfer_request(
                    ctx,
                    run,
                    RunnerWorkspaceOperationCheckpointAppend,
                    WorkspaceCheckpointTransfer(
                        id=manifest.id, offset=offset, data=chunk
                    ),
                )
                if ack_err is not None:
                    raise ack_err
                offset += len(chunk)
                if ack.id != manifest.id or ack.offset != offset:
                    raise RuntimeError("invalid checkpoint upload acknowledgement")
            _, commit_err = await self.checkpoint_transfer_request(
                ctx,
                run,
                RunnerWorkspaceOperationCheckpointCommit,
                WorkspaceCheckpointTransfer(id=manifest.id),
            )
            if commit_err is not None:
                raise commit_err
        finally:
            await self.close_checkpoint_transfer(ctx, run, manifest.id)
        return None

    async def verify_stored_checkpoint(self, ctx: Any, ident: str) -> None:
        source = await repo_call(
            self.repo, "open_workspace_checkpoint_archive", ident, domain="runs"
        )
        if isinstance(source, tuple) and len(source) == 2:
            source, err = source
            if err is not None:
                raise err
        if isinstance(source, (bytes, bytearray, memoryview)):
            if _ctx_cancelled(ctx):
                raise asyncio.CancelledError()
            return
        if hasattr(source, "read"):
            while True:
                if _ctx_cancelled(ctx):
                    raise asyncio.CancelledError()
                chunk = source.read(65536)
                if not chunk:
                    break
        return


def _safe_runner_path(value: str) -> str:
    from ._common import safe_runner_path

    return safe_runner_path(value)


__all__ = [
    "WorkspaceCheckpointStreamMixin",
    "legacy_checkpoint_missing_path",
    "legacy_checkpoint_terminal_active",
    "workspace_checkpoint_response_error",
]