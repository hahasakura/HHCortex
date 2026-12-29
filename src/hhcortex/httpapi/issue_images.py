"""Issue image upload and read helpers."""

from __future__ import annotations

import base64
import json
import os
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh
from .business_permissions import repo_call

ISSUE_IMAGE_LIMIT = 10 << 20
ISSUE_IMAGE_TOTAL_LIMIT = 20 << 20
ISSUE_IMAGE_COUNT_LIMIT = 8
ISSUE_ATTACHMENT_TOTAL_LIMIT = 30 << 20


def rand_text() -> str:
    """Generate 26 base32 characters from cryptographic randomness."""
    return base64.b32encode(os.urandom(16)).decode("ascii").rstrip("=")


class IssueWriteRequest:
    """Embedded issue-write request payload."""

    def __init__(self) -> None:
        self.issue: Any = None
        self.sync_target: str = ""
        self.tapd_id: str | None = None
        self.base_branch: str | None = None
        self.execution_runner_id: str | None = None
        self.parent_id: str | None = None
        self.depends_on: list[str] | None = None
        self.auto_dispatch: bool | None = None

    @classmethod
    def from_wire(cls, data: Any) -> IssueWriteRequest:
        from hhcortex.domain.models import Issue

        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("json: cannot unmarshal request")
        req = cls()
        req.issue = Issue.from_wire(data)
        req.sync_target = str(data.get("syncTarget") or "")
        if data.get("tapdId") is not None:
            req.tapd_id = str(data.get("tapdId"))
        if data.get("baseBranch") is not None:
            req.base_branch = str(data.get("baseBranch"))
        if data.get("executionRunnerId") is not None:
            req.execution_runner_id = str(data.get("executionRunnerId"))
        if data.get("parentId") is not None:
            req.parent_id = str(data.get("parentId"))
        if data.get("dependsOn") is not None:
            raw = data.get("dependsOn")
            if not isinstance(raw, list):
                raise ValueError("json: cannot unmarshal dependsOn")
            req.depends_on = [str(item) for item in raw]
        if data.get("autoDispatch") is not None:
            req.auto_dispatch = bool(data.get("autoDispatch"))
        return req


def detect_content_type(data: bytes) -> str:
    """Detect common image content types from the leading bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"PK\x03\x04"):
        return "application/zip"
    if data.startswith(b"\x1f\x8b\x08"):
        return "application/x-gzip"
    sample = data[:512].lstrip(b" \t\n\f\r")
    if sample.startswith(b"\xef\xbb\xbf"):
        sample = sample[3:]
    lower = sample.lower()
    html_prefixes = (
        b"<!doctype html",
        b"<html",
        b"<head",
        b"<script",
        b"<iframe",
        b"<h1",
        b"<div",
        b"<font",
        b"<table",
        b"<a ",
        b"<style",
        b"<title",
        b"<b>",
        b"<body",
        b"<br",
        b"<p>",
        b"<!--",
    )
    for prefix in html_prefixes:
        if lower.startswith(prefix):
            return "text/html; charset=utf-8"
    if sample == b"":
        return "text/plain; charset=utf-8"
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return "application/octet-stream"
    if any(b < 0x20 and b not in (9, 10, 12, 13) for b in sample):
        return "application/octet-stream"
    return "text/plain; charset=utf-8"


def _media_type_of(request: Request) -> str:
    raw = request.headers.get("content-type", "") or ""
    return raw.split(";", 1)[0].strip().lower()


async def _read_limited_body(request: Request, limit: int) -> bytes:
    cached = request.scope.get("hhcortex_body") if hasattr(request, "scope") else None
    if cached is None:
        cached = getattr(request, "_body", None)
    if cached is not None:
        if len(cached) > limit:
            raise gh.HTTPError(413, "too large")
        return bytes(cached)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            raise gh.HTTPError(413, "too large")
        chunks.append(chunk)
    raw = b"".join(chunks)
    request._body = raw  # type: ignore[attr-defined]
    try:
        request.scope["hhcortex_body"] = raw
    except Exception:
        pass
    return raw


async def _parse_multipart(request: Request, limit: int) -> Any:
    upload_limit = limit
    try:
        raw = await _read_limited_body(request, upload_limit)
    except gh.HTTPError as exc:
        if exc.status == 413:
            raise gh.HTTPError(
                413,
                f"本次上传的内容过大：需求附件合计最多 {ISSUE_ATTACHMENT_TOTAL_LIMIT >> 20} MB，"
                f"图片合计最多 {ISSUE_IMAGE_TOTAL_LIMIT >> 20} MB",
            ) from None
        raise
    request._body = raw  # type: ignore[attr-defined]
    try:
        form = await request.form(max_files=100000, max_fields=100000, max_part_size=1 << 20)
    except Exception as exc:
        message = str(exc)
        if "maximum size" in message or "maximum" in message and "files" in message:
            raise gh.HTTPError(
                413,
                f"本次上传的内容过大：需求附件合计最多 {ISSUE_ATTACHMENT_TOTAL_LIMIT >> 20} MB，"
                f"图片合计最多 {ISSUE_IMAGE_TOTAL_LIMIT >> 20} MB",
            ) from None
        raise gh.HTTPError(400, "无法读取需求和附件") from None
    return form


async def decode_issue_write(request: Request) -> tuple[IssueWriteRequest, list[Any], list[Any]]:
    """Decode a JSON or multipart issue write request; raises HTTPError."""
    if request.method != "POST" or _media_type_of(request) != "multipart/form-data":
        req = await gh.decode(request, IssueWriteRequest)
        return req, [], []
    limit = ISSUE_ATTACHMENT_TOTAL_LIMIT + ISSUE_IMAGE_TOTAL_LIMIT + (2 << 20) + (128 << 10)
    form = await _parse_multipart(request, limit)
    fields = form.getlist("issue")
    if len(fields) != 1:
        raise gh.HTTPError(400, "无法读取需求内容")
    raw_issue = fields[0]
    if isinstance(raw_issue, str):
        raw_bytes = raw_issue.encode("utf-8")
    else:
        raw_bytes = bytes(raw_issue)
    if len(raw_bytes) > (2 << 20):
        raise gh.HTTPError(400, "无法读取需求内容")
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
        req = IssueWriteRequest.from_wire(data)
    except Exception:
        raise gh.HTTPError(400, "无法读取需求内容") from None
    images = [item for item in form.getlist("images") if not isinstance(item, str)]
    attachments = [item for item in form.getlist("attachments") if not isinstance(item, str)]
    return req, images, attachments


async def _upload_size(upload: Any) -> int | None:
    size = getattr(upload, "size", None)
    if isinstance(size, int):
        return size
    return None


async def _read_upload(upload: Any, limit: int | None = None) -> bytes:
    if limit is not None:
        data = await upload.read(limit)
    else:
        data = await upload.read()
    return bytes(data or b"")


async def read_issue_images(files: list[Any]) -> list[Any]:
    from hhcortex.repo.issues import IssueImage

    if len(files) > ISSUE_IMAGE_COUNT_LIMIT:
        raise gh.HTTPError(400, "每条需求最多添加 8 张图片")
    images: list[Any] = []
    total = 0
    for upload in files:
        size = await _upload_size(upload)
        if size is None:
            # Fall back to reading once; limit is enforced below.
            data = await _read_upload(upload, ISSUE_IMAGE_LIMIT + 1)
            size = len(data)
            preloaded: bytes | None = data
        else:
            preloaded = None
        if size > ISSUE_IMAGE_LIMIT:
            raise gh.HTTPError(413, f"单张图片最多 {ISSUE_IMAGE_LIMIT >> 20} MB")
        total += size
        if total > ISSUE_IMAGE_TOTAL_LIMIT:
            raise gh.HTTPError(413, f"需求图片合计最多 {ISSUE_IMAGE_TOTAL_LIMIT >> 20} MB")
        try:
            if preloaded is not None:
                data = preloaded
                if len(data) > ISSUE_IMAGE_LIMIT:
                    raise gh.HTTPError(400, "无法读取需求图片")
            else:
                data = await _read_upload(upload, ISSUE_IMAGE_LIMIT + 1)
        except gh.HTTPError:
            raise
        except Exception:
            raise gh.HTTPError(400, "无法读取需求图片") from None
        if len(data) > ISSUE_IMAGE_LIMIT:
            raise gh.HTTPError(400, "无法读取需求图片")
        media_type = detect_content_type(data)
        if media_type not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
            raise gh.HTTPError(400, "图片格式须为 PNG、JPEG、WebP 或 GIF")
        filename = str(getattr(upload, "filename", "") or "").strip()
        name = filename[:255]
        images.append(
            IssueImage(id=rand_text(), name=name, media_type=media_type, data=data)
        )
    return images


async def issue_image_response(handler: Any, issue: Any, image_id: str) -> Response:
    try:
        image = await repo_call(
            handler,
            "issues",
            ("issue_image", "IssueImage"),
            getattr(issue, "id", ""),
            image_id,
            default=None,
        )
    except Exception as exc:
        if type(exc).__name__ in ("IssueImageNotFoundError", "LookupError"):
            return gh.json_response({"error": "未找到需求图片"}, 404)
        return gh.respond(exc)
    if image is None:
        return gh.json_response({"error": "未找到需求图片"}, 404)
    media_type = str(getattr(image, "media_type", "") or "")
    data = bytes(getattr(image, "data", b"") or b"")
    headers = {
        "content-type": media_type,
        "cache-control": "private, no-store",
        "x-content-type-options": "nosniff",
    }
    return Response(content=data, status_code=200, headers=headers)


__all__ = [
    "ISSUE_ATTACHMENT_TOTAL_LIMIT",
    "ISSUE_IMAGE_COUNT_LIMIT",
    "ISSUE_IMAGE_LIMIT",
    "ISSUE_IMAGE_TOTAL_LIMIT",
    "IssueWriteRequest",
    "decode_issue_write",
    "detect_content_type",
    "issue_image_response",
    "rand_text",
    "read_issue_images",
]