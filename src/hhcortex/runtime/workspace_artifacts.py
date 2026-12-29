"""Archived workspace artifact restoration and handoff inputs."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import threading
from collections.abc import Callable, Mapping
from typing import Any, BinaryIO

from hhcortex.domain.ids import ErrArtifactTooLarge, MaxSOPArtifactBytes
from hhcortex.domain.models import WorkspaceArtifactFile
from hhcortex.domain.runner import safe_workspace_rel_path

from .managed_files import clean_native, go_quote, is_local_path, to_slash
from .workspace_edit import workspace_content_sha

WORKSPACE_CHECKPOINT_MAX_BYTES = 12 << 20


class ErrStaleArtifactOutput(RuntimeError):
    def __init__(self) -> None:
        super().__init__("产物仍是上一次执行留下的文件，请为本次执行重新生成")


ERR_STALE_ARTIFACT_OUTPUT = "产物仍是上一次执行留下的文件，请为本次执行重新生成"


def archived_artifact_path(path: str) -> str:
    rel = clean_native(path)
    if rel == "." or os.path.isabs(rel) or rel == ".." or rel.startswith(".." + os.sep) or not is_local_path(rel):
        raise ValueError(f"invalid archived artifact path: {path}")
    for part in to_slash(rel).split("/"):
        if part.startswith("."):
            raise ValueError(f"hidden archived artifact path: {path}")
    return rel


def restore_missing_workspace_artifacts(root: str, files: list[WorkspaceArtifactFile]) -> list[str] | None:
    if not files:
        return None
    total = 0
    for item in files:
        archived_artifact_path(item.path)
        try:
            raw_content = item.content.encode("utf-8")
            valid_utf8 = True
        except UnicodeEncodeError:
            raw_content = b""
            valid_utf8 = False
        total += len(raw_content)
        if (
            len(raw_content) > 1 << 20
            or total > WORKSPACE_CHECKPOINT_MAX_BYTES
            or not valid_utf8
            or "\x00" in item.content
            or item.sha256 == ""
            or workspace_content_sha(item.content) != item.sha256
        ):
            raise ValueError(f"archived artifact failed validation: {item.path}")
    base = os.path.abspath(root)
    restored: list[str] = []
    for item in files:
        rel = clean_native(item.path)
        created = _restore_missing_workspace_artifact(base, rel, lambda out, content=item.content: out.write(content.encode("utf-8")))
        if created:
            restored.append(to_slash(rel))
    return restored


def restore_missing_workspace_artifact(
    root: str,
    path: str,
    digest: str,
    source: Callable[[], Any],
) -> bool:
    rel = archived_artifact_path(path)
    base = os.path.abspath(root)

    def write(out: BinaryIO) -> None:
        body = source()
        if hasattr(body, "__enter__"):
            with body as stream:
                copy_artifact(out, stream, digest)
            return
        try:
            copy_artifact(out, body, digest)
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()

    return _restore_missing_workspace_artifact(base, rel, write)


class ArtifactOutputBaseline(dict):
    """Map of workspace-relative output path to previous stat result (or None)."""

    def unchanged(self, rel: str, info: os.stat_result) -> bool:
        before = self.get(rel)
        if before is None:
            return False
        return (
            _same_file(before, info)
            and before.st_size == info.st_size
            and before.st_mtime_ns == info.st_mtime_ns
            and _artifact_change_time(before) == _artifact_change_time(info)
        )


def _same_file(a: os.stat_result, b: os.stat_result) -> bool:
    return a.st_dev == b.st_dev and a.st_ino == b.st_ino


def _artifact_change_time(info: os.stat_result) -> int:
    if hasattr(info, "st_birthtime_ns"):
        return int(info.st_birthtime_ns)
    return int(info.st_ctime_ns)


def snapshot_artifact_outputs(workspace: str, paths: list[str]) -> ArtifactOutputBaseline | None:
    if not paths:
        return None
    base = os.path.abspath(workspace)
    baseline = ArtifactOutputBaseline()
    for rel in paths:
        if not safe_workspace_rel_path(rel):
            raise ValueError(f"unsafe output path {go_quote(rel)}")
        target = os.path.join(base, *rel.split("/"))
        try:
            info = os.stat(target)
        except FileNotFoundError:
            info = None
        baseline[rel] = info
    return baseline


def remove_artifact_inputs(workspace: str, paths: list[str]) -> None:
    if not paths:
        return
    base = os.path.abspath(workspace)
    from .materialize import ensure_control_directory

    for rel in paths:
        if not safe_workspace_rel_path(rel) or not rel.startswith(".agentflow/inputs/"):
            raise ValueError(f"unsafe input path {go_quote(rel)}")
        target = os.path.join(base, *rel.split("/"))
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"artifact input path is not a regular file: {rel}")
        parent_slash = to_slash(os.path.dirname(clean_native(rel)))
        segments = parent_slash.split("/")
        ensure_control_directory(workspace, *segments[1:])
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass
        except PermissionError:
            if os.name != "nt":
                raise RuntimeError(f"remove stale input {rel}: permission denied") from None
            try:
                os.chmod(target, stat.S_IMODE(os.lstat(target).st_mode) | stat.S_IWRITE)
                os.unlink(target)
            except OSError as exc:
                raise RuntimeError(f"remove stale input {rel}: {exc}") from exc
        except OSError as exc:
            raise RuntimeError(f"remove stale input {rel}: {exc}") from exc


def write_artifact_input(workspace: str, rel: str, digest: str, source: Any) -> None:
    if not safe_workspace_rel_path(rel) or not rel.startswith(".agentflow/inputs/"):
        raise ValueError(f"unsafe input path {go_quote(rel)}")
    from .materialize import ensure_control_directory

    target_rel = clean_native(rel)
    parent_rel = os.path.dirname(target_rel)
    segments = to_slash(parent_rel).split("/")
    ensure_control_directory(workspace, *segments[1:])
    base = os.path.abspath(workspace)
    target = os.path.join(base, target_rel)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"artifact input path is not a regular file: {rel}")

    def write(out: BinaryIO) -> None:
        copy_artifact(out, source, digest)

    temp = _stage_archived_artifact(base, parent_rel, write)
    try:
        os.chmod(os.path.join(base, temp), 0o444)
        staged = os.path.join(base, temp)
        try:
            os.replace(staged, target)
        except PermissionError:
            if os.name != "nt" or info is None:
                raise
            os.chmod(target, stat.S_IMODE(os.lstat(target).st_mode) | stat.S_IWRITE)
            os.replace(staged, target)
    except BaseException:
        try:
            os.unlink(os.path.join(base, temp))
        except OSError:
            pass
        raise


def copy_artifact(out: Any, source: Any, digest: str) -> None:
    hasher = hashlib.sha256()
    limit = MaxSOPArtifactBytes + 1
    total = 0
    while total < limit:
        chunk = source.read(min(65536, limit - total))
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        out.write(chunk)
        hasher.update(chunk)
        total += len(chunk)
    if total > MaxSOPArtifactBytes:
        raise ErrArtifactTooLarge
    if digest and hasher.hexdigest() != digest:
        raise RuntimeError("artifact download checksum mismatch")


def _restore_missing_workspace_artifact(base: str, rel: str, write: Callable[[BinaryIO], None]) -> bool:
    target = os.path.join(base, rel)
    try:
        os.lstat(target)
        return False
    except FileNotFoundError:
        pass
    parent = os.path.dirname(rel)
    current = parent
    while current not in (".", ""):
        try:
            info = os.lstat(os.path.join(base, current))
        except FileNotFoundError:
            current = os.path.dirname(current)
            continue
        if not stat.S_ISDIR(info.st_mode):
            return False
        current = os.path.dirname(current)
    os.makedirs(os.path.join(base, parent) if parent else base, mode=0o755, exist_ok=True)
    temp = _stage_archived_artifact(base, parent, write)
    temp_abs = os.path.join(base, temp)
    try:
        try:
            os.link(temp_abs, target)
        except FileExistsError:
            return False
        except OSError:
            if os.path.exists(target):
                return False
            raise
    finally:
        try:
            os.unlink(temp_abs)
        except OSError:
            pass
    return True


_temp_sequence = 0
_temp_sequence_lock = threading.Lock()


def _next_temp_id() -> int:
    global _temp_sequence
    with _temp_sequence_lock:
        _temp_sequence += 1
        return _temp_sequence


def _stage_archived_artifact(base: str, parent: str, write: Callable[[BinaryIO], None]) -> str:
    for _ in range(10):
        candidate_rel = os.path.join(parent, f".agentflow-artifact-{os.getpid()}-{_next_temp_id()}") if parent else (
            f".agentflow-artifact-{os.getpid()}-{_next_temp_id()}"
        )
        candidate = os.path.join(base, candidate_rel)
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as out:
                write(out)
                out.flush()
                try:
                    os.chmod(candidate, 0o644)
                except OSError:
                    pass
                os.fsync(out.fileno())
        except BaseException:
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise
        return candidate_rel
    raise RuntimeError("cannot stage archived artifact")


def _unused(_: Mapping[str, Any] | None = None) -> None:
    _ = secrets.token_hex


__all__ = [
    "ERR_STALE_ARTIFACT_OUTPUT",
    "WORKSPACE_CHECKPOINT_MAX_BYTES",
    "ArtifactOutputBaseline",
    "ErrStaleArtifactOutput",
    "archived_artifact_path",
    "copy_artifact",
    "remove_artifact_inputs",
    "restore_missing_workspace_artifact",
    "restore_missing_workspace_artifacts",
    "snapshot_artifact_outputs",
    "write_artifact_input",
]