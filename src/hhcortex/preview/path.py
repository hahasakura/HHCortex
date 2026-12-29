"""Preview path safety, limits and shared error definitions."""

from __future__ import annotations

import posixpath
import re


class PreviewError(Exception):
    """Base error with a stable default message."""

    default_message = ""

    def __init__(self, detail: str = "") -> None:
        if detail:
            message = f"{self.default_message}: {detail}" if self.default_message else detail
        else:
            message = self.default_message
        super().__init__(message)

    def matches(self, other: BaseException) -> bool:
        return isinstance(other, type(self)) or isinstance(self, type(other))


class ErrUnsafePath(PreviewError):
    default_message = "preview path is outside the run workspace"


class ErrUnsupportedEntry(PreviewError):
    default_message = "preview archive rejected a non-regular file"


class ErrMissingIndex(PreviewError):
    default_message = "preview source is missing the entry file"


class ErrLimitExceeded(PreviewError):
    default_message = "preview archive exceeded size or file limits"


class ErrInvalidKind(PreviewError):
    default_message = "preview kind is not supported"


class ErrPreviewBusy(PreviewError):
    default_message = "preview archive already in progress"


class ErrPreviewGone(PreviewError):
    default_message = "preview is no longer archiving"


class ErrPreviewNotFound(PreviewError):
    default_message = "preview not found"


class ErrPreviewNotReady(PreviewError):
    default_message = "preview is not ready for download"


class ErrPreviewExpired(PreviewError):
    default_message = "preview has expired or been deleted"


class ErrPreviewSiteNotFound(PreviewError):
    default_message = "preview site not found"


class ErrNoFrontendRepositories(PreviewError):
    default_message = "绑定的仓库中没有可构建的前端工程"


HTTPPathPrefix = "/preview/"
TOKEN_HEX_LEN = 32

_HEX_LOWER = frozenset("0123456789abcdef")


def preview_base_path(token: str) -> str:
    return HTTPPathPrefix.rstrip("/") + "/" + token


def valid_session_token(token: str) -> bool:
    return len(token) == TOKEN_HEX_LEN and all(ch in _HEX_LOWER for ch in token)


def parse_preview_path(raw: str) -> tuple[str, str, bool]:
    cleaned = posixpath.normpath("/" + (raw or "").strip().lstrip("/"))
    prefix = HTTPPathPrefix.rstrip("/") + "/"
    if not cleaned.startswith(prefix):
        return "", "", False
    rest = cleaned[len(prefix) :]
    token, _, remainder = rest.partition("/")
    if not valid_session_token(token):
        return "", "", False
    return token, remainder, True


_ENCODED_TRAVERSAL_RE = re.compile(r"%2e|%2f|%5c", re.IGNORECASE)


def sanitize_rel_path(raw: str) -> str:
    value = (raw or "").strip()
    if value == "":
        raise ErrUnsafePath("empty path")
    if "\x00" in value:
        raise ErrUnsafePath("invalid encoding")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ErrUnsafePath("invalid encoding") from None
    if "\\" in value:
        raise ErrUnsafePath("backslash is not allowed")
    if _ENCODED_TRAVERSAL_RE.search(value):
        raise ErrUnsafePath("encoded path traversal")
    if value.startswith("/") or posixpath.isabs(value):
        raise ErrUnsafePath("absolute path")
    for part in value.split("/"):
        if part == "..":
            raise ErrUnsafePath(raw)
    clean = posixpath.normpath(value)
    if clean in (".", "..") or clean.startswith("../"):
        raise ErrUnsafePath(raw)
    for part in clean.split("/"):
        if part in ("", ".", ".."):
            raise ErrUnsafePath(raw)
    return clean


def sanitize_archive_member(name: str) -> str:
    value = (name or "").replace("\\", "/").strip()
    value = value.removeprefix("./")
    if value == "" or value.endswith("/"):
        raise ErrUnsafePath("empty member")
    if "\x00" in value:
        raise ErrUnsafePath("NUL in member")
    if value.startswith("/") or posixpath.isabs(value):
        raise ErrUnsafePath("absolute member")
    clean = posixpath.normpath(value)
    if clean in (".", "..") or clean.startswith("../"):
        raise ErrUnsafePath(value)
    return clean


PreviewBasePath = preview_base_path
ParsePreviewPath = parse_preview_path
SanitizeRelPath = sanitize_rel_path
SanitizeArchiveMember = sanitize_archive_member

__all__ = [
    "TOKEN_HEX_LEN",
    "ErrInvalidKind",
    "ErrLimitExceeded",
    "ErrMissingIndex",
    "ErrNoFrontendRepositories",
    "ErrPreviewBusy",
    "ErrPreviewExpired",
    "ErrPreviewGone",
    "ErrPreviewNotFound",
    "ErrPreviewNotReady",
    "ErrPreviewSiteNotFound",
    "ErrUnsafePath",
    "ErrUnsupportedEntry",
    "HTTPPathPrefix",
    "ParsePreviewPath",
    "PreviewBasePath",
    "PreviewError",
    "SanitizeArchiveMember",
    "SanitizeRelPath",
    "parse_preview_path",
    "preview_base_path",
    "sanitize_archive_member",
    "sanitize_rel_path",
    "valid_session_token",
]