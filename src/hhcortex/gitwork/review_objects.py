"""Minimal isolated Git snapshot used for commit-to-commit review diffs."""

from __future__ import annotations

import os
import posixpath
import shutil
import stat as statmod
import sys
import tempfile
from typing import Any

from .patch import is_object_id
from .util import is_local_path
from .worktree_metadata import (
    BASELINE_NAME,
    CheckoutMetadata,
    WorkspaceMetadataError,
    WorkspaceRoot,
    read_metadata_file,
    real_workspace_directory,
)

REVIEW_OBJECT_COPY_LIMIT = 128 << 20


def _workspace_path(workspace: WorkspaceRoot, relative: str) -> str:
    return workspace._path(relative)


async def review_snapshot(
    ctx: Any, workspace: WorkspaceRoot, metadata: CheckoutMetadata, baseline: str
) -> tuple[str, str]:
    common = metadata.common or metadata.dir
    try:
        head = review_head(workspace, metadata.dir, common)
    except Exception as exc:
        raise ValueError("checkout HEAD is unavailable") from exc
    if len(head) != len(baseline):
        raise ValueError("checkout HEAD is unavailable")
    parent = os.path.dirname(workspace.name)
    try:
        directory = tempfile.mkdtemp(prefix=".hhcortex-review-", dir=parent)
    except OSError:
        directory = tempfile.mkdtemp(prefix="hhcortex-review-")
    objects = os.path.join(common, "objects")
    try:
        create_review_snapshot(ctx, workspace, objects, directory, head)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory, head


ReviewSnapshot = review_snapshot
reviewSnapshot = review_snapshot


def review_head(workspace: WorkspaceRoot, git_dir: str, common: str) -> str:
    value = read_metadata_file(workspace, os.path.join(git_dir, "HEAD"), 8192)
    head = value.strip()
    if is_object_id(head):
        return head
    if not head.startswith("ref: "):
        raise WorkspaceMetadataError("invalid checkout HEAD")
    ref = head[len("ref: ") :]
    if (
        not ref.startswith("refs/heads/")
        or not is_local_path(ref)
        or posixpath.normpath(ref) != ref
        or any(ch in ref for ch in "\x00\r\n")
    ):
        raise WorkspaceMetadataError("invalid checkout HEAD")
    read_ok = False
    try:
        ref_value = read_metadata_file(workspace, os.path.join(common, ref), 80)
        read_ok = True
    except FileNotFoundError:
        ref_value = ""
    except Exception as exc:
        raise WorkspaceMetadataError("invalid checkout ref") from exc
    if read_ok:
        oid = ref_value.strip()
        if is_object_id(oid):
            return oid
        raise WorkspaceMetadataError("invalid checkout ref")
    try:
        packed = read_metadata_file(workspace, os.path.join(common, "packed-refs"), 4 << 20)
    except Exception:
        raise
    for line in packed.split("\n"):
        oid, sep, name = line.partition(" ")
        if sep and name == ref and is_object_id(oid):
            return oid
    raise WorkspaceMetadataError("checkout ref is unavailable")


ReviewHEAD = review_head


def _read_review_object_dir(workspace: WorkspaceRoot, relative: str) -> list[os.DirEntry[str]]:
    path = _workspace_path(workspace, relative)
    try:
        info = os.lstat(path)
    except OSError:
        raise
    if not statmod.S_ISDIR(info.st_mode):
        raise WorkspaceMetadataError("invalid Git object directory")
    entries = list(os.scandir(path))
    entries.sort(key=lambda entry: entry.name)
    return entries


def _is_review_object_name(prefix: str, filename: str, size: int) -> bool:
    if prefix != "pack":
        return len(prefix) + len(filename) == size and is_object_id(prefix + filename)
    base, sep, ext = filename.partition(".")
    if not sep or not base.startswith("pack-"):
        return False
    oid = base[len("pack-") :]
    return len(oid) == size and is_object_id(oid) and ext in ("pack", "idx")


def _snapshot_review_object(
    workspace: WorkspaceRoot, source: str, target: str, remaining: list[int]
) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = workspace.open_file(source, flags, 0)
    except OSError:
        raise
    try:
        info = os.fstat(fd)
        if not statmod.S_ISREG(info.st_mode):
            raise ValueError("invalid Git object file")
        if sys.platform.startswith("linux"):
            try:
                os.link(f"/proc/self/fd/{fd}", target, follow_symlinks=True)
            except OSError:
                pass
            else:
                return
        if info.st_size > remaining[0]:
            raise ValueError("Git object snapshot exceeds the workspace review limit")
        out = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600
        )
        written = 0
        try:
            while True:
                limit = remaining[0] + 1 - written
                if limit <= 0:
                    break
                chunk = os.read(fd, min(65536, limit))
                if not chunk:
                    break
                os.write(out, chunk)
                written += len(chunk)
        except OSError:
            raise ValueError("failed to prepare Git object snapshot") from None
        finally:
            os.close(out)
        remaining[0] -= written
        if remaining[0] < 0:
            raise ValueError("failed to prepare Git object snapshot")
    finally:
        os.close(fd)


def create_review_snapshot(
    ctx: Any, workspace: WorkspaceRoot, source: str, target: str, head: str
) -> None:
    real_workspace_directory(workspace, source)
    objects = os.path.join(target, "objects")
    for directory in (objects, os.path.join(target, "refs")):
        os.mkdir(directory, 0o700)
    with open(os.path.join(target, "HEAD"), "wb") as handle:
        handle.write((head + "\n").encode("utf-8"))
    config = "[core]\nattributesFile = " + os.devnull + "\n"
    if len(head) == 64:
        config += "repositoryformatversion = 1\n[extensions]\nobjectformat = sha256\n"
    with open(os.path.join(target, "config"), "wb") as handle:
        handle.write(config.encode("utf-8"))
    dirs = _read_review_object_dir(workspace, source)
    remaining = [REVIEW_OBJECT_COPY_LIMIT]
    for entry in dirs:
        prefix = entry.name
        if prefix != "pack" and not (
            len(prefix) == 2 and is_object_id(prefix + "0" * (len(head) - 2))
        ):
            continue
        if not entry.is_dir(follow_symlinks=False):
            raise ValueError("invalid Git object directory")
        files = _read_review_object_dir(workspace, os.path.join(source, prefix))
        destination = os.path.join(objects, prefix)
        os.mkdir(destination, 0o700)
        for item in files:
            name = item.name
            if not _is_review_object_name(prefix, name, len(head)):
                continue
            _snapshot_review_object(
                workspace,
                os.path.join(source, prefix, name),
                os.path.join(destination, name),
                remaining,
            )


CreateReviewSnapshot = create_review_snapshot

__all__ = [
    "BASELINE_NAME",
    "REVIEW_OBJECT_COPY_LIMIT",
    "CreateReviewSnapshot",
    "ReviewHEAD",
    "ReviewSnapshot",
    "create_review_snapshot",
    "review_head",
    "review_snapshot",
]
