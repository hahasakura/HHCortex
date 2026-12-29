"""Workspace text-file editing with content-hash optimistic locking."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile

from .managed_files import clean_native, is_local_path, open_workspace_path, to_slash


def workspace_content_sha(content: str) -> str:
    data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    return hashlib.sha256(data).hexdigest()


def _valid_text(content: str) -> bool:
    try:
        raw = content.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(raw) <= 1 << 20 and "\x00" not in content


def write_workspace_file(root: str, path: str, content: str, expected: str) -> str:
    if not _valid_text(content):
        raise ValueError("只支持 1 MB 以内的文本文件")
    rel = resolve_workspace_edit_path(root, path, expected)
    base = os.path.abspath(root)
    target = os.path.join(base, rel)
    try:
        info = os.stat(target)
    except FileNotFoundError:
        if expected == "missing":
            create_workspace_file(base, rel, content)
            return workspace_content_sha(content)
        raise
    except OSError:
        raise
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1 << 20:
        raise RuntimeError("不是可编辑文本文件")
    with open(target, "rb") as handle:
        previous = handle.read()
    if expected == "" or hashlib.sha256(previous).hexdigest() != expected:
        raise RuntimeError("文件内容已变化，请重新读取后再保存")
    try:
        previous.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError("二进制文件不可编辑") from exc
    if b"\x00" in previous:
        raise RuntimeError("二进制文件不可编辑")
    replace_workspace_file(base, base, rel, content, stat.S_IMODE(info.st_mode))
    return workspace_content_sha(content)


def replace_workspace_file(base: str, root: str, rel: str, content: str, perm: int) -> None:
    parent = os.path.join(root, os.path.dirname(rel))
    fd, temp = tempfile.mkstemp(prefix=".agentflow-edit-", dir=parent)
    try:
        try:
            os.chmod(temp, perm)
        except OSError:
            pass
        payload = content.encode("utf-8")
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, os.path.join(base, rel))
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def resolve_workspace_edit_path(root: str, path: str, expected: str) -> str:
    rel = clean_native(path)
    if rel == "." or os.path.isabs(rel) or rel == ".." or rel.startswith(".." + os.sep):
        raise ValueError("invalid workspace path")
    if not is_local_path(rel):
        raise ValueError("invalid workspace path")
    for part in to_slash(rel).split("/"):
        if part.startswith("."):
            raise ValueError("隐藏文件不可编辑")
    current = rel
    while current not in (".", ""):
        try:
            info = os.lstat(os.path.join(root, current))
        except FileNotFoundError:
            if current == rel and expected == "missing":
                current = os.path.dirname(current)
                continue
            if current == rel:
                raise RuntimeError(
                    f'文件 {to_slash(rel)} 不存在：新建文件时 expectedSha256 传 "missing"'
                ) from None
            raise RuntimeError(
                f"目录 {to_slash(current)} 不存在：先在终端里 mkdir -p 创建目录，再新建文件"
            ) from None
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError("符号链接不可编辑")
        current = os.path.dirname(current)
    return rel


def create_workspace_file(base: str, rel: str, content: str) -> None:
    target = os.path.join(base, rel)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(target, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise


_ = open_workspace_path

__all__ = [
    "create_workspace_file",
    "replace_workspace_file",
    "resolve_workspace_edit_path",
    "workspace_content_sha",
    "write_workspace_file",
]