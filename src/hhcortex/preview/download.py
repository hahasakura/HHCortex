"""ZIP download conversion from stored preview tar.zst bundles."""

from __future__ import annotations

import datetime as dt
import os
import struct
import tarfile
import tempfile
import zipfile

import zstandard

from ..domain import constants
from ..domain import preview as preview_rules
from ..gofmt import go_quote
from .config import (
    DEFAULT_MAX_COMPRESSED,
    DEFAULT_MAX_EXPANDED,
    DEFAULT_MAX_FILES,
    Config,
)
from .path import (
    ErrLimitExceeded,
    ErrMissingIndex,
    ErrPreviewExpired,
    ErrPreviewNotReady,
    ErrUnsupportedEntry,
    PreviewError,
    sanitize_archive_member,
)


class PreviewCanceledError(PreviewError):
    default_message = "context canceled"


def _check_ctx(ctx) -> None:
    if ctx is None:
        return
    fn = getattr(ctx, "raise_if_cancelled", None)
    if callable(fn):
        fn()
        return
    fn = getattr(ctx, "throw_if_cancelled", None)
    if callable(fn):
        fn()
        return
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        if cancelled():
            raise PreviewCanceledError()
        return
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set) and is_set():
        raise PreviewCanceledError()


def download_entry_name(hdr: tarfile.TarInfo) -> tuple[str, bool]:
    """Return (name, skip). Directories skip; other special entries raise."""
    if hdr.type in (tarfile.DIRTYPE, b"5"):
        return "", True
    if hdr.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.CONTTYPE) or hdr.linkname:
        raise ErrUnsupportedEntry()
    return sanitize_archive_member(hdr.name), False


def _zip_date_time(mtime: float) -> tuple[int, int, int, int, int, int]:
    try:
        value = dt.datetime.fromtimestamp(float(mtime), dt.UTC)
    except (OverflowError, OSError, ValueError):
        return (1980, 1, 1, 0, 0, 0)
    if value.year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    if value.year > 2107:
        return (2107, 12, 31, 23, 59, 58)
    return (value.year, value.month, value.day, value.hour, value.minute, value.second)


def _zip_header(name: str, mtime: float) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo(name, date_time=_zip_date_time(mtime))
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.create_system = 3
    zi.external_attr = 0o100644 << 16
    if mtime:
        stamp = int(float(mtime))
        if 0 <= stamp <= 0xFFFFFFFF:
            zi.extra = struct.pack("<HHBI", 0x5455, 5, 1, stamp)
    return zi


def copy_download_member(ctx, zf: zipfile.ZipFile, src, name: str, hdr: tarfile.TarInfo) -> None:
    _check_ctx(ctx)
    zi = _zip_header(name, hdr.mtime)
    written = 0
    with zf.open(zi, "w") as member:
        remaining = int(hdr.size)
        while remaining > 0:
            _check_ctx(ctx)
            chunk = src.read(min(64 << 10, remaining))
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode()
            member.write(chunk)
            written += len(chunk)
            remaining -= len(chunk)
    if written != hdr.size:
        raise PreviewError(f"preview file {go_quote(name)} size mismatch")


def write_download_zip(ctx, src, entry_file: str, limits, dst) -> None:
    """Convert tar.zst ``src`` into a ZIP in ``dst`` preserving files."""
    try:
        dec = zstandard.ZstdDecompressor().stream_reader(src, read_across_frames=True)
    except Exception as exc:
        raise PreviewError(f"zstd decoder: {exc}") from exc
    zf = zipfile.ZipFile(dst, mode="w", compression=zipfile.ZIP_DEFLATED, allowZip64=True)
    seen: set[str] = set()
    expanded = 0
    try:
        try:
            archive = tarfile.open(fileobj=dec, mode="r|")
        except Exception as exc:
            raise PreviewError(f"zstd decoder: {exc}") from exc
        while True:
            _check_ctx(ctx)
            try:
                hdr = archive.next()
            except Exception as exc:
                raise PreviewError(str(exc)) from exc
            if hdr is None:
                break
            name, skip = download_entry_name(hdr)
            if skip:
                continue
            if name in seen:
                raise PreviewError(f"duplicate preview file {go_quote(name)}")
            max_files = limits.max_files if limits.max_files is not None else 0
            max_expanded = limits.max_expanded if limits.max_expanded is not None else 0
            if len(seen) >= max_files or hdr.size > max_expanded - expanded:
                raise ErrLimitExceeded()
            seen.add(name)
            expanded += int(hdr.size)
            member = archive.extractfile(hdr)
            if member is None:
                raise ErrUnsupportedEntry()
            copy_download_member(ctx, zf, member, name, hdr)
        archive.close()
        if entry_file not in seen:
            raise ErrMissingIndex()
        while True:
            _check_ctx(ctx)
            chunk = dec.read(64 << 10)
            if not chunk:
                break
        zf.close()
    except BaseException:
        try:
            zf.close()
        except Exception:
            pass
        raise
    finally:
        try:
            dec.close()
        except Exception:
            pass


class PreviewDownload:
    """Seekable temporary ZIP; close removes the file."""

    def __init__(self, file, name: str) -> None:
        self.file = file
        self.name = name
        self._closed = False

    def read(self, size: int = -1):
        return self.file.read(size)

    def seek(self, offset: int, whence: int = 0):
        return self.file.seek(offset, whence)

    def tell(self):
        return self.file.tell()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.file.close()
        finally:
            try:
                os.remove(self.name)
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self.file, name)


previewDownload = PreviewDownload


async def open_download(service, preview, ctx=None):
    if preview.status in (constants.PreviewExpired, constants.PreviewDeleted, constants.PreviewDeleting):
        raise ErrPreviewExpired()
    if preview.expires_at is not None and preview.expires_at.year > 1:
        now = service.clock()
        expires = preview.expires_at
        if now.tzinfo is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=now.tzinfo)
        elif now.tzinfo is None and expires.tzinfo is not None:
            now = now.replace(tzinfo=expires.tzinfo)
        if not expires > now:
            raise ErrPreviewExpired()
    if not preview_rules.run_preview_serveable(preview):
        raise ErrPreviewNotReady()
    _check_ctx(ctx)
    key = preview.storage_key or preview.content_sha256
    opened = await service._store_open(key)
    if isinstance(opened, tuple):
        src = opened[0]
    else:
        src = opened
    try:
        try:
            _obj = opened[1] if isinstance(opened, tuple) and len(opened) > 1 else None
            size = getattr(_obj, "size", 0) if _obj is not None else 0
            if size is None:
                size = 0
            limited = service.limits().with_defaults(
                Config(
                    max_files=DEFAULT_MAX_FILES,
                    max_compressed=DEFAULT_MAX_COMPRESSED,
                    max_expanded=DEFAULT_MAX_EXPANDED,
                )
            )
            if size > limited.max_compressed:
                raise ErrLimitExceeded()
            tmp = tempfile.NamedTemporaryFile(prefix="agentflow-preview-download-", suffix=".zip", delete=False)
            tmp_name = tmp.name
            try:
                write_download_zip(ctx, src, preview.entry_file, limited, tmp)
                tmp.flush()
                tmp.seek(0)
            except BaseException:
                try:
                    tmp.close()
                except Exception:
                    pass
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass
                raise
            download = PreviewDownload(tmp, tmp_name)
            try:
                await service.repo.mark_preview_accessed(preview.id, service.clock())
            except Exception:
                pass
            return download
        finally:
            close = getattr(src, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass
    except BaseException:
        raise


DownloadEntryName = download_entry_name
CopyDownloadMember = copy_download_member
WriteDownloadZIP = write_download_zip

__all__ = [
    "CopyDownloadMember",
    "DownloadEntryName",
    "PreviewCanceledError",
    "PreviewDownload",
    "WriteDownloadZIP",
    "copy_download_member",
    "download_entry_name",
    "open_download",
    "previewDownload",
    "write_download_zip",
]
