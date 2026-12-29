"""Binary artifact serving with root-constrained open and sha256 metadata."""

from __future__ import annotations

import hashlib
from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response

from . import gin_helpers as gh


def _open_in_root(path: str) -> tuple[bytes, float, int] | None:
    """Read a regular non-empty file without allowing the final component to escape its parent."""
    try:
        target = Path(path)
        parent = target.parent.resolve(strict=True)
        candidate = parent / target.name
        resolved = candidate.resolve(strict=True)
        if resolved.parent != parent:
            return None
        if not resolved.is_file():
            return None
        size = resolved.stat().st_size
        if size <= 0:
            return None
        data = resolved.read_bytes()
        mtime = resolved.stat().st_mtime
        return data, mtime, size
    except (OSError, ValueError):
        return None


def serve_binary_artifact(path: str, name: str, request: Request | None = None) -> Response:
    opened = _open_in_root(path)
    if opened is None:
        return gh.json_response({"error": "binary is not available"}, 404)
    data, _mtime, _size = opened
    metadata = request.query_params.get("metadata", "") if request is not None else ""
    if metadata == "1":
        digest = hashlib.sha256(data).hexdigest()
        return gh.json_response({"sha256": digest}, 200)
    return Response(
        content=data,
        status_code=200,
        headers={
            "content-type": "application/octet-stream",
            "content-disposition": f"attachment; filename={gh.go_quote(name)}",
        },
    )


def serve_binary_artifact_response(path: str, name: str, request: Request | None = None) -> Response:
    return serve_binary_artifact(path, name, request)


__all__ = ["serve_binary_artifact", "serve_binary_artifact_response"]