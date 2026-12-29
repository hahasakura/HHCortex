"""Preview bundle store interfaces and helpers."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
from dataclasses import dataclass

from .path import ErrPreviewNotFound


@dataclass
class Object:
    key: str = ""
    sha256: str = ""
    size: int = 0


@dataclass
class Limits:
    max_files: int = 0
    max_compressed: int = 0
    max_expanded: int = 0

    def with_defaults(self, cfg) -> Limits:
        return Limits(
            max_files=self.max_files if self.max_files > 0 else cfg.max_files,
            max_compressed=self.max_compressed if self.max_compressed > 0 else cfg.max_compressed,
            max_expanded=self.max_expanded if self.max_expanded > 0 else cfg.max_expanded,
        )


@dataclass
class Result:
    storage_key: str = ""
    sha256: str = ""
    compressed_size: int = 0
    expanded_size: int = 0
    file_count: int = 0
    entry_file: str = ""


Clock = object  # callable returning datetime


def content_key(sha256_hex: str) -> str:
    return (sha256_hex or "").strip().lower()


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class MemoryBlob(io.BytesIO):
    """bytes.Reader equivalent returned by DBStore.open."""

    def close(self) -> None:  # keep usable after close for in-memory readers
        self.seek(0)


async def _maybe_await(value):
    if asyncio.iscoroutine(value) or hasattr(value, "__await__"):
        return await value
    return value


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
            from .download import PreviewCanceledError

            raise PreviewCanceledError()
        return
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set) and is_set():
        from .download import PreviewCanceledError

        raise PreviewCanceledError()


class DBStore:
    """Keeps tar.zst blobs in the preview blob repository."""

    def __init__(self, repo) -> None:
        self.repo = repo

    async def put(self, key: str, src, size: int, sha256_hex: str, ctx=None) -> None:
        _check_ctx(ctx)
        if not hasattr(src, "read"):
            src = io.BytesIO(src if isinstance(src, bytes) else str(src).encode("utf-8"))
        try:
            if size and size > 0:
                data = src.read(size + 1)
            else:
                data = src.read()
        except Exception as exc:
            from .path import PreviewError

            if isinstance(exc, PreviewError):
                raise
            raise PreviewError(f"read preview blob: {exc}") from exc
        if isinstance(data, str):
            data = data.encode()
        if size and size > 0 and len(data) != size:
            raise ValueError(f"preview object size mismatch: got {len(data)} want {size}")
        got = hashlib.sha256(data).hexdigest()
        if sha256_hex and got.lower() != sha256_hex.lower():
            raise ValueError("preview object sha256 mismatch")
        _check_ctx(ctx)
        await _maybe_await(self.repo.put_preview_blob(content_key(got), data))

    async def open(self, key: str, ctx=None) -> tuple[io.IOBase, Object]:
        _check_ctx(ctx)
        data, size, ok = await _maybe_await(self.repo.preview_blob(content_key(key)))
        _check_ctx(ctx)
        if not ok or data is None:
            raise ErrPreviewNotFound(f"blob {key}")
        return MemoryBlob(data), Object(key=key, sha256=content_key(key), size=size)

    async def delete(self, key: str, ctx=None) -> None:
        _check_ctx(ctx)
        await _maybe_await(self.repo.delete_preview_blob(content_key(key)))


ContentKey = content_key
NewDBStore = DBStore

__all__ = [
    "Clock",
    "ContentKey",
    "DBStore",
    "Limits",
    "MemoryBlob",
    "NewDBStore",
    "Object",
    "Result",
    "content_key",
    "utc_now",
]