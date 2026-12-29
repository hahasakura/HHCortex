"""Safe, bounded extraction of vendor CLI tar.gz archives."""

from __future__ import annotations

import gzip
import os
import posixpath
import stat as stat_module
import tarfile
from typing import IO

from .errors import ManagedCLIError

MAX_EXPANDED_VENDOR_ARCHIVE = 1 << 30
MAX_VENDOR_MEMBERS = 20000

maxExpandedVendorArchive = MAX_EXPANDED_VENDOR_ARCHIVE
maxVendorMembers = MAX_VENDOR_MEMBERS


class _LimitedReader:
    """Read at most ``limit`` decompressed bytes, like io.LimitedReader."""

    def __init__(self, source: IO[bytes], limit: int) -> None:
        self.source = source
        self.remaining = limit

    def read(self, size: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        if size is None or size < 0:
            size = self.remaining
        size = min(size, self.remaining)
        data = self.source.read(size)
        if data:
            self.remaining -= len(data)
        return data


def _clean_name(name: str) -> str:
    if name == "":
        return "."
    cleaned = posixpath.normpath(name)
    while cleaned.startswith("//"):
        cleaned = cleaned[1:]
    return cleaned


def _within_dir(root: str, path: str) -> bool:
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return False
    return rel != ".." and not rel.startswith(".." + os.sep) and not os.path.isabs(rel)


def _ensure_within(root: str, target: str) -> None:
    real_root = os.path.realpath(root)
    real_target = os.path.realpath(target)
    if real_target != real_root and not _within_dir(real_root, real_target):
        raise ManagedCLIError("vendor archive entry escapes its installation")


def _safe_rel_name(name: str) -> str:
    if name in ("", ".", "..") or posixpath.isabs(name) or name.startswith("../"):
        raise ManagedCLIError("vendor archive entry escapes its installation")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ManagedCLIError("vendor archive entry escapes its installation")
    return "/".join(parts)


def _ensure_parent_dirs(root: str, rel_name: str) -> str:
    rel_dir = posixpath.dirname(rel_name)
    current = root
    if rel_dir not in ("", "."):
        for part in rel_dir.split("/"):
            current = os.path.join(current, part)
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                os.mkdir(current, 0o700)
                os.chmod(current, 0o700)
                continue
            if stat_module.S_ISLNK(info.st_mode):
                _ensure_within(root, current)
                if not os.path.isdir(current):
                    raise ManagedCLIError("vendor archive entry is not a directory")
                continue
            if not stat_module.S_ISDIR(info.st_mode):
                raise ManagedCLIError("vendor archive entry escapes its installation")
    _ensure_within(root, current)
    return os.path.join(root, *rel_name.split("/"))


def _extract_member(root: str, member: tarfile.TarInfo, data: IO[bytes], name: str) -> None:
    rel_name = _safe_rel_name(name)
    if member.isdir():
        target = _ensure_parent_dirs(root, rel_name)
        if not os.path.exists(target):
            os.mkdir(target, 0o700)
            os.chmod(target, 0o700)
        else:
            info = os.lstat(target)
            if not stat_module.S_ISDIR(info.st_mode) or stat_module.S_ISLNK(info.st_mode):
                raise ManagedCLIError("vendor archive entry is not a directory")
        return
    target = _ensure_parent_dirs(root, rel_name)
    if member.issym():
        linkname = member.linkname
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(rel_name), linkname))
        while joined.startswith("//"):
            joined = joined[1:]
        if posixpath.isabs(linkname) or joined == ".." or joined.startswith("../"):
            raise ManagedCLIError("vendor archive symlink escapes its installation")
        _ensure_within(root, os.path.dirname(target))
        os.symlink(linkname, target)
        return
    is_regular = member.isreg() or member.type == tarfile.AREGTYPE
    if not is_regular:
        raise ManagedCLIError("unsupported vendor archive entry type")
    mode = 0o700 if (member.mode & 0o111) != 0 else 0o600
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(target, flags, mode)
    written = 0
    try:
        with os.fdopen(fd, "wb", buffering=0) as handle:
            while written < member.size:
                chunk = data.read(min(65536, member.size - written))
                if not chunk:
                    raise ManagedCLIError("unexpected EOF in vendor archive")
                handle.write(chunk)
                written += len(chunk)
        os.chmod(target, mode)
    except BaseException:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise


def extract_vendor_archive(provider: str, archive: str, dest: str) -> None:
    """Extract a vendor archive using path, size and symlink rules."""

    with open(archive, "rb") as src, gzip.GzipFile(fileobj=src, mode="rb") as zr:
        os.mkdir(dest, 0o700)
        os.chmod(dest, 0o700)
        expanded = _LimitedReader(
            zr,
            MAX_EXPANDED_VENDOR_ARCHIVE + (MAX_VENDOR_MEMBERS + 1) * 1024,
        )
        total = 0
        try:
            with tarfile.open(fileobj=expanded, mode="r|") as stream:  # type: ignore[arg-type]
                index = 0
                while True:
                    try:
                        member = stream.next()
                    except tarfile.TarError:
                        if expanded.remaining <= 0:
                            raise ManagedCLIError("expanded vendor archive exceeds size limit") from None
                        raise
                    if member is None:
                        break
                    if (
                        index >= MAX_VENDOR_MEMBERS
                        or member.size < 0
                        or member.size > MAX_EXPANDED_VENDOR_ARCHIVE - total
                    ):
                        raise ManagedCLIError("expanded vendor archive exceeds size limit")
                    index += 1
                    total += member.size
                    name = _clean_name(member.name)
                    if provider == "agy":
                        if name != "antigravity":
                            continue
                        if not (member.isreg() or member.type == tarfile.AREGTYPE):
                            raise ManagedCLIError("Antigravity archive entry is not a regular file")
                        name = "agy"
                    else:
                        if name == "dist-package" and member.isdir():
                            continue
                        prefix = "dist-package/"
                        if not name.startswith(prefix):
                            raise ManagedCLIError("Cursor archive entry escapes its distribution directory")
                        name = name[len(prefix) :]
                    extracted = stream.extractfile(member) if not member.isdir() and not member.issym() else None
                    try:
                        if extracted is None:
                            extracted = _EmptyReader()  # type: ignore[assignment]
                        _extract_member(dest, member, extracted, name)
                    finally:
                        if extracted is not None and hasattr(extracted, "close"):
                            extracted.close()
        except Exception as exc:
            if expanded.remaining <= 0:
                raise ManagedCLIError("expanded vendor archive exceeds size limit") from exc
            raise
        # Finish the gzip checksum check and enforce the expanded limit.
        try:
            while True:
                if expanded.read(65536) == b"":
                    break
        except Exception as exc:
            if expanded.remaining <= 0:
                raise ManagedCLIError("expanded vendor archive exceeds size limit") from exc
            raise
        if expanded.remaining <= 0:
            raise ManagedCLIError("expanded vendor archive exceeds size limit")


class _EmptyReader:
    def read(self, size: int = -1) -> bytes:
        del size
        return b""


extractVendorArchive = extract_vendor_archive

__all__ = [
    "MAX_EXPANDED_VENDOR_ARCHIVE",
    "MAX_VENDOR_MEMBERS",
    "extractVendorArchive",
    "extract_vendor_archive",
    "maxExpandedVendorArchive",
    "maxVendorMembers",
]