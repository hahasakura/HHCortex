"""SSO avatar URLs and the in-memory photo cache."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from urllib.parse import quote

DEFAULT_PHOTO_CACHE_TTL = 3600.0
DEFAULT_PHOTO_CACHE_SIZE = 1000


class AuthError(Exception):
    """Base class for auth client errors."""


class PhotoNotFoundError(AuthError):
    """ErrPhotoNotFound: the SSO photo service has no photo for the employee."""

    def __init__(self, message: str = "photo not found") -> None:
        super().__init__(message)


class InvalidUsernameError(AuthError):
    """ErrInvalidUsername: the employee login is empty or unsafe."""

    def __init__(self, message: str = "invalid username") -> None:
        super().__init__(message)


class CredentialsNotConfiguredError(AuthError):
    """ErrCredentialsNotConfigured: PaaSID / AppToken / host are not configured."""

    def __init__(self, message: str = "sso credentials not configured") -> None:
        super().__init__(message)


class PhotoRequestError(AuthError):
    """A photo HTTP request could not be built, sent or understood."""


# Legacy sentinel names kept for callers that prefer error constants.
ErrPhotoNotFound = PhotoNotFoundError()
ErrInvalidUsername = InvalidUsernameError()
ErrCredentialsNotConfigured = CredentialsNotConfiguredError()


def normalize_photo_spec(spec: int) -> int:
    """Normalize any size to one of the four SSO specs: 48, 100, 150, 500."""
    if spec <= 0:
        return 100
    if spec <= 74:
        return 48
    if spec <= 125:
        return 100
    if spec <= 300:
        return 150
    return 500


def sanitize_username(raw: str) -> str:
    """Validate an employee login, dropping image extensions and path tricks."""
    name = (raw or "").strip()
    if not name:
        raise InvalidUsernameError()
    lower = name.lower()
    for ext in (".png", ".jpg", ".jpeg"):
        if lower.endswith(ext):
            name = name[: len(name) - len(ext)]
            break
    name = name.strip()
    if not name or ".." in name or "/" in name or "\\" in name:
        raise InvalidUsernameError()
    for ch in name:
        if not (ch.isascii() and (ch.isalnum() or ch in "_-.")):
            raise InvalidUsernameError()
    return name


def avatar_url(username: str, spec: int) -> str:
    """Relative API path for the system avatar of an employee login."""
    try:
        clean = sanitize_username(username)
    except InvalidUsernameError:
        return ""
    return f"/api/auth/photo/{normalize_photo_spec(spec)}/{quote(clean, safe='')}.png"


@dataclass
class PhotoCacheEntry:
    data: bytes
    content_type: str
    expire_at: float


class PhotoCache:
    """Bounded TTL cache for avatar bytes; a missing cache behaves as an empty cache."""

    def __init__(self, ttl: float = DEFAULT_PHOTO_CACHE_TTL, max_size: int = DEFAULT_PHOTO_CACHE_SIZE) -> None:
        if ttl <= 0:
            ttl = DEFAULT_PHOTO_CACHE_TTL
        if max_size <= 0:
            max_size = DEFAULT_PHOTO_CACHE_SIZE
        self.ttl = ttl
        self.max_size = max_size
        self._entries: dict[str, PhotoCacheEntry] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> tuple[bytes, str, bool]:
        if self is None:
            return b"", "", False
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or time.time() > entry.expire_at:
                return b"", "", False
            return entry.data, entry.content_type, True

    def set(self, key: str, data: bytes, content_type: str) -> None:
        if self is None:
            return
        with self._lock:
            # Simple capacity cleanup: drop expired keys first, then half.
            if len(self._entries) >= self.max_size:
                now = time.time()
                for k in [k for k, v in self._entries.items() if now > v.expire_at]:
                    self._entries.pop(k, None)
                if len(self._entries) >= self.max_size:
                    remove = max(1, self.max_size // 2)
                    for k in list(self._entries)[:remove]:
                        self._entries.pop(k, None)
            self._entries[key] = PhotoCacheEntry(data, content_type, time.time() + self.ttl)

    def clear(self) -> None:
        if self is None:
            return
        with self._lock:
            self._entries = {}

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def new_photo_cache(ttl: float = DEFAULT_PHOTO_CACHE_TTL, max_size: int = DEFAULT_PHOTO_CACHE_SIZE) -> PhotoCache:
    return PhotoCache(ttl, max_size)