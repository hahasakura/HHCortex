from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import os
import tempfile
import threading

from hhcortex.domain.models import Artifact, NodeRun, Run

MAX_HUMAN_CONTEXT_BYTES = 8000

_artifact_seq = itertools.count(0)
_artifact_seq_lock = threading.Lock()


def compose_human_feedback(reason: str, context: str) -> str:
    reason = (reason or "").strip()
    context = (context or "").strip()
    if context and reason.endswith("\n\n人工补充上下文：\n" + context):
        return reason
    if context and len(context.encode("utf-8")) > MAX_HUMAN_CONTEXT_BYTES:
        context = _truncate_utf8(context, MAX_HUMAN_CONTEXT_BYTES)
    if context == "":
        return reason
    if reason == "":
        return "人工补充上下文：\n" + context
    return reason + "\n\n人工补充上下文：\n" + context


def _truncate_utf8(value: str, limit: int) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    return raw[:limit].decode("utf-8", errors="ignore")


def _next_artifact_id(now: dt.datetime) -> str:
    with _artifact_seq_lock:
        seq = next(_artifact_seq)
    unix_nano = int(now.timestamp() * 1_000_000_000)
    return f"artifact-{unix_nano}-{seq}"


def _new_artifact(
    run_id: str,
    node_id: str,
    attempt: int,
    name: str,
    path: str,
    media_type: str,
    content: bytes | None,
) -> Artifact:
    now = dt.datetime.now(dt.UTC)
    art = Artifact(
        id=_next_artifact_id(now),
        run_id=run_id,
        node_id=node_id,
        attempt=attempt,
        name=name,
        path=path,
        media_type=media_type,
        created_at=now,
    )
    _set_artifact_body(art, content or b"")
    return art


def _set_artifact_body(art: Artifact, content: bytes | str) -> None:
    if isinstance(content, str):
        raw = content.encode("utf-8")
        text = content
    else:
        raw = bytes(content)
        text = raw.decode("utf-8", errors="replace")
    art.size = len(raw)
    art.sha256 = hashlib.sha256(raw).hexdigest()
    art.content = text


def _append_artifact(
    run: Run,
    node_id: str,
    attempt: int,
    name: str,
    path: str,
    media_type: str,
    content: bytes | None,
) -> None:
    run.artifacts = list(run.artifacts or [])
    run.artifacts.append(_new_artifact(run.id, node_id, attempt, name, path, media_type, content))


def record_human_context(r: Run, node_id: str, reason: str, context: str) -> str:
    note = compose_human_feedback(reason, context)
    ctx = (context or "").strip()
    if ctx == "":
        return note
    if len(ctx.encode("utf-8")) > MAX_HUMAN_CONTEXT_BYTES:
        ctx = _truncate_utf8(ctx, MAX_HUMAN_CONTEXT_BYTES)
    prev = (r.human_context or "").strip()
    if prev != "" and prev != ctx:
        r.human_context = prev + "\n\n---\n" + ctx
    else:
        r.human_context = ctx
    attempt = 0
    nr: NodeRun | None = (r.nodes or {}).get(node_id)
    if nr is not None:
        attempt = nr.attempt
    body = ("# 人工补充上下文\n\n" + ctx + "\n").encode("utf-8")
    _append_artifact(r, node_id, attempt, "human-context", "human-context.md", "text/markdown", body)
    return note


def write_human_context_file(workspace: str, note: str) -> None:
    note = (note or "").strip()
    if note == "" or (workspace or "").strip() == "":
        return
    target = os.path.join(workspace, "human-context.md")
    content = ("# 人工补充上下文\n\n" + note + "\n").encode("utf-8")
    try:
        with open(target, "rb") as fh:
            existing = fh.read()
        if existing == content:
            return
    except OSError:
        pass
    fd, temp_path = tempfile.mkstemp(prefix=".human-context-", suffix=".md", dir=workspace)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(temp_path, 0o644)
        except OSError:
            pass
        os.replace(temp_path, target)
    except BaseException:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def safe_path_segment(value: str) -> str:
    chars = [ch for ch in (value or "") if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "-_"]
    if not chars:
        return "artifact"
    return "".join(chars)


def extension_for(media_type: str) -> str:
    base = (media_type or "").split(";")[0].strip().lower()
    if base in ("", "text/markdown"):
        return ".md"
    if base == "application/json":
        return ".json"
    if base == "text/html":
        return ".html"
    if base == "image/svg+xml":
        return ".svg"
    return ".txt"


class HumanContextMixin:
    """Engine methods for human-context handling."""


__all__ = [
    "MAX_HUMAN_CONTEXT_BYTES",
    "HumanContextMixin",
    "compose_human_feedback",
    "extension_for",
    "record_human_context",
    "safe_path_segment",
    "write_human_context_file",
]