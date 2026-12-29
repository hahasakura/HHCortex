"""Workspace checkpoint archive creation, restore and validation.

Archives are gzip-compressed tar streams with a stable structure: ownership fields are cleared, only directories/regular files/symlinks are accepted, and both compressed and expanded sizes are bounded.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import posixpath
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable
from typing import Any, BinaryIO

from .managed_files import clean_native, from_slash, is_local_path, to_slash

WORKSPACE_CHECKPOINT_MAX_BYTES = 12 << 20
WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES = 512 << 20
WORKSPACE_CHECKPOINT_CHUNK_BYTES = 4 << 20
WORKSPACE_CHECKPOINT_EXPANDED_MAX = 2 << 30
CHECKPOINT_GIT_OUTPUT_MAX_BYTES = 16 << 20
CHECKPOINT_GIT_INDEX_TIMEOUT = 15.0
checkpoint_git_index_timeout = CHECKPOINT_GIT_INDEX_TIMEOUT

CHECKPOINT_RESTORE_EXCLUDED_NAMES = [".agentflow"]
CHECKPOINT_EXCLUDED_NAMES = [
    *CHECKPOINT_RESTORE_EXCLUDED_NAMES,
    "node_modules",
    ".cache",
    "__pycache__",
    ".zvec-grep",
    ".next",
]
checkpointRestoreExcludedNames = CHECKPOINT_RESTORE_EXCLUDED_NAMES
checkpointExcludedNames = CHECKPOINT_EXCLUDED_NAMES

_MAX_ENTRIES = 100000


def workspace_dir_has_content(root: str) -> bool:
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("workspace is not a directory")
    for entry in os.scandir(root):
        if entry.name == ".agentflow" and entry.is_dir(follow_symlinks=False):
            continue
        return True
    return False


def checkpoint_path_has_component(path: str, names: list[str]) -> bool:
    return any(part in names for part in to_slash(path).split("/"))


def checkpoint_excluded(path: str) -> bool:
    return checkpoint_path_has_component(path, CHECKPOINT_EXCLUDED_NAMES)


def checkpoint_restore_excluded(path: str) -> bool:
    return checkpoint_path_has_component(path, CHECKPOINT_RESTORE_EXCLUDED_NAMES)


def checkpoint_path(path: str) -> str:
    clean = clean_native(path)
    if (
        clean == "."
        or os.path.isabs(clean)
        or clean[0] in ("/", "\\")
        or not is_local_path(clean)
        or clean == ".."
        or clean.startswith(".." + os.sep)
    ):
        raise ValueError("invalid checkpoint path")
    return clean


class _CheckpointBoundedWriter:
    def __init__(self, writer: Any, left: int) -> None:
        self.writer = writer
        self.left = left

    def write(self, data: bytes | bytearray | memoryview) -> int:
        raw = bytes(data)
        if len(raw) > self.left:
            raise RuntimeError("workspace checkpoint exceeds size limit; keep original workspace")
        written = self.writer.write(raw)
        if written is None:
            written = len(raw)
        self.left -= int(written)
        return int(written)

    def flush(self) -> None:
        flush = getattr(self.writer, "flush", None)
        if callable(flush):
            flush()


class _CheckpointLimitedBuffer:
    def __init__(self, limit: int) -> None:
        self.buffer = bytearray()
        self.limit = limit
        self.overflow = False

    def write(self, data: bytes) -> int:
        if len(self.buffer) + len(data) > self.limit:
            self.overflow = True
            raise RuntimeError("git output exceeds limit")
        self.buffer.extend(data)
        return len(data)


class _CheckpointGitIndex:
    def __init__(self) -> None:
        self.files: dict[str, bool] = {}
        self.dirs: dict[str, bool] = {}


class _CheckpointGitTracker:
    def __init__(self, ctx: Any, root: str) -> None:
        self.ctx = ctx
        self.root = root
        self.repo_flags: dict[str, bool] = {}
        self.indexes: dict[str, _CheckpointGitIndex] = {}

    def keeps(self, rel: str, is_dir: bool) -> bool:
        parent = posixpath.dirname(to_slash(rel))
        repo_rel, ok = self.find_repo(parent)
        if not ok:
            return False
        idx = self.repo_index(repo_rel)
        if idx is None or not idx.files:
            return False
        repo_file = to_slash(rel)
        if repo_rel != ".":
            prefix = repo_rel + "/"
            repo_file = repo_file.removeprefix(prefix)
        if is_dir:
            return bool(idx.dirs.get(repo_file) or idx.files.get(repo_file))
        return bool(idx.files.get(repo_file))

    def find_repo(self, start_dir: str) -> tuple[str, bool]:
        current = posixpath.normpath(start_dir) if start_dir else "."
        while True:
            checked = self.repo_flags.get(current)
            if checked is not None:
                if checked:
                    return current, True
            else:
                git_path = ".git"
                if current != ".":
                    git_path = posixpath.join(current, ".git")
                try:
                    info = os.lstat(os.path.join(self.root, from_slash(git_path)))
                    is_repo = stat.S_ISDIR(info.st_mode)
                except OSError:
                    is_repo = False
                self.repo_flags[current] = is_repo
                if is_repo:
                    return current, True
            if current in (".", "/", ""):
                return "", False
            parent = posixpath.dirname(current)
            if parent == current:
                return "", False
            current = parent

    def repo_index(self, repo_rel: str) -> _CheckpointGitIndex:
        cached = self.indexes.get(repo_rel)
        if cached is not None:
            return cached
        idx = _CheckpointGitIndex()
        self.indexes[repo_rel] = idx
        index_rel = posixpath.join(repo_rel, ".git/index") if repo_rel != "." else ".git/index"
        try:
            index_info = os.lstat(os.path.join(self.root, from_slash(index_rel)))
        except FileNotFoundError:
            pass
        except OSError:
            return idx
        else:
            if not stat.S_ISREG(index_info.st_mode):
                return idx
        repo_abs = self.root if repo_rel == "." else os.path.join(self.root, from_slash(repo_rel))
        env = os.environ.copy()
        for key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_COMMON_DIR",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_COUNT",
        ):
            env.pop(key, None)
        env.update(
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_PAGER": "cat",
                "GIT_ASKPASS": "",
                "SSH_ASKPASS": "",
            }
        )
        argv = [
            "git",
            "--git-dir=" + os.path.join(repo_abs, ".git"),
            "--work-tree=" + repo_abs,
            "-c",
            "safe.directory=*",
            "-c",
            "core.fsmonitor=",
            "-c",
            "core.hooksPath=" + os.devnull,
            "-c",
            "core.pager=cat",
            "-c",
            "core.editor=true",
            "-c",
            "core.askPass=",
            "-c",
            "credential.helper=",
            "ls-files",
            "-z",
            "--",
        ]
        try:
            proc = subprocess.run(
                argv,
                cwd=repo_abs,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=checkpoint_git_index_timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return idx
        out = proc.stdout or b""
        if proc.returncode != 0 or not out or len(out) > CHECKPOINT_GIT_OUTPUT_MAX_BYTES:
            return idx
        for raw in out.split(b"\x00"):
            if not raw:
                continue
            p = to_slash(raw.decode("utf-8", "surrogateescape"))
            if not checkpoint_excluded(p) or checkpoint_restore_excluded(p):
                continue
            idx.files[p] = True
            directory = posixpath.dirname(p)
            while directory not in (".", ""):
                if idx.dirs.get(directory):
                    break
                idx.dirs[directory] = True
                directory = posixpath.dirname(directory)
        return idx


def _same_file(a: os.stat_result, b: os.stat_result) -> bool:
    return a.st_dev == b.st_dev and a.st_ino == b.st_ino


def _checkpoint_dir_mode(info: os.stat_result) -> int:
    return stat.S_IMODE(info.st_mode)


def _tar_header_from_info(name: str, info: os.stat_result, link: str) -> tarfile.TarInfo:
    if stat.S_ISLNK(info.st_mode):
        kind = tarfile.SYMTYPE
    elif stat.S_ISDIR(info.st_mode):
        kind = tarfile.DIRTYPE
    elif stat.S_ISREG(info.st_mode):
        kind = tarfile.REGTYPE
    else:
        raise RuntimeError(f"unsupported checkpoint file: {to_slash(name)}")
    header = tarfile.TarInfo(name=to_slash(name))
    header.type = kind
    header.mode = _checkpoint_dir_mode(info)
    header.mtime = int(info.st_mtime)
    header.size = info.st_size if kind == tarfile.REGTYPE else 0
    header.uid = 0
    header.gid = 0
    header.uname = ""
    header.gname = ""
    if kind == tarfile.SYMTYPE:
        header.linkname = link
    return header


def _checkpoint_entry_header(base: str, path: str, info: os.stat_result) -> tarfile.TarInfo:
    link = ""
    if stat.S_ISLNK(info.st_mode):
        link = os.readlink(os.path.join(base, path))
    elif not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"unsupported checkpoint file: {to_slash(path)}")
    return _tar_header_from_info(path, info, link)


def _checkpoint_ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            return False
    if cancelled:
        return True
    for name in ("is_cancelled", "is_set"):
        check = getattr(ctx, name, None)
        if callable(check):
            try:
                if check():
                    return True
            except Exception:
                return False
    return False


def _create_workspace_checkpoint_to_context_sync(ctx: Any, root: str, destination: BinaryIO) -> None:
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("workspace is not a directory")
    outer = _CheckpointBoundedWriter(destination, WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES)
    zipped = gzip.GzipFile(fileobj=outer, mode="wb", compresslevel=1, mtime=0)
    tar_bound = _CheckpointBoundedWriter(zipped, WORKSPACE_CHECKPOINT_EXPANDED_MAX)
    writer = tarfile.open(fileobj=tar_bound, mode="w|", format=tarfile.PAX_FORMAT)
    expanded = 0
    entries = 0
    tracker = _CheckpointGitTracker(ctx, root)

    def walk(current_abs: str, rel_posix: str) -> None:
        nonlocal expanded, entries
        if _checkpoint_ctx_cancelled(ctx):
            raise RuntimeError("context canceled")
        try:
            names = sorted(os.listdir(current_abs))
        except FileNotFoundError:
            return
        for name in names:
            child_abs = os.path.join(current_abs, name)
            child_rel = f"{rel_posix}/{name}" if rel_posix else name
            try:
                entry_info = os.lstat(child_abs)
            except FileNotFoundError:
                continue
            is_dir = stat.S_ISDIR(entry_info.st_mode)
            if checkpoint_excluded(child_rel) and (
                checkpoint_restore_excluded(child_rel) or not tracker.keeps(child_rel, is_dir)
            ):
                if is_dir:
                    continue
                continue
            file_obj: Any = None
            try:
                if stat.S_ISREG(entry_info.st_mode):
                    if name == ".git":
                        raise RuntimeError(
                            f"external Git worktree metadata cannot be checkpointed: {to_slash(child_rel)}"
                        )
                    flags = os.O_RDONLY
                    if hasattr(os, "O_NONBLOCK"):
                        flags |= os.O_NONBLOCK
                    if hasattr(os, "O_BINARY"):
                        flags |= os.O_BINARY
                    try:
                        fd = os.open(child_abs, flags, 0)
                    except FileNotFoundError:
                        continue
                    try:
                        file_obj = os.fdopen(fd, "rb", closefd=True)
                    except BaseException:
                        os.close(fd)
                        raise
                    opened = os.fstat(file_obj.fileno())
                    if not stat.S_ISREG(opened.st_mode) or not _same_file(entry_info, opened):
                        raise RuntimeError(
                            f"workspace file changed while opening checkpoint entry: {to_slash(child_rel)}"
                        )
                    entry_info = opened
                header = _checkpoint_entry_header(root, child_rel, entry_info)
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise RuntimeError("workspace checkpoint exceeds file count limit")
                expanded += header.size
                if expanded > WORKSPACE_CHECKPOINT_EXPANDED_MAX:
                    raise RuntimeError("workspace checkpoint exceeds expanded size limit")
                if file_obj is not None:
                    writer.addfile(header, file_obj)
                else:
                    writer.addfile(header)
            finally:
                if file_obj is not None:
                    file_obj.close()
            if is_dir and not stat.S_ISLNK(entry_info.st_mode):
                walk(child_abs, child_rel)

    try:
        walk(os.path.abspath(root), "")
    finally:
        close_error: BaseException | None = None
        for closer in (writer.close, lambda: zipped.close()):
            try:
                closer()
            except BaseException as exc:
                if close_error is None:
                    close_error = exc
        if close_error is not None:
            raise close_error


async def create_workspace_checkpoint_to_context(ctx: Any, root: str, destination: BinaryIO) -> None:
    _create_workspace_checkpoint_to_context_sync(ctx, root, destination)


async def create_workspace_checkpoint_to(root: str, destination: BinaryIO) -> None:
    await create_workspace_checkpoint_to_context(None, root, destination)


async def create_workspace_checkpoint_context(ctx: Any, root: str) -> bytes:
    buffer = io.BytesIO()
    bounded = _CheckpointBoundedWriter(buffer, WORKSPACE_CHECKPOINT_MAX_BYTES)
    _create_workspace_checkpoint_to_context_sync(ctx, root, bounded)  # type: ignore[arg-type]
    return buffer.getvalue()


async def create_workspace_checkpoint(root: str) -> bytes:
    return await create_workspace_checkpoint_context(None, root)


def ensure_replaceable_workspace_target(root: str) -> bool:
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("workspace already exists; refusing to overwrite")
    if workspace_dir_has_content(root):
        raise RuntimeError("workspace already exists; refusing to overwrite")
    return True


def _rename_workspace_dir(source: str, target: str) -> None:
    """Rename a workspace directory with a short retry for transient Windows locks.

    Antivirus/indexing can briefly open freshly extracted files and cause
    MoveFileEx to report access denied; retry the same rename a few times
    without weakening overwrite checks (the caller already validated target).
    """
    attempts = 8 if os.name == "nt" else 1
    last_error: BaseException | None = None
    for attempt in range(attempts):
        try:
            os.rename(source, target)
            return
        except PermissionError as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.02 * (attempt + 1))
    if last_error is not None:
        raise last_error


def replace_restored_workspace_with_race_hook(stage: str, root: str, before_rename: Callable[[], None] | None = None) -> None:
    exists = ensure_replaceable_workspace_target(root)
    if not exists:
        _rename_workspace_dir(stage, root)
        return
    if before_rename is not None:
        before_rename()
    backup_parent = tempfile.mkdtemp(prefix=".workspace-replace-", dir=os.path.dirname(root) or ".")
    try:
        backup = os.path.join(backup_parent, "prev")
        _rename_workspace_dir(root, backup)
        try:
            has_content = workspace_dir_has_content(backup)
        except BaseException:
            try:
                _rename_workspace_dir(backup, root)
            except OSError:
                pass
            raise
        if has_content:
            _rename_workspace_dir(backup, root)
            raise RuntimeError("workspace already exists; refusing to overwrite")
        try:
            _rename_workspace_dir(stage, root)
        except OSError:
            _rename_workspace_dir(backup, root)
            raise
    finally:
        shutil.rmtree(backup_parent, ignore_errors=True)


def replace_restored_workspace(stage: str, root: str) -> None:
    replace_restored_workspace_with_race_hook(stage, root, None)


class _LimitedReader:
    def __init__(self, source: Any, limit: int) -> None:
        self.source = source
        self.left = limit

    def read(self, size: int = -1) -> bytes:
        if self.left <= 0:
            return b""
        if size is None or size < 0 or size > self.left:
            size = self.left
        data = self.source.read(size)
        if not data:
            return b""
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.left -= len(data)
        return data

    def readable(self) -> bool:
        return True

    def drain(self) -> None:
        while self.left > 0:
            chunk = self.read(min(65536, self.left))
            if not chunk:
                break


def _ensure_safe_parent(base: str, rel: str) -> None:
    parent = os.path.dirname(rel)
    current = ""
    for part in [p for p in parent.split(os.sep) if p not in ("", ".")]:
        current = os.path.join(current, part) if current else part
        target = os.path.join(base, current)
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            os.mkdir(target, 0o700)
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"invalid checkpoint entry: {to_slash(current)}")


def _restore_checkpoint_entry(base: str, path: str, header: tarfile.TarInfo, reader: Any) -> None:
    _ensure_safe_parent(base, path)
    target = os.path.join(base, path)
    mode = header.mode & 0o777
    if header.type == tarfile.DIRTYPE:
        if not os.path.isdir(target):
            os.mkdir(target, 0o700)
        return
    if header.type == tarfile.REGTYPE:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(target, flags, mode)
        remaining = int(header.size)
        with os.fdopen(fd, "wb", closefd=True) as handle:
            while remaining > 0:
                chunk = reader.read(min(65536, remaining))
                if not chunk:
                    raise RuntimeError("unexpected EOF")
                handle.write(chunk)
                remaining -= len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        return
    if header.type == tarfile.SYMTYPE:
        os.symlink(header.linkname, target)
        return
    raise RuntimeError("unsupported checkpoint entry")


def _unpack_workspace_checkpoint(base: str, source: Any) -> list[tuple[str, int]]:
    compressed = _LimitedReader(source, WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES + 1)
    zipped = gzip.GzipFile(fileobj=compressed, mode="rb")
    expanded_stream = _LimitedReader(zipped, WORKSPACE_CHECKPOINT_EXPANDED_MAX + 1)
    reader = tarfile.open(fileobj=expanded_stream, mode="r|")
    expanded = 0
    directories: list[tuple[str, int]] = []
    seen: set[str] = set()
    try:
        for member in reader:
            path = checkpoint_path(member.name)
            if checkpoint_restore_excluded(path) or path in seen:
                raise RuntimeError(f"invalid checkpoint entry: {to_slash(path)}")
            if len(seen) >= _MAX_ENTRIES:
                raise RuntimeError("checkpoint exceeds file count limit")
            seen.add(path)
            size = int(member.size)
            expanded += size
            if size < 0 or expanded > WORKSPACE_CHECKPOINT_EXPANDED_MAX:
                raise RuntimeError("checkpoint expanded size exceeds limit")
            data = reader.extractfile(member) if member.type == tarfile.REGTYPE else None
            _restore_checkpoint_entry(base, path, member, data if data is not None else io.BytesIO(b""))
            if member.type == tarfile.DIRTYPE:
                directories.append((path, member.mode & 0o777))
    finally:
        reader.close()
    # Finish validating gzip checksum and size limits before exposing files.
    expanded_stream.drain()
    if expanded_stream.left == 0 or compressed.left == 0:
        raise RuntimeError("checkpoint expanded size exceeds limit")
    return directories


def _restore_workspace_checkpoint_from_sync(root: str, source: Any) -> None:
    root = clean_native(root)
    ensure_replaceable_workspace_target(root)
    parent = os.path.dirname(root) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=".workspace-restore-", dir=parent)
    applied = 0
    directories: list[tuple[str, int]] = []
    try:
        directories = _unpack_workspace_checkpoint(stage, source)
        directories.sort(key=lambda item: item[0], reverse=True)
        try:
            for path, mode in directories:
                os.chmod(os.path.join(stage, path), mode)
                applied += 1
        except BaseException:
            for path, _ in directories[:applied]:
                try:
                    os.chmod(os.path.join(stage, path), 0o700)
                except OSError:
                    pass
            raise
        replace_restored_workspace(stage, root)
        applied = 0
    except BaseException:
        for path, _ in directories[:applied]:
            try:
                os.chmod(os.path.join(stage, path), 0o700)
            except OSError:
                pass
        shutil.rmtree(stage, ignore_errors=True)
        raise


async def restore_workspace_checkpoint_from(root: str, source: Any) -> None:
    _restore_workspace_checkpoint_from_sync(root, source)


async def restore_workspace_checkpoint(root: str, content: bytes) -> None:
    if not content or len(content) > WORKSPACE_CHECKPOINT_MAX_BYTES:
        raise RuntimeError("invalid workspace checkpoint size")
    await restore_workspace_checkpoint_from(root, io.BytesIO(content))


def empty_workspace_checkpoint() -> bytes:
    buffer = io.BytesIO()
    zipped = gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=6, mtime=0)
    writer = tarfile.open(fileobj=zipped, mode="w|", format=tarfile.PAX_FORMAT)
    writer.close()
    zipped.close()
    return buffer.getvalue()


async def validate_workspace_checkpoint_from(source: Any) -> None:
    temp = tempfile.mkdtemp(prefix="workspace-checkpoint-validate-")
    try:
        _unpack_workspace_checkpoint(temp, source)
    finally:
        shutil.rmtree(temp, ignore_errors=True)


async def validate_workspace_checkpoint(content: bytes) -> None:
    if not content or len(content) > WORKSPACE_CHECKPOINT_MAX_BYTES:
        raise RuntimeError("invalid workspace checkpoint size")
    await validate_workspace_checkpoint_from(io.BytesIO(content))


def _unused() -> tuple[Any, ...]:
    return (hashlib, posixpath, secrets, sys, time, is_local_path)


__all__ = [
    "CHECKPOINT_EXCLUDED_NAMES",
    "CHECKPOINT_GIT_INDEX_TIMEOUT",
    "CHECKPOINT_GIT_OUTPUT_MAX_BYTES",
    "CHECKPOINT_RESTORE_EXCLUDED_NAMES",
    "WORKSPACE_CHECKPOINT_ARCHIVE_MAX_BYTES",
    "WORKSPACE_CHECKPOINT_CHUNK_BYTES",
    "WORKSPACE_CHECKPOINT_EXPANDED_MAX",
    "WORKSPACE_CHECKPOINT_MAX_BYTES",
    "checkpoint_excluded",
    "checkpoint_path",
    "checkpoint_path_has_component",
    "checkpoint_restore_excluded",
    "create_workspace_checkpoint",
    "create_workspace_checkpoint_context",
    "create_workspace_checkpoint_to",
    "create_workspace_checkpoint_to_context",
    "empty_workspace_checkpoint",
    "ensure_replaceable_workspace_target",
    "replace_restored_workspace",
    "replace_restored_workspace_with_race_hook",
    "restore_workspace_checkpoint",
    "restore_workspace_checkpoint_from",
    "validate_workspace_checkpoint",
    "validate_workspace_checkpoint_from",
    "workspace_dir_has_content",
]