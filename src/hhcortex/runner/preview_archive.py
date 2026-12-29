"""Preview archive task execution."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
from typing import Any

from hhcortex.domain.constants import RunnerTaskFailed, RunnerTaskSuccess
from hhcortex.domain.models import RunnerTask, RunnerTaskEvent
from hhcortex.domain.runner import safe_workspace_rel_path
from hhcortex.preview import Limits
from hhcortex.preview.archive import archive_dir

log = logging.getLogger(__name__)


class _ArchivePipe:
    """Thread-safe io.Pipe equivalent."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._buffer = bytearray()
        self._closed = False
        self._reader_closed = False
        self._error: BaseException | None = None

    def write(self, data: bytes) -> int:
        if isinstance(data, str):
            data = data.encode("utf-8")
        with self._cond:
            if self._reader_closed:
                raise self._error or BrokenPipeError("pipe closed")
            self._buffer.extend(data)
            self._cond.notify_all()
            return len(data)

    def close(self, err: BaseException | None = None) -> None:
        with self._cond:
            if not self._closed:
                self._closed = True
                self._error = err
            self._cond.notify_all()

    def close_read(self, err: BaseException | None = None) -> None:
        with self._cond:
            self._reader_closed = True
            if err is not None and self._error is None:
                self._error = err
            self._cond.notify_all()

    def read(self, size: int = -1) -> bytes:
        with self._cond:
            while not self._buffer and not self._closed:
                self._cond.wait()
            if not self._buffer:
                if self._error is not None:
                    raise self._error
                return b""
            if size is None or size < 0 or size >= len(self._buffer):
                data = bytes(self._buffer)
                self._buffer.clear()
                return data
            data = bytes(self._buffer[:size])
            del self._buffer[:size]
            return data

    def __iter__(self):
        while True:
            chunk = self.read(64 << 10)
            if not chunk:
                break
            yield chunk


def _go_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


async def execute_preview_archive(daemon, ctx: Any, task: RunnerTask):
    from .exec import ExecResult

    try:
        await daemon.client.start_task(ctx, task.id)
    except Exception as exc:
        return ExecResult(status=RunnerTaskFailed, error=f"start preview archive: {exc}")
    spec = task.preview_archive
    if spec is None:
        return ExecResult(status=RunnerTaskFailed, error="missing preview archive spec")
    try:
        root = os.path.abspath(daemon.task_workspace_base(task))
    except Exception as exc:
        return ExecResult(status=RunnerTaskFailed, error=f"resolve workspace root: {exc}")
    try:
        target = os.path.abspath(daemon.task_workspace(task))
    except Exception as exc:
        return ExecResult(status=RunnerTaskFailed, error=f"resolve preview workspace: {exc}")
    try:
        rel = os.path.relpath(target, root)
    except ValueError:
        return ExecResult(status=RunnerTaskFailed, error=f"refusing unsafe preview workspace {_go_quote(target)}")
    run_root = os.path.join("runs", task.run_id or "")
    shared = os.path.join(run_root, "workspace")
    if spec.workspace_run_id:
        owner = spec.workspace_run_id
        if not safe_workspace_rel_path(owner) or "/" in owner:
            return ExecResult(status=RunnerTaskFailed, error="refusing unsafe preview workspace owner")
        shared = os.path.join("runs", owner, "workspace")
    clean_rel = os.path.normpath(rel)
    if (
        not task.run_id
        or (clean_rel != os.path.normpath(run_root) and clean_rel != os.path.normpath(shared))
        or rel.startswith("..")
    ):
        return ExecResult(status=RunnerTaskFailed, error=f"refusing unsafe preview workspace {_go_quote(target)}")
    limits = Limits(max_files=spec.max_files, max_compressed=spec.max_bytes)
    pipe = _ArchivePipe()
    archive_errors: list[BaseException | None] = [None]

    def produce() -> None:
        try:
            archive_dir(target, spec.source_path, spec.index_file, limits, pipe)
            archive_errors[0] = None
        except BaseException as exc:
            archive_errors[0] = exc
        finally:
            pipe.close(archive_errors[0])

    worker = threading.Thread(target=produce, daemon=True)
    worker.start()
    upload_err: BaseException | None = None
    try:
        await daemon.client.upload_preview(ctx, spec.preview_id, spec.upload_token, pipe)
    except BaseException as exc:
        upload_err = exc
    finally:
        pipe.close_read(upload_err)
        worker.join(timeout=30)
    archive_err = archive_errors[0]
    if archive_err is not None:
        return ExecResult(status=RunnerTaskFailed, error=str(archive_err))
    if upload_err is not None:
        return ExecResult(status=RunnerTaskFailed, error=str(upload_err))
    try:
        await daemon.client.complete_preview(ctx, spec.preview_id)
    except Exception:
        pass
    try:
        await daemon.client.send_events(
            ctx,
            task.id,
            [
                RunnerTaskEvent(
                    seq=1,
                    type="system",
                    data="preview archive uploaded",
                    ts=dt.datetime.now(dt.UTC),
                )
            ],
        )
    except Exception:
        pass
    return ExecResult(status=RunnerTaskSuccess, exit_code=0, result="preview archived")


executePreviewArchive = execute_preview_archive

__all__ = ["executePreviewArchive", "execute_preview_archive"]