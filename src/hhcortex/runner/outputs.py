"""Task input preparation and output collection."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import threading
from pathlib import Path

from hhcortex.domain.constants import MaxSOPArtifactBytes
from hhcortex.domain.models import (
    ArtifactBlob,
    RunnerInputFile,
    RunnerTaskOutputs,
    RunnerWorkspaceFacts,
)
from hhcortex.domain.preview_detect import detect_frontend_project
from hhcortex.domain.runner import safe_workspace_rel_path
from hhcortex.runtime.workspace_artifacts import (
    ErrStaleArtifactOutput,
    remove_artifact_inputs,
    restore_missing_workspace_artifacts,
    write_artifact_input,
)

maxArtifactUploadBytes = 1 << 20

_lock_map: dict[str, threading.Lock] = {}
_lock_map_guard = threading.Lock()


def lock_invocation_workspace(workspace: str):
    key = os.path.normpath(workspace)
    try:
        key = os.path.abspath(key)
    except Exception:
        pass
    with _lock_map_guard:
        lock = _lock_map.get(key)
        if lock is None:
            lock = threading.Lock()
            _lock_map[key] = lock
    lock.acquire()
    return lock.release


def write_input_file(workspace: str, input_file: RunnerInputFile) -> None:
    write_artifact_input(workspace, input_file.path, "", io.BytesIO(input_file.content.encode("utf-8")))


def prepare_invocation_workspace(workspace: str, inv, fetch=None) -> None:
    if inv is None:
        return
    unlock = lock_invocation_workspace(workspace)
    try:
        remove_artifact_inputs(workspace, list(inv.stale_inputs or []))
        try:
            restore_missing_workspace_artifacts(workspace, list(inv.archived_files or []))
        except Exception as exc:
            raise RuntimeError(f"restore archived outputs: {exc}") from exc
        rel = (inv.gate_result_path or "").strip()
        if rel:
            if not safe_workspace_rel_path(rel):
                raise ValueError(f'unsafe gate result path "{rel}"')
            target = os.path.join(workspace, *rel.split("/"))
            try:
                if os.path.isdir(target) and not os.path.islink(target):
                    shutil.rmtree(target)
                else:
                    os.unlink(target)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise RuntimeError(f"clear gate result: {exc}") from exc
        for input_file in list(inv.inputs or []):
            if input_file.artifact_id:
                if fetch is None:
                    raise RuntimeError(f"no file transfer available for input {input_file.path}")
                try:
                    fetch(input_file)
                except Exception as exc:
                    raise RuntimeError(f"download input {input_file.path}: {exc}") from exc
                continue
            write_input_file(workspace, input_file)
    finally:
        unlock()


async def prepare_task_invocation(daemon, ctx, workspace: str, task) -> None:
    from hhcortex.runtime.workspace_artifacts import restore_missing_workspace_artifact

    async def fetch(input_file: RunnerInputFile) -> None:
        async def transfer() -> None:
            if input_file.restore:
                def source():
                    return daemon.client.open_task_input_sync(ctx, task.id, input_file.path)

                restore_missing_workspace_artifact(workspace, input_file.path, input_file.sha256, source)
                return
            body = await daemon.client.open_task_input(ctx, task.id, input_file.path)
            write_artifact_input(workspace, input_file.path, input_file.sha256, body)

        await retry_task_transfer(ctx, transfer)

    # Fetch callbacks are async; prepare synchronously around the workspace lock.
    if task.invocation is None:
        return
    unlock = lock_invocation_workspace(workspace)
    try:
        inv = task.invocation
        remove_artifact_inputs(workspace, list(inv.stale_inputs or []))
        try:
            restore_missing_workspace_artifacts(workspace, list(inv.archived_files or []))
        except Exception as exc:
            raise RuntimeError(f"restore archived outputs: {exc}") from exc
        rel = (inv.gate_result_path or "").strip()
        if rel:
            if not safe_workspace_rel_path(rel):
                raise ValueError(f'unsafe gate result path "{rel}"')
            target = os.path.join(workspace, *rel.split("/"))
            try:
                if os.path.isdir(target) and not os.path.islink(target):
                    shutil.rmtree(target)
                else:
                    os.unlink(target)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise RuntimeError(f"clear gate result: {exc}") from exc
        for input_file in list(inv.inputs or []):
            if input_file.artifact_id:
                await fetch(input_file)
                continue
            write_input_file(workspace, input_file)
    finally:
        unlock()


async def retry_task_transfer(ctx, transfer) -> None:
    from .client import RunnerHTTPError, TaskLeaseLost, Unauthorized

    for attempt in range(3):
        try:
            result = transfer()
            if hasattr(result, "__await__"):
                await result
            return
        except Exception as err:
            if attempt == 2 or _ctx_cancelled(ctx) or isinstance(err, (Unauthorized, TaskLeaseLost)):
                raise
            if isinstance(err, RunnerHTTPError) and err.status < 500 and err.status not in (408, 429):
                raise
            import asyncio

            try:
                await asyncio.sleep((attempt + 1) * 0.2)
            except Exception:
                raise RuntimeError("context canceled") from None


def _ctx_cancelled(ctx) -> bool:
    try:
        return bool(ctx is not None and ctx.cancelled())
    except Exception:
        return False


async def collect_task_outputs(workspace: str, inv, baseline=None) -> RunnerTaskOutputs | None:
    if inv is None or not inv.report_outputs:
        return None
    out = RunnerTaskOutputs()
    if inv.recover_outputs:
        limit = MaxSOPArtifactBytes if inv.artifact_transfer else maxArtifactUploadBytes
        out.recovered = recover_output_files(workspace, list(inv.output_files or []), limit, list(inv.fresh_output_files or []))
    paths = list(inv.output_files or [])
    if inv.artifact_transfer:
        paths = [inv.gate_result_path] if inv.gate_result_path else []
    out.files, out.too_large = read_output_files(workspace, paths)
    if baseline:
        mark_fresh_task_outputs(workspace, out, baseline, inv.retained_output_sha256 or {})
    out.patches = await collect_patch_inventories(workspace, patch_inventory_dirs(inv))
    frontend, evidence = detect_frontend_project(workspace)
    out.facts = RunnerWorkspaceFacts(frontend=frontend, frontend_evidence=evidence)
    return out


def mark_fresh_task_outputs(workspace: str, out: RunnerTaskOutputs, baseline, retained: dict[str, str]) -> None:
    out.file_errors = {}
    for rel in list(baseline.keys()):
        target = os.path.join(workspace, *rel.split("/"))
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            out.files.pop(rel, None)
            continue
        except OSError as exc:
            out.file_errors[rel] = str(exc)
            out.files.pop(rel, None)
            continue
        import stat

        if not stat.S_ISREG(info.st_mode):
            out.file_errors[rel] = "output is not a regular file"
        elif baseline.unchanged(rel, info):
            if matches_retained_output(workspace, rel, retained.get(rel, "")):
                continue
            out.file_errors[rel] = str(ErrStaleArtifactOutput())
        else:
            out.fresh_output_files.append(rel)
            continue
        out.files.pop(rel, None)


def matches_retained_output(workspace: str, rel: str, digest: str) -> bool:
    if not digest:
        return False
    target = os.path.join(workspace, *rel.split("/"))
    try:
        with open(target, "rb") as handle:
            data = handle.read(MaxSOPArtifactBytes + 1)
    except OSError:
        return False
    if len(data) > MaxSOPArtifactBytes:
        return False
    return hashlib.sha256(data).hexdigest() == digest


async def upload_task_outputs(daemon, ctx, task, out: RunnerTaskOutputs | None) -> None:
    inv = task.invocation
    if inv is None or not inv.artifact_transfer or out is None:
        return
    out.file_blobs = {}
    if out.file_errors is None:
        out.file_errors = {}
    workspace = daemon.task_workspace(task)
    for rel in list(inv.output_files or []):
        if rel == inv.gate_result_path or not safe_workspace_rel_path(rel) or out.file_errors.get(rel, ""):
            continue
        try:
            target = os.path.join(workspace, *rel.split("/"))
            try:
                info = os.lstat(target)
            except FileNotFoundError:
                continue
            import stat

            if not stat.S_ISREG(info.st_mode):
                out.file_errors[rel] = "output is not a regular file"
                continue
            if info.st_size > MaxSOPArtifactBytes:
                out.too_large.append(rel)
                continue
            async def upload(rel=rel, target=target, size=info.st_size) -> ArtifactBlob:
                with open(target, "rb") as handle:
                    return await daemon.client.upload_task_output(ctx, task.id, rel, handle, size)
            out.file_blobs[rel] = await retry_task_transfer(ctx, upload)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                continue
            out.file_errors[rel] = str(exc)[:512]
        except Exception as exc:
            out.file_errors[rel] = str(exc)[:512]


def read_output_files(workspace: str, rels: list[str]) -> tuple[dict[str, str] | None, list[str] | None]:
    files: dict[str, str] | None = None
    too_large: list[str] | None = None
    for rel in rels or []:
        if not safe_workspace_rel_path(rel):
            continue
        full = os.path.join(workspace, *rel.split("/"))
        try:
            info = os.lstat(full)
        except OSError:
            continue
        import stat

        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_size > maxArtifactUploadBytes:
            if too_large is None:
                too_large = []
            too_large.append(rel)
            continue
        try:
            raw = Path(full).read_bytes()
        except OSError:
            continue
        if files is None:
            files = {}
        try:
            files[rel] = raw.decode("utf-8")
        except UnicodeDecodeError:
            files[rel] = raw.decode("utf-8", errors="replace")
    return files, too_large


def patch_inventory_dirs(inv) -> list[str]:
    repositories = invocation_repository_contexts(inv)
    if not repositories:
        return [""]
    dirs: list[str] = []
    for repository in repositories:
        from .daemon import safe_runner_repo_dir

        value = safe_runner_repo_dir(repository.workspace_dir)
        dirs.append(value.replace("\\", "/"))
    return dirs


async def collect_patch_inventories(workspace: str, dirs: list[str]) -> dict[str, str] | None:
    from hhcortex.gitwork.context import Context
    from hhcortex.gitwork.patch import patch_inventory_context

    patches: dict[str, str] | None = None
    ctx = Context()
    for directory in dirs:
        target = os.path.join(workspace, *directory.split("/")) if directory else workspace
        try:
            raw = await patch_inventory_context(ctx, target)
        except Exception:
            continue
        if not raw:
            continue
        if patches is None:
            patches = {}
        patches[directory] = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    return patches


def recover_output_files(workspace: str, outputs: list[str], limit: int, replay_outputs: list[str]) -> list[str]:
    recovered: list[str] = []
    for rel in outputs or []:
        if not safe_workspace_rel_path(rel) or rel in (replay_outputs or []):
            continue
        dest = os.path.join(workspace, *rel.split("/"))
        if os.path.exists(dest) or os.path.islink(dest):
            continue
        src = find_named_file(workspace, rel.rsplit("/", 1)[-1], 4)
        if not src or src == dest:
            continue
        try:
            info = os.lstat(src)
        except OSError:
            continue
        import stat

        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            continue
        try:
            data = Path(src).read_bytes()
            os.makedirs(os.path.dirname(dest), mode=0o755, exist_ok=True)
            Path(dest).write_bytes(data)
        except OSError:
            continue
        from_rel = os.path.relpath(src, workspace).replace("\\", "/")
        recovered.append(rel + " ← " + from_rel)
    return recovered


def find_named_file(root: str, name: str, max_depth: int) -> str:
    found = ""
    skip_dirs = {".git", "node_modules", ".agentflow"}
    for current, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        rel = os.path.relpath(current, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in files:
            path = os.path.join(current, fname)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            import stat

            if fname == name and stat.S_ISREG(info.st_mode):
                return path
    return found


def invocation_repositories(inv) -> list:
    if inv is None:
        return []
    if not inv.repositories and inv.repository is not None:
        return [inv.repository]
    return list(inv.repositories or [])


def invocation_repository_contexts(inv) -> list:
    if inv is None:
        return []
    from hhcortex.domain.models import RepositoryContext

    out = []
    for repository in invocation_repositories(inv):
        out.append(
            RepositoryContext(
                repository_id=repository.repository_id,
                name=repository.name,
                workspace_dir=repository.dir,
                clone_url=repository.clone_url,
                base_branch=repository.ref,
                work_branch=repository.work_branch,
                require_existing_work_branch=repository.require_existing_work_branch,
                create_new_work_branch=repository.create_new_work_branch,
            )
        )
    return out


__all__ = [
    "collect_patch_inventories",
    "collect_task_outputs",
    "find_named_file",
    "invocation_repositories",
    "invocation_repository_contexts",
    "lock_invocation_workspace",
    "mark_fresh_task_outputs",
    "matches_retained_output",
    "patch_inventory_dirs",
    "prepare_invocation_workspace",
    "prepare_task_invocation",
    "read_output_files",
    "recover_output_files",
    "retry_task_transfer",
    "upload_task_outputs",
    "write_input_file",
]