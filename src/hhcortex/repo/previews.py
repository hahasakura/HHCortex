"""Run previews and preview sessions."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import secrets
from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hhcortex.domain import constants, models
from hhcortex.domain import preview as preview_rules

from ._db import insert_ignore, time_ptr, upsert, utc_now
from ._rows import row_bool, row_get, row_int, row_str, row_time

PREVIEW_COLUMNS = (
    "id, run_id, project_id, kind, status, source_path, storage_key, "
    "content_sha256, compressed_size, expanded_size, file_count, entry_file, "
    "spa_fallback, backend_url, site_backends, owner_runner_id, screenshot_key, "
    "error_text, upload_token_hash, upload_max_bytes, upload_expires_at, "
    "archive_lease_until, last_accessed_at, expires_at, created_at, updated_at"
)

SESSION_COLUMNS = (
    "id, preview_id, token_hash, backend_url, expires_at, created_at, "
    "last_accessed_at, revoked_at"
)


class PreviewNotFoundError(LookupError):
    """The run has no preview row."""

    def __init__(self, run_id: str) -> None:
        super().__init__(f"preview for run {run_id} not found")
        self.run_id = run_id


def preview_not_found(run_id: str) -> PreviewNotFoundError:
    return PreviewNotFoundError(run_id)


def _ptr(value: dt.datetime | None) -> str | None:
    """Store zero time as NULL."""
    if value is None or value.year <= 1:
        return None
    return time_ptr(value)


def _decode_site_backends(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode() if raw else ""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): str(value) for key, value in parsed.items()}


def preview_from_row(row: Mapping[str, Any]) -> models.RunPreview:
    return models.RunPreview(
        id=row_str(row, "id"),
        run_id=row_str(row, "run_id"),
        project_id=row_str(row, "project_id"),
        kind=row_str(row, "kind"),
        status=row_str(row, "status"),
        source_path=row_str(row, "source_path"),
        storage_key=row_str(row, "storage_key"),
        content_sha256=row_str(row, "content_sha256"),
        compressed_size=row_int(row, "compressed_size"),
        expanded_size=row_int(row, "expanded_size"),
        file_count=row_int(row, "file_count"),
        entry_file=row_str(row, "entry_file"),
        spa_fallback=row_bool(row, "spa_fallback"),
        backend_url=row_str(row, "backend_url"),
        site_backends=_decode_site_backends(row_get(row, "site_backends")),
        owner_runner_id=row_str(row, "owner_runner_id"),
        screenshot_key=row_str(row, "screenshot_key"),
        error_text=row_str(row, "error_text"),
        upload_token_hash=row_str(row, "upload_token_hash"),
        upload_max_bytes=row_int(row, "upload_max_bytes"),
        upload_expires_at=row_time(row, "upload_expires_at"),
        archive_lease_until=row_time(row, "archive_lease_until"),
        last_accessed_at=row_time(row, "last_accessed_at"),
        expires_at=row_time(row, "expires_at"),
        created_at=row_time(row, "created_at"),
        updated_at=row_time(row, "updated_at"),
    )


def preview_row_values(p: models.RunPreview) -> dict[str, Any]:
    """Columns written by archive and lifecycle paths.

    Site backends are written only by ``update_preview_site_backend``: those
    writers may work from a snapshot taken before a site edit.
    """
    return {
        "id": p.id,
        "run_id": p.run_id,
        "project_id": p.project_id,
        "kind": p.kind,
        "status": p.status,
        "source_path": p.source_path,
        "storage_key": p.storage_key,
        "content_sha256": p.content_sha256,
        "compressed_size": p.compressed_size,
        "expanded_size": p.expanded_size,
        "file_count": p.file_count,
        "entry_file": p.entry_file,
        "spa_fallback": p.spa_fallback,
        "backend_url": p.backend_url,
        "owner_runner_id": p.owner_runner_id,
        "screenshot_key": p.screenshot_key,
        "error_text": p.error_text,
        "upload_token_hash": p.upload_token_hash,
        "upload_max_bytes": p.upload_max_bytes,
        "upload_expires_at": _ptr(p.upload_expires_at),
        "archive_lease_until": _ptr(p.archive_lease_until),
        "last_accessed_at": _ptr(p.last_accessed_at),
        "expires_at": _ptr(p.expires_at),
        "created_at": _ptr(p.created_at),
        "updated_at": _ptr(p.updated_at),
    }


def session_from_row(row: Mapping[str, Any]) -> models.PreviewSession:
    return models.PreviewSession(
        id=row_str(row, "id"),
        preview_id=row_str(row, "preview_id"),
        token_hash=row_str(row, "token_hash"),
        backend_url=row_str(row, "backend_url"),
        expires_at=row_time(row, "expires_at"),
        created_at=row_time(row, "created_at"),
        last_accessed_at=row_time(row, "last_accessed_at"),
        revoked_at=row_time(row, "revoked_at"),
    )


def new_preview_id(run_id: str) -> str:
    """Generate a new preview id."""
    return preview_rules.preview_id(run_id)


class PreviewsRepo:
    """Preview archives, their sessions and the content-addressed blobs."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        # SQLite has no row locks; tests in one process must still keep
        # concurrent site overrides instead of losing one to a stale read.
        self._site_backend_lock = asyncio.Lock()

    def _is_mysql(self) -> bool:
        return self.engine.dialect.name == "mysql"

    def _lock(self) -> str:
        return " FOR UPDATE" if self._is_mysql() else ""

    async def put_preview(self, preview: models.RunPreview) -> None:
        if preview.id.strip() == "":
            preview.id = new_preview_id(preview.run_id)
        now = utc_now()
        if preview.created_at is None or preview.created_at.year <= 1:
            preview.created_at = now
        preview.updated_at = now
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "run_previews",
                preview_row_values(preview),
                is_mysql=self._is_mysql(),
            )

    async def claim_preview_archive(
        self, preview_id: str, now: dt.datetime, until: dt.datetime
    ) -> tuple[models.RunPreview, bool]:
        """Take the local/reconcile archive lease; one live lease at a time."""
        preview_id = (preview_id or "").strip()
        if preview_id == "":
            return models.RunPreview(), False
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE run_previews SET status = :archiving, error_text = '', "
                    "archive_lease_until = :until, updated_at = :now "
                    "WHERE id = :id AND (status = :pending OR (status = :archiving "
                    "AND (archive_lease_until IS NULL OR archive_lease_until <= :now)))"
                ),
                {
                    "archiving": constants.PreviewArchiving,
                    "pending": constants.PreviewPending,
                    "until": time_ptr(until),
                    "now": time_ptr(now),
                    "id": preview_id,
                },
            )
            if (result.rowcount or 0) != 1:
                return models.RunPreview(), False
        preview = await self.preview(preview_id)
        return (preview, True) if preview is not None else (models.RunPreview(), False)

    async def mark_preview_ready_if_archiving(
        self, preview: models.RunPreview
    ) -> bool:
        """Write the ready payload only from archiving."""
        preview.status = constants.PreviewReady
        preview.updated_at = utc_now()
        preview.archive_lease_until = None
        preview.error_text = ""
        preview.upload_token_hash = ""
        values = preview_row_values(preview)
        for column in ("id", "run_id", "created_at"):
            values.pop(column, None)
        assignments = ", ".join(f"{name} = :{name}" for name in sorted(values))
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    f"UPDATE run_previews SET {assignments} "
                    "WHERE id = :preview_id AND status = :archiving"
                ),
                {**values, "preview_id": preview.id, "archiving": constants.PreviewArchiving},
            )
            return (result.rowcount or 0) == 1

    async def fail_preview_if_open(
        self, preview_id: str, error_text: str, now: dt.datetime
    ) -> bool:
        """Record a failure only while the preview is still open."""
        preview_id = (preview_id or "").strip()
        if preview_id == "":
            return False
        async with self.engine.begin() as conn:
            result = await conn.execute(
                text(
                    "UPDATE run_previews SET status = :failed, error_text = :error, "
                    "upload_token_hash = '', archive_lease_until = NULL, "
                    "updated_at = :now WHERE id = :id "
                    "AND status IN (:pending, :archiving)"
                ),
                {
                    "failed": constants.PreviewFailed,
                    "pending": constants.PreviewPending,
                    "archiving": constants.PreviewArchiving,
                    "error": error_text,
                    "now": time_ptr(now),
                    "id": preview_id,
                },
            )
            return (result.rowcount or 0) == 1

    async def preview(self, preview_id: str) -> models.RunPreview | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {PREVIEW_COLUMNS} FROM run_previews WHERE id = :id"
                    ),
                    {"id": preview_id},
                )
            ).mappings().first()
        return None if row is None else preview_from_row(row)

    async def preview_by_run(self, run_id: str) -> models.RunPreview | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {PREVIEW_COLUMNS} FROM run_previews "
                        "WHERE run_id = :id"
                    ),
                    {"id": run_id},
                )
            ).mappings().first()
        return None if row is None else preview_from_row(row)

    async def previews_by_status(self, status: str) -> list[models.RunPreview] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {PREVIEW_COLUMNS} FROM run_previews "
                            "WHERE status = :status"
                        ),
                        {"status": status},
                    )
                ).mappings()
                return [preview_from_row(row) for row in rows]
        except Exception:
            return None

    async def expired_ready_previews(
        self, now: dt.datetime
    ) -> list[models.RunPreview] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {PREVIEW_COLUMNS} FROM run_previews "
                            "WHERE status = :ready AND expires_at IS NOT NULL "
                            "AND expires_at <= :now"
                        ),
                        {"ready": constants.PreviewReady, "now": time_ptr(now)},
                    )
                ).mappings()
                return [preview_from_row(row) for row in rows]
        except Exception:
            return None

    async def ready_previews_by_storage_key(self, key: str) -> list[models.RunPreview] | None:
        try:
            async with self.engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            f"SELECT {PREVIEW_COLUMNS} FROM run_previews "
                            "WHERE storage_key = :key AND status = :ready"
                        ),
                        {"key": key, "ready": constants.PreviewReady},
                    )
                ).mappings()
                return [preview_from_row(row) for row in rows]
        except Exception:
            return None

    async def count_ready_storage_key(self, key: str) -> int:
        async with self.engine.connect() as conn:
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM run_previews "
                        "WHERE storage_key = :key AND status = :ready"
                    ),
                    {"key": key, "ready": constants.PreviewReady},
                )
            ).scalar()
        return int(count or 0)

    async def mark_preview_accessed(self, preview_id: str, now: dt.datetime) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE run_previews SET last_accessed_at = :now, "
                    "updated_at = :now WHERE id = :id"
                ),
                {"now": time_ptr(now), "id": preview_id},
            )

    async def update_preview_backend_url(
        self, preview_id: str, backend_url: str
    ) -> None:
        preview_id = (preview_id or "").strip()
        if preview_id == "":
            raise ValueError("empty preview id")
        backend_url = (backend_url or "").strip()
        now = utc_now()
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE run_previews SET backend_url = :url, updated_at = :now "
                    "WHERE id = :id"
                ),
                {"url": backend_url, "now": time_ptr(now), "id": preview_id},
            )
            await conn.execute(
                text(
                    "UPDATE preview_sessions SET backend_url = :url "
                    "WHERE preview_id = :id AND revoked_at IS NULL"
                ),
                {"url": backend_url, "id": preview_id},
            )

    async def update_preview_site_backend(
        self, preview: models.RunPreview, site: str, backend_url: str
    ) -> models.RunPreview:
        """Merge one site override under the row lock.

        A stale bundle snapshot must not overwrite the active one, and an empty
        value is an explicit override of the run-level default.
        """
        if self._is_mysql():
            return await self._update_preview_site_backend(preview, site, backend_url)
        async with self._site_backend_lock:
            return await self._update_preview_site_backend(preview, site, backend_url)

    async def _update_preview_site_backend(
        self, preview: models.RunPreview, site: str, backend_url: str
    ) -> models.RunPreview:
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {PREVIEW_COLUMNS} FROM run_previews WHERE id = :id "
                        "AND status = :ready AND storage_key = :key"
                        + self._lock()
                    ),
                    {
                        "id": preview.id,
                        "ready": constants.PreviewReady,
                        "key": preview.storage_key,
                    },
                )
            ).mappings().first()
            if row is None:
                raise ValueError("preview changed while saving the site backend")
            updated = preview_from_row(row)
            sites = dict(updated.site_backends)
            sites[site] = backend_url
            updated.site_backends = sites
            updated.updated_at = utc_now()
            await conn.execute(
                text(
                    "UPDATE run_previews SET site_backends = :sites, "
                    "updated_at = :now WHERE id = :id"
                ),
                {
                    "sites": json.dumps(
                        sites, ensure_ascii=False, separators=(",", ":")
                    ),
                    "now": time_ptr(updated.updated_at),
                    "id": updated.id,
                },
            )
        return updated

    async def set_run_workspace_cleanup_hold(
        self, run_id: str, until: dt.datetime
    ) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleanup_not_before = :until "
                    "WHERE id = :id"
                ),
                {"until": time_ptr(until), "id": run_id},
            )

    async def clear_run_workspace_cleanup_hold(self, run_id: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleanup_not_before = NULL "
                    "WHERE id = :id"
                ),
                {"id": run_id},
            )

    async def put_preview_session(self, session: models.PreviewSession) -> None:
        if session.id.strip() == "":
            session.id = "ps-" + secrets.token_hex(8)
        now = utc_now()
        if session.created_at is None or session.created_at.year <= 1:
            session.created_at = now
        async with self.engine.begin() as conn:
            await upsert(
                conn,
                "preview_sessions",
                {
                    "id": session.id,
                    "preview_id": session.preview_id,
                    "token_hash": session.token_hash,
                    "backend_url": session.backend_url,
                    "expires_at": _ptr(session.expires_at),
                    "created_at": _ptr(session.created_at),
                    "last_accessed_at": _ptr(session.last_accessed_at),
                    "revoked_at": _ptr(session.revoked_at),
                },
                is_mysql=self._is_mysql(),
            )

    async def preview_session_by_token_hash(
        self, token_hash: str
    ) -> models.PreviewSession | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {SESSION_COLUMNS} FROM preview_sessions "
                        "WHERE token_hash = :hash"
                    ),
                    {"hash": token_hash},
                )
            ).mappings().first()
        return None if row is None else session_from_row(row)

    async def preview_session(self, session_id: str) -> models.PreviewSession | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"SELECT {SESSION_COLUMNS} FROM preview_sessions "
                        "WHERE id = :id"
                    ),
                    {"id": session_id},
                )
            ).mappings().first()
        return None if row is None else session_from_row(row)

    async def revoke_preview_session(self, session_id: str, now: dt.datetime) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("UPDATE preview_sessions SET revoked_at = :now WHERE id = :id"),
                {"now": time_ptr(now), "id": session_id},
            )

    async def touch_preview_session(
        self, session_id: str, expires_at: dt.datetime, accessed_at: dt.datetime
    ) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE preview_sessions SET expires_at = :expires, "
                    "last_accessed_at = :accessed WHERE id = :id"
                ),
                {
                    "expires": time_ptr(expires_at),
                    "accessed": time_ptr(accessed_at),
                    "id": session_id,
                },
            )

    async def delete_preview(self, preview_id: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM preview_sessions WHERE preview_id = :id"),
                {"id": preview_id},
            )
            await conn.execute(
                text("DELETE FROM run_previews WHERE id = :id"), {"id": preview_id}
            )

    async def put_preview_blob(self, sha256_hex: str, content: bytes) -> None:
        digest = (sha256_hex or "").strip().lower()
        if len(digest) != 64:
            raise ValueError("invalid preview blob sha256")
        async with self.engine.begin() as conn:
            await insert_ignore(
                conn,
                "preview_blobs",
                {
                    "sha256": digest,
                    "content": content,
                    "size": len(content),
                    "created_at": time_ptr(utc_now()),
                },
                is_mysql=self._is_mysql(),
            )

    async def preview_blob(self, sha256_hex: str) -> tuple[bytes | None, int, bool]:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT content, size FROM preview_blobs WHERE sha256 = :sha"
                    ),
                    {"sha": (sha256_hex or "").strip().lower()},
                )
            ).mappings().first()
        if row is None:
            return None, 0, False
        body = row_get(row, "content")
        if isinstance(body, memoryview):
            body = body.tobytes()
        return body, row_int(row, "size"), True

    async def delete_preview_blob(self, sha256_hex: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM preview_blobs WHERE sha256 = :sha"),
                {"sha": (sha256_hex or "").strip().lower()},
            )


__all__ = [
    "PREVIEW_COLUMNS",
    "SESSION_COLUMNS",
    "PreviewNotFoundError",
    "PreviewsRepo",
    "new_preview_id",
    "preview_from_row",
    "preview_not_found",
    "preview_row_values",
    "session_from_row",
]