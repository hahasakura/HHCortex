"""Attachment thumbnail generation and ETag matching."""

from __future__ import annotations

import io
import threading
from typing import Any

try:  # Pillow is optional at import time; tests may run without image dependencies.
    from PIL import Image, ImageOps
except Exception:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

WORKBENCH_ATTACHMENT_LIMIT = 10 << 20
_THUMBNAIL_MIN_SIZE = 16 << 10
_THUMBNAIL_MAX_OUTPUT = 512 << 10


def thumbnail_image_type(mime: str) -> bool:
    return mime in ("image/png", "image/jpeg", "image/webp")


class _ThumbnailCache:
    def __init__(self, capacity: int = 12) -> None:
        self.mu = threading.Lock()
        self.next = 0
        self.capacity = capacity
        self.entries: list[tuple[int, str, bytes | None]] = [(0, "", None) for _ in range(capacity)]

    def get(self, owner: int, ident: str) -> tuple[bool, bytes | None]:
        for entry_owner, entry_id, data in self.entries:
            if entry_owner == owner and entry_id == ident and ident != "":
                return True, data
        return False, None

    def put(self, owner: int, ident: str, data: bytes | None) -> None:
        self.entries[self.next] = (owner, ident, data)
        self.next = (self.next + 1) % self.capacity


def _load_batch(data: bytes) -> tuple[int, int, str, int]:
    """Return (width, height, format, bit_depth) without fully decoding pixels."""
    if Image is None:
        return 0, 0, "", 8
    stream = io.BytesIO(data)
    with Image.open(stream) as img:
        if img.format not in ("PNG", "JPEG", "WEBP"):
            return 0, 0, "", 8
        fmt = str(img.format).lower()
        width, height = img.size
        bit_depth = 8
        if img.format == "PNG" and len(data) >= 26 and data[:8] == b"\x89PNG\r\n\x1a\n":
            bit_depth = data[24]
        return width, height, fmt, bit_depth


def thumbnail_size_allowed(config: Any) -> bool:
    if isinstance(config, dict):
        width = int(config.get("width", 0) or 0)
        height = int(config.get("height", 0) or 0)
        color_model = str(config.get("color_model", config.get("colorModel", "")) or "")
    elif isinstance(config, (tuple, list)) and len(config) >= 2:
        width = int(config[0] or 0)
        height = int(config[1] or 0)
        color_model = str(config[2]) if len(config) > 2 and config[2] is not None else ""
    else:
        width = int(getattr(config, "width", 0) or 0)
        height = int(getattr(config, "height", 0) or 0)
        color_model = str(getattr(config, "color_model", getattr(config, "colorModel", "")) or "")
    max_pixels = 24_000_000
    if color_model in ("Gray16", "RGBA64", "NRGBA64") or "16" in color_model:
        max_pixels //= 2
    return width > 0 and height > 0 and width <= max_pixels // height


def _read_source(file: Any, size: int) -> bytes | None:
    if isinstance(file, (bytes, bytearray)):
        data = bytes(file)
    elif isinstance(file, str):
        try:
            with open(file, "rb") as handle:
                data = handle.read()
        except OSError:
            return None
    else:
        try:
            pos = file.tell() if hasattr(file, "tell") else None
            if hasattr(file, "seek"):
                file.seek(0)
            data = file.read(size) if hasattr(file, "read") else b""
            if pos is not None and hasattr(file, "seek"):
                file.seek(pos)
        except Exception:
            return None
    if size > 0 and len(data) > size:
        data = data[:size]
    return data


def make_attachment_thumbnail(file: Any, size: int) -> bytes | None:
    if size <= _THUMBNAIL_MIN_SIZE or size > WORKBENCH_ATTACHMENT_LIMIT:
        return None
    raw = _read_source(file, size)
    if raw is None or len(raw) != size:
        return None
    if Image is None:
        return None
    try:
        width, height, fmt, bit_depth = _load_batch(raw)
    except Exception:
        return None
    if width <= 0 or height <= 0:
        return None
    color_model = "Gray16" if bit_depth == 16 else ""
    if not thumbnail_size_allowed({"width": width, "height": height, "color_model": color_model}):
        return None
    if fmt not in ("png", "jpeg", "webp"):
        return None
    try:
        with Image.open(io.BytesIO(raw)) as source:
            original = ImageOps.exif_transpose(source)
            original.load()
            thumb = _fit_thumbnail(original)
            opaque = _is_opaque(thumb)
            out = io.BytesIO()
            if opaque:
                thumb.convert("RGB").save(out, format="JPEG", quality=78)
            else:
                thumb.save(out, format="PNG")
            data = out.getvalue()
    except Exception:
        return None
    if len(data) >= size or len(data) > _THUMBNAIL_MAX_OUTPUT:
        return None
    return data


def _fit_thumbnail(image: Any) -> Any:
    width, height = image.size
    if width <= 680 and height <= 960:
        return image.copy()
    return ImageOps.contain(image, (680, 960), method=Image.Resampling.BOX)


def _is_opaque(image: Any) -> bool:
    if image.mode in ("RGB", "L", "1", "P"):
        if image.mode == "P" and "transparency" in image.info:
            converted = image.convert("RGBA")
            extrema = converted.getchannel("A").getextrema()
            return bool(extrema and extrema[0] == 255)
        return True
    if image.mode in ("RGBA", "LA", "PA"):
        alpha = image.getchannel("A")
        extrema = alpha.getextrema()
        return bool(extrema and extrema[0] == 255)
    return True


def attachment_etag_matches(headers: Any, tag: str) -> bool:
    if headers is None:
        return False
    if isinstance(headers, str):
        header_values = [headers]
    elif isinstance(headers, dict):
        value = headers.get("if-none-match", headers.get("If-None-Match", ""))
        header_values = [value] if isinstance(value, str) else [str(v) for v in (value or [])]
    else:
        header_values = [str(value) for value in headers]
    for header in header_values:
        for candidate in str(header).split(","):
            candidate = candidate.strip()
            candidate = candidate.removeprefix("W/")
            if candidate == tag:
                return True
    return False


class AssistantAttachmentThumbnailMixin:
    """Attachment thumbnail helpers attached to AssistantHandlers."""

    def _thumbnail_cache(self) -> list[_ThumbnailCache]:
        caches = getattr(self, "_attachment_thumbnail_caches", None)
        if caches is None:
            caches = [_ThumbnailCache(), _ThumbnailCache()]
            try:
                self._attachment_thumbnail_caches = caches
            except Exception:
                pass
        return caches[caches_len_guard(caches)]

    def attachment_thumbnail(self, owner: int, ident: str, file: Any, size: int) -> bytes | None:
        if not ident:
            return None
        shard = ord(ident[0]) % 2
        caches = getattr(self, "_attachment_thumbnail_caches", None)
        if caches is None:
            caches = [_ThumbnailCache(), _ThumbnailCache()]
            try:
                self._attachment_thumbnail_caches = caches
            except Exception:
                pass
        cache = caches[shard]
        with cache.mu:
            found, cached = cache.get(owner, ident)
            if found:
                return cached
            data = make_attachment_thumbnail(file, size)
            cache.put(owner, ident, data)
            return data


def caches_len_guard(caches: list[_ThumbnailCache]) -> int:
    return 0 if len(caches) >= 2 else 0


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "WORKBENCH_ATTACHMENT_LIMIT",
    "AssistantAttachmentThumbnailMixin",
    "attachment_etag_matches",
    "make_attachment_thumbnail",
    "register_routes",
    "thumbnail_image_type",
    "thumbnail_size_allowed",
]