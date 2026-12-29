"""Deterministic static preview archives (tar.zst)."""

from __future__ import annotations

import hashlib
import io
import os
import posixpath
import stat as statmod
import tarfile
import tempfile
import time
from dataclasses import dataclass

import zstandard

from .path import (
    ErrLimitExceeded,
    ErrMissingIndex,
    ErrUnsafePath,
    ErrUnsupportedEntry,
    PreviewError,
    sanitize_archive_member,
    sanitize_rel_path,
)
from .store import Limits, Result, content_key

TAR_EPOCH = 0


@dataclass
class FileEntry:
    abs: str
    name: str
    mode: int
    size: int


def _reject_special(path: str, st: os.stat_result) -> None:
    mode = st.st_mode
    if statmod.S_ISLNK(mode):
        raise ErrUnsupportedEntry(f"symlink {path}")
    if (
        statmod.S_ISCHR(mode)
        or statmod.S_ISBLK(mode)
        or statmod.S_ISFIFO(mode)
        or statmod.S_ISSOCK(mode)
    ):
        raise ErrUnsupportedEntry(f"special file {path}")
    if statmod.S_ISDIR(mode):
        return
    if getattr(st, "st_nlink", 1) > 1:
        raise ErrUnsupportedEntry(f"hardlink {path}")


def check_tar_file_count(files: int, limits: Limits) -> None:
    if limits.max_files > 0 and files > limits.max_files:
        raise ErrLimitExceeded(f"more than {limits.max_files} files")


def check_expanded_size(expanded: int, limits: Limits) -> None:
    if limits.max_expanded > 0 and expanded > limits.max_expanded:
        raise ErrLimitExceeded("expanded size")


_check_file_count = check_tar_file_count
_check_expanded = check_expanded_size


def _collect_regular_files(workspace: str, root: str, limits: Limits) -> tuple[list[FileEntry], int]:
    entries: list[FileEntry] = []
    expanded = 0

    def walk(path: str) -> None:
        nonlocal expanded
        st = os.lstat(path)
        _reject_special(path, st)
        rel = os.path.relpath(path, root)
        if rel == ".":
            pass
        else:
            rel = rel.replace(os.sep, "/")
            sanitize_archive_member(rel)
            if not statmod.S_ISDIR(st.st_mode):
                if not statmod.S_ISREG(st.st_mode):
                    raise ErrUnsupportedEntry(rel)
                _check_file_count(len(entries) + 1, limits)
                expanded += st.st_size
                _check_expanded(expanded, limits)
                entries.append(FileEntry(abs=path, name=rel, mode=st.st_mode, size=st.st_size))
        if statmod.S_ISDIR(st.st_mode):
            try:
                names = sorted(os.listdir(path))
            except OSError:
                raise
            for name in names:
                walk(os.path.join(path, name))

    walk(root)
    entries.sort(key=lambda item: item.name)
    return entries, expanded


def contains_index(entries, index_file: str) -> bool:
    return any(item.name == index_file for item in entries)


_contains_index = contains_index


def _tar_format(entries: list[FileEntry]) -> int:
    for item in entries:
        try:
            encoded = item.name.encode("utf-8")
        except UnicodeEncodeError:
            return tarfile.PAX_FORMAT
        if len(encoded) > 100 or (len(encoded) == 0):
            return tarfile.PAX_FORMAT
        if not item.name.isascii():
            return tarfile.PAX_FORMAT
    return tarfile.USTAR_FORMAT


def _write_tar_file(archive: tarfile.TarFile, item: FileEntry) -> None:
    try:
        with open(item.abs, "rb") as src:
            data = src.read(item.size + 1)
    except OSError:
        raise
    if len(data) != item.size:
        raise ValueError(f"preview file {item.name} changed during archive")
    info = tarfile.TarInfo(name=item.name)
    info.type = tarfile.REGTYPE
    info.mode = 0o755 if (item.mode & 0o111) else 0o644
    info.size = item.size
    info.mtime = TAR_EPOCH
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    archive.addfile(info, io.BytesIO(data))


def write_tar_zst(dst, entries: list[FileEntry], max_compressed: int) -> tuple[str, int]:
    spool = tempfile.SpooledTemporaryFile(max_size=8 << 20)
    try:
        with tarfile.open(fileobj=spool, mode="w", format=_tar_format(entries)) as archive:
            for item in entries:
                _write_tar_file(archive, item)
        spool.seek(0)
        digest = hashlib.sha256()
        total = 0
        compressor = zstandard.ZstdCompressor().compressobj()

        def emit(chunk: bytes) -> None:
            nonlocal total
            if not chunk:
                return
            if max_compressed > 0 and total + len(chunk) > max_compressed:
                raise ErrLimitExceeded("compressed size")
            dst.write(chunk)
            digest.update(chunk)
            total += len(chunk)

        while True:
            chunk = spool.read(64 << 10)
            if not chunk:
                break
            emit(compressor.compress(chunk))
        emit(compressor.flush())
        return digest.hexdigest(), total
    finally:
        spool.close()


_write_tar_zst = write_tar_zst


def archive_dir(workspace: str, source_path: str, index_file: str, limits: Limits, dst) -> Result:
    workspace = os.path.abspath(workspace)
    rel = sanitize_rel_path(source_path)
    index_file = sanitize_rel_path(index_file)
    root = workspace
    for part in rel.split("/"):
        root = os.path.join(root, *part.split("/"))
        try:
            st = os.lstat(root)
        except OSError as exc:
            raise PreviewArchiveError(f"open preview source: {exc}") from exc
        _reject_special(root, st)
        if not statmod.S_ISDIR(st.st_mode):
            raise ValueError(f'preview source "{rel}" is not a directory')
    entries, expanded = _collect_regular_files(workspace, root, limits)
    if not contains_index(entries, index_file):
        raise ErrMissingIndex(index_file)
    sha, compressed = write_tar_zst(dst, entries, limits.max_compressed)
    return Result(
        storage_key=content_key(sha),
        sha256=sha,
        compressed_size=compressed,
        expanded_size=expanded,
        file_count=len(entries),
        entry_file=index_file,
    )


class PreviewArchiveError(PreviewError):
    default_message = "preview archive error"


class _CountingHashReader:
    def __init__(self, src, limit: int) -> None:
        self.src = src
        self.limit = limit
        self.count = 0
        self.hash = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        if self.limit > 0 and size >= 0 and self.count + size > self.limit:
            remaining = self.limit - self.count
            if remaining <= 0:
                # Verify if there is truly more data before failing.
                probe = self.src.read(1)
                if probe:
                    raise ErrLimitExceeded("compressed size")
                return b""
            data = self.src.read(remaining + 1)
            if len(data) > remaining:
                raise ErrLimitExceeded("compressed size")
        else:
            data = self.src.read(size)
            if self.limit > 0 and self.count + len(data) > self.limit:
                raise ErrLimitExceeded("compressed size")
        if data:
            self.hash.update(data)
            self.count += len(data)
        return data

    def readinto(self, b) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)

    def readable(self) -> bool:
        return True


def tar_regular_member(info: tarfile.TarInfo) -> tuple[str, bool]:
    if info.type in (tarfile.DIRTYPE, b"5"):
        return "", True
    if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE):
        raise ErrUnsupportedEntry(f"tar type {info.type!r}")
    name = sanitize_archive_member(info.name)
    return name, False


_tar_regular_member = tar_regular_member


def _raise_if_limit(exc: BaseException) -> None:
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, ErrLimitExceeded):
            raise cur from None
        cur = cur.__cause__


def _open_decompressed(src, with_hash: bool, max_compressed: int):
    reader = src
    counter: _CountingHashReader | None = None
    if with_hash:
        counter = _CountingHashReader(src, max_compressed)
        reader = counter
    dec = zstandard.ZstdDecompressor().stream_reader(reader, read_across_frames=True)
    return dec, counter


def inspect_tar_zst(src, index_file: str, limits: Limits) -> Result:
    index_file = sanitize_rel_path(index_file)
    dec, counter = _open_decompressed(src, True, limits.max_compressed)
    assert counter is not None
    files = 0
    expanded = 0
    found = False
    try:
        try:
            archive = tarfile.open(fileobj=dec, mode="r|")
        except Exception as exc:
            _raise_if_limit(exc)
            raise PreviewArchiveError(f"zstd decoder: {exc}") from exc
        try:
            while True:
                try:
                    info = archive.next()
                except Exception as exc:
                    _raise_if_limit(exc)
                    raise PreviewArchiveError(f"read preview tar: {exc}") from exc
                if info is None:
                    break
                try:
                    name, skip = _tar_regular_member(info)
                except PreviewError:
                    raise
                if skip:
                    continue
                if info.linkname:
                    raise ErrUnsupportedEntry(f"link {name}")
                files += 1
                _check_file_count(files, limits)
                expanded += info.size
                _check_expanded(expanded, limits)
                try:
                    body = archive.extractfile(info)
                    copied = 0
                    if body is not None:
                        while True:
                            chunk = body.read(64 << 10)
                            if not chunk:
                                break
                            copied += len(chunk)
                        if copied != info.size:
                            # archive may raise earlier for short files
                            raise ValueError(f"tar member {name} size mismatch")
                except Exception as exc:
                    _raise_if_limit(exc)
                    if isinstance(exc, (ErrUnsupportedEntry, ErrUnsafePath, ErrLimitExceeded)):
                        raise
                    raise PreviewArchiveError(f"read preview tar: {exc}") from exc
                if name == index_file:
                    found = True
        finally:
            try:
                archive.close()
            except Exception:
                pass
        try:
            while dec.read(64 << 10):
                pass
        except ErrLimitExceeded:
            raise
        except Exception as exc:
            _raise_if_limit(exc)
            if not isinstance(exc, EOFError):
                raise PreviewArchiveError(str(exc)) from exc
    finally:
        try:
            dec.close()
        except Exception:
            pass
    if not found:
        raise ErrMissingIndex(index_file)
    # Counter needs to include any remaining bytes consumed while draining;
    # the decoder wrapper has already hashed every byte it read.
    sha = counter.hash.hexdigest()
    return Result(
        storage_key=content_key(sha),
        sha256=sha,
        compressed_size=counter.count,
        expanded_size=expanded,
        file_count=files,
        entry_file=index_file,
    )


def extract_tar_member(src, root: str, name: str, size: int) -> None:
    full = os.path.join(root, *name.split("/"))
    parent = os.path.dirname(full)
    os.makedirs(parent, mode=0o755, exist_ok=True)
    flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(full, flags, 0o644)
    copied = 0
    with os.fdopen(fd, "wb") as out:
        remaining = size
        while remaining > 0:
            chunk = src.read(min(64 << 10, remaining))
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            out.write(chunk)
            copied += len(chunk)
            remaining -= len(chunk)
        out.flush()
    if copied != size:
        raise ValueError(f"extracted {name} size mismatch")


_extract_tar_member = extract_tar_member


def extract_tar_zst(src, dest: str, limits: Limits) -> None:
    parent = os.path.dirname(os.path.abspath(dest))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="expand-", dir=parent)
    try:
        dec, _ = _open_decompressed(src, False, 0)
        files = 0
        expanded = 0
        try:
            archive = tarfile.open(fileobj=dec, mode="r|")
        except Exception as exc:
            raise PreviewArchiveError(str(exc)) from exc
        try:
            while True:
                try:
                    info = archive.next()
                except Exception as exc:
                    raise PreviewArchiveError(str(exc)) from exc
                if info is None:
                    break
                name, skip = _tar_regular_member(info)
                if skip:
                    continue
                files += 1
                _check_file_count(files, limits)
                expanded += info.size
                _check_expanded(expanded, limits)
                stream = archive.extractfile(info)
                if stream is None:
                    raise ErrUnsupportedEntry(name)
                _extract_tar_member(stream, tmp, name, info.size)
        finally:
            try:
                archive.close()
            except Exception:
                pass
            try:
                dec.close()
            except Exception:
                pass
        if os.path.isdir(dest) and not os.path.islink(dest):
            import shutil

            shutil.rmtree(dest)
        elif os.path.lexists(dest):
            os.remove(dest)
        # Windows can transiently reject a directory rename (AV/indexer hold),
        # so retry the rename.
        for attempt in range(6):
            try:
                os.rename(tmp, dest)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
        tmp = ""
    finally:
        if tmp:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)


def read_tar_zst_member(src, name: str, limits: Limits) -> bytes:
    want = sanitize_archive_member(name)
    dec, _ = _open_decompressed(src, False, 0)
    files = 0
    try:
        try:
            archive = tarfile.open(fileobj=dec, mode="r|")
        except Exception as exc:
            raise PreviewArchiveError(str(exc)) from exc
        try:
            while True:
                try:
                    info = archive.next()
                except Exception as exc:
                    raise PreviewArchiveError(str(exc)) from exc
                if info is None:
                    break
                member, skip = _tar_regular_member(info)
                if skip:
                    continue
                files += 1
                _check_file_count(files, limits)
                if member != want:
                    continue
                _check_expanded(info.size, limits)
                stream = archive.extractfile(info)
                body = b"" if stream is None else stream.read(info.size + 1)
                if len(body) != info.size:
                    raise ValueError(f"extracted {member} size mismatch")
                return body
        finally:
            try:
                archive.close()
            except Exception:
                pass
    finally:
        try:
            dec.close()
        except Exception:
            pass
    raise FileNotFoundError(want)


HISTORY_CALLS = (b"pushState", b"replaceState")
history_calls = HISTORY_CALLS


def contains_any(src, needles) -> bool:
    overlap = max((len(needle) - 1 for needle in needles), default=0)
    kept = b""
    while True:
        chunk = src.read(64 << 10)
        if not chunk:
            return False
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        data = kept + chunk
        if any(bytes(needle) in data for needle in needles):
            return True
        kept = data[-overlap:] if overlap > 0 else b""


def uses_history_api(src, limits: Limits, site: str = "") -> bool:
    dec, _ = _open_decompressed(src, False, 0)
    files = 0
    try:
        try:
            archive = tarfile.open(fileobj=dec, mode="r|")
        except Exception as exc:
            raise PreviewArchiveError(str(exc)) from exc
        try:
            while True:
                try:
                    info = archive.next()
                except Exception as exc:
                    raise PreviewArchiveError(str(exc)) from exc
                if info is None:
                    return False
                if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                    continue
                files += 1
                _check_file_count(files, limits)
                if site and not info.name.startswith(site + "/"):
                    continue
                ext = posixpath.splitext(info.name)[1].lower()
                if ext not in (".js", ".mjs", ".cjs", ".html", ".htm"):
                    continue
                stream = archive.extractfile(info)
                if stream is None:
                    continue
                if contains_any(stream, HISTORY_CALLS):
                    return True
        finally:
            try:
                archive.close()
            except Exception:
                pass
    finally:
        try:
            dec.close()
        except Exception:
            pass


ArchiveDir = archive_dir
InspectTarZst = inspect_tar_zst
ExtractTarZst = extract_tar_zst
ReadTarZstMember = read_tar_zst_member
UsesHistoryAPI = uses_history_api

__all__ = [
    "HISTORY_CALLS",
    "TAR_EPOCH",
    "ArchiveDir",
    "ExtractTarZst",
    "FileEntry",
    "InspectTarZst",
    "PreviewArchiveError",
    "ReadTarZstMember",
    "UsesHistoryAPI",
    "archive_dir",
    "check_expanded_size",
    "check_tar_file_count",
    "contains_any",
    "contains_index",
    "extract_tar_member",
    "extract_tar_zst",
    "history_calls",
    "inspect_tar_zst",
    "read_tar_zst_member",
    "tar_regular_member",
    "uses_history_api",
    "write_tar_zst",
]
