"""Bounded, scoped workspace checkpoint transfers.

Exports and uploads
are staged in temporary files, keyed by random handles, and expire after five
minutes of inactivity.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from typing import Any

from hhcortex.domain.constants import (
    RunnerWorkspaceOperationCheckpointAppend,
    RunnerWorkspaceOperationCheckpointClose,
    RunnerWorkspaceOperationCheckpointCommit,
    RunnerWorkspaceOperationCheckpointExport,
    RunnerWorkspaceOperationCheckpointRead,
    RunnerWorkspaceOperationCheckpointUpload,
    WorkspaceErrorMissing,
)
from hhcortex.domain.models import RunnerWorkspaceRequest, RunnerWorkspaceResponse, WorkspaceCheckpointTransfer

from .managed_files import is_local_path
from .workspace_checkpoint import (
    WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES,
    WORKSPACE_CHECKPOINT_CHUNK_BYTES,
    _checkpoint_ctx_cancelled,
    create_workspace_checkpoint_to_context,
    restore_workspace_checkpoint_from,
    workspace_dir_has_content,
)

_MAX_TRANSFERS = 4
_TRANSFER_IDLE_SECONDS = 5 * 60
_TRANSFER_TIMEOUT_SECONDS = 5 * 60


def _create_checkpoint_temp_file() -> Any:
    directory = tempfile.gettempdir()
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    while True:
        name = os.path.join(directory, "agentflow-checkpoint-" + secrets.token_hex(13))
        try:
            fd = os.open(name, flags, 0o600)
        except FileExistsError:
            continue
        return os.fdopen(fd, "w+b")


class _CheckpointTransferItem:
    def __init__(self, run_id: str, root: str, mode: str, fileobj: Any) -> None:
        self.lock = threading.Lock()
        self.run_id = run_id
        self.root = root
        self.mode = mode
        self.file = fileobj
        self.info = WorkspaceCheckpointTransfer()
        self.offset = 0
        self.used = time.monotonic()


class _HashWriter:
    def __init__(self, writer: Any, hasher: Any) -> None:
        self.writer = writer
        self.hasher = hasher

    def write(self, data: bytes) -> int:
        written = self.writer.write(data)
        self.hasher.update(data[:written] if written is not None else data)
        return len(data) if written is None else written

    def flush(self) -> None:
        flush = getattr(self.writer, "flush", None)
        if callable(flush):
            flush()


class CheckpointTransfers:
    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.items: dict[str, _CheckpointTransferItem] = {}
        self.pending = 0

    def active(self) -> bool:
        with self.mu:
            return bool(self.items) or self.pending != 0

    def sweep(self, now: float) -> None:
        with self.mu:
            snapshot = list(self.items.items())
        for item_id, item in snapshot:
            if item.lock.acquire(blocking=False):
                try:
                    if now - item.used > _TRANSFER_IDLE_SECONDS:
                        try:
                            item.file.close()
                        except OSError:
                            pass
                        remove_checkpoint_file(item.file)
                        with self.mu:
                            self.items.pop(item_id, None)
                finally:
                    item.lock.release()

    def close(self) -> None:
        with self.mu:
            items = list(self.items.values())
            self.items.clear()
        for item in items:
            with item.lock:
                try:
                    item.file.close()
                except OSError:
                    pass
                remove_checkpoint_file(item.file)

    async def handle(self, ctx: Any, root: str, req: RunnerWorkspaceRequest) -> RunnerWorkspaceResponse:
        response = RunnerWorkspaceResponse(status=200)
        try:
            value = await asyncio.wait_for(self._handle(ctx, root, req), timeout=_TRANSFER_TIMEOUT_SECONDS)
        except FileNotFoundError as exc:
            response.status = 404
            response.code = WorkspaceErrorMissing
            response.error = str(exc)
            return response
        except TimeoutError:
            response.status = 409
            response.error = "context deadline exceeded"
            return response
        except Exception as exc:
            response.status = 409
            response.error = str(exc)
            return response
        try:
            if isinstance(value, bytes):
                response.payload = value
            else:
                response.payload = json.dumps(
                    _wire(value), ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
        except Exception as exc:
            response.status = 409
            response.error = str(exc)
        return response

    async def _handle(self, ctx: Any, root: str, req: RunnerWorkspaceRequest) -> Any:
        self.sweep(time.monotonic())
        op = req.operation
        info = req.checkpoint_transfer
        if op in (RunnerWorkspaceOperationCheckpointExport, RunnerWorkspaceOperationCheckpointUpload):
            if op == RunnerWorkspaceOperationCheckpointUpload:
                if (
                    info is None
                    or info.size <= 0
                    or info.size > WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES
                    or len(info.sha256) != 64
                ):
                    raise RuntimeError("invalid checkpoint upload manifest")
                try:
                    bytes.fromhex(info.sha256)
                except ValueError as exc:
                    raise RuntimeError(str(exc)) from exc
            with self.mu:
                if len(self.items) + self.pending >= _MAX_TRANSFERS:
                    raise RuntimeError("too many checkpoint transfers")
                self.pending += 1
            keep = False
            item: _CheckpointTransferItem | None = None
            fileobj: Any = None
            try:
                try:
                    fileobj = _create_checkpoint_temp_file()
                    path = fileobj.name
                except OSError:
                    raise
                try:
                    raw = secrets.token_bytes(24)
                except Exception:
                    fileobj.close()
                    remove_checkpoint_file_path(path)
                    raise
                item = _CheckpointTransferItem(req.run_id, root, op, fileobj)
                item.info.id = raw.hex()
                if op == RunnerWorkspaceOperationCheckpointExport:
                    hasher = hashlib.sha256()
                    await create_workspace_checkpoint_to_context(
                        ctx, root, _HashWriter(fileobj, hasher)  # type: ignore[arg-type]
                    )
                    item.info.size = fileobj.tell()
                    item.info.sha256 = hasher.hexdigest()
                else:
                    item.info.size = info.size
                    item.info.sha256 = info.sha256
                item.used = time.monotonic()
                with self.mu:
                    self.items[item.info.id] = item
                keep = True
                return _info_wire(item.info)
            finally:
                with self.mu:
                    self.pending -= 1
                if not keep and fileobj is not None:
                    try:
                        fileobj.close()
                    except OSError:
                        pass
                    remove_checkpoint_file(fileobj)
        if info is None:
            raise RuntimeError("checkpoint transfer is required")
        with self.mu:
            item = self.items.get(info.id)
        if item is None:
            raise RuntimeError("checkpoint transfer expired or unavailable")
        with item.lock:
            if item.run_id != req.run_id or item.root != root:
                raise RuntimeError("checkpoint transfer scope mismatch")
            item.used = time.monotonic()

            def remove() -> None:
                with self.mu:
                    self.items.pop(info.id, None)
                try:
                    item.file.close()
                except OSError:
                    pass
                remove_checkpoint_file(item.file)

            if op == RunnerWorkspaceOperationCheckpointClose:
                remove()
                return {"closed": True}
            if op == RunnerWorkspaceOperationCheckpointRead:
                if item.mode != RunnerWorkspaceOperationCheckpointExport or info.offset < 0 or info.offset >= item.info.size:
                    raise RuntimeError("invalid checkpoint read")
                length = min(WORKSPACE_CHECKPOINT_CHUNK_BYTES, item.info.size - info.offset)
                item.file.seek(info.offset)
                data = item.file.read(length)
                if len(data) != length:
                    raise RuntimeError("invalid checkpoint read")
                return _wire(WorkspaceCheckpointTransfer(id=info.id, offset=info.offset, data=data))
            if op == RunnerWorkspaceOperationCheckpointAppend:
                if (
                    item.mode != RunnerWorkspaceOperationCheckpointUpload
                    or not info.data
                    or len(info.data) > WORKSPACE_CHECKPOINT_CHUNK_BYTES
                    or info.offset != item.offset
                    or len(info.data) > item.info.size - item.offset
                ):
                    raise RuntimeError("invalid checkpoint chunk offset or size")
                item.file.seek(item.offset)
                item.file.write(info.data)
                item.file.flush()
                item.offset += len(info.data)
                return _wire(WorkspaceCheckpointTransfer(id=info.id, offset=item.offset))
            if op == RunnerWorkspaceOperationCheckpointCommit:
                if item.mode != RunnerWorkspaceOperationCheckpointUpload or item.offset != item.info.size:
                    raise RuntimeError("incomplete checkpoint upload")
                try:
                    item.file.seek(0)
                    hasher = hashlib.sha256()
                    while True:
                        chunk = item.file.read(65536)
                        if not chunk:
                            break
                        if ctx is not None and _checkpoint_ctx_cancelled(ctx):
                            raise RuntimeError("context canceled")
                        hasher.update(chunk)
                    if hasher.hexdigest() != item.info.sha256:
                        raise RuntimeError("checkpoint checksum mismatch")
                    item.file.seek(0)
                    await restore_workspace_checkpoint_from(root, _FileReader(item.file, ctx))
                finally:
                    remove()
                return {"restored": True}
        raise RuntimeError("unsupported checkpoint transfer operation")


class _FileReader:
    def __init__(self, fileobj: Any, ctx: Any) -> None:
        self.file = fileobj
        self.ctx = ctx

    def read(self, size: int = -1) -> bytes:
        if self.ctx is not None and _checkpoint_ctx_cancelled(self.ctx):
            raise RuntimeError("context canceled")
        return self.file.read(size)


def _info_wire(info: WorkspaceCheckpointTransfer) -> dict[str, Any]:
    out: dict[str, Any] = {"id": info.id}
    if info.size:
        out["size"] = info.size
    if info.sha256:
        out["sha256"] = info.sha256
    if info.offset:
        out["offset"] = info.offset
    if info.data:
        out["data"] = _b64(info.data)
    return out


def _b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


def _wire(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _wire(field) for key, field in value.items()}
    if hasattr(value, "to_wire"):
        return value.to_wire()
    return value


def workspace_checkpoint_status(root: str) -> RunnerWorkspaceResponse:
    try:
        info = os.lstat(root)
    except FileNotFoundError as exc:
        return RunnerWorkspaceResponse(status=404, code=WorkspaceErrorMissing, error=str(exc))
    except OSError as exc:
        return RunnerWorkspaceResponse(status=409, error=str(exc))
    if not os.path.isdir(root) or not _is_dir_mode(info.st_mode):
        return RunnerWorkspaceResponse(status=409, error="workspace is not a directory")
    try:
        has_content = workspace_dir_has_content(root)
    except Exception as exc:
        return RunnerWorkspaceResponse(status=409, error=str(exc))
    payload = json.dumps({"empty": not has_content, "exists": True}, separators=(",", ":")).encode("utf-8")
    return RunnerWorkspaceResponse(status=200, payload=payload)


def _is_dir_mode(mode: int) -> bool:
    import stat

    return stat.S_ISDIR(mode)


def remove_checkpoint_file(fileobj: Any) -> None:
    if fileobj is None:
        return
    try:
        name = fileobj.name
    except AttributeError:
        return
    remove_checkpoint_file_path(name)


def remove_checkpoint_file_path(name: str) -> None:
    if not name or not isinstance(name, (str, bytes, os.PathLike)):
        return
    clean = os.path.normpath(name)
    base = os.path.basename(clean)
    if not checkpoint_temp_base(base):
        return
    temp = os.path.abspath(tempfile.gettempdir())
    try:
        rel = os.path.relpath(name, temp)
    except ValueError:
        return
    if rel != base or not is_local_path(rel):
        return
    try:
        os.unlink(os.path.join(temp, base))
    except OSError:
        pass


def checkpoint_temp_base(base: str) -> bool:
    prefix = "agentflow-checkpoint-"
    if not base.startswith(prefix):
        return False
    rest = base[len(prefix):]
    if rest == "" or not is_local_path(base) or os.path.basename(base) != base:
        return False
    return all(("0" <= ch <= "9") or ("a" <= ch <= "z") or ("A" <= ch <= "Z") for ch in rest)


__all__ = [
    "CheckpointTransfers",
    "checkpoint_temp_base",
    "remove_checkpoint_file",
    "workspace_checkpoint_status",
]