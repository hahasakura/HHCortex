"""Preview site backends and preview lifecycle repository tests."""

from __future__ import annotations

import asyncio
import datetime as dt
import os

import pytest

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.domain.repository_preview import repository_preview_site_dir


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


@pytest.fixture(params=["sqlite", "mysql"])
async def store(request: pytest.FixtureRequest) -> repo.MysqlStore:
    if request.param == "sqlite":
        st = await repo.open_test()
    else:
        st = await repo.open_store(_dsn())
    try:
        yield st
    finally:
        await st.close()


async def test_preview_site_backends_keep_concurrent_edits(store: repo.MysqlStore) -> None:
    previews = store.previews
    preview_id = repo.rand_text()
    preview = models.RunPreview(
        id=preview_id,
        run_id=preview_id,
        status=constants.PreviewReady,
        storage_key="archive",
    )
    await previews.put_preview(preview)
    try:
        expected = {
            repository_preview_site_dir(0): "https://shop.example.test",
            repository_preview_site_dir(1): "",
        }

        async def save(site: str, backend: str) -> None:
            await previews.update_preview_site_backend(preview, site, backend)

        await asyncio.gather(
            *(save(site, backend) for site, backend in expected.items())
        )

        fresh = await previews.preview(preview_id)
        assert fresh is not None
        assert fresh.site_backends == expected

        # A rebuild can start from a snapshot taken before the edits.
        replacement = models.RunPreview(
            id=preview.id,
            run_id=preview.run_id,
            status=preview.status,
            storage_key="replacement",
        )
        await previews.put_preview(replacement)
        with pytest.raises(
            ValueError, match="preview changed while saving the site backend"
        ):
            await previews.update_preview_site_backend(
                preview, repository_preview_site_dir(0), "https://stale.example.test"
            )
        fresh = await previews.preview(preview_id)
        assert fresh is not None
        assert fresh.site_backends == expected
    finally:
        await previews.delete_preview(preview_id)


async def test_preview_archive_lease_is_exclusive_and_reclaimable() -> None:
    st = await repo.open_test()
    try:
        previews = st.previews
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        preview = models.RunPreview(
            id="claim", run_id="claim-run", status=constants.PreviewPending
        )
        await previews.put_preview(preview)

        empty, ok = await previews.claim_preview_archive(
            "", now, now + dt.timedelta(minutes=5)
        )
        assert (empty, ok) == (models.RunPreview(), False)

        claimed, ok = await previews.claim_preview_archive(
            "claim", now, now + dt.timedelta(minutes=5)
        )
        assert ok is True
        assert claimed.status == constants.PreviewArchiving
        assert claimed.archive_lease_until is not None

        # A live lease cannot be taken again.
        _, ok = await previews.claim_preview_archive(
            "claim", now, now + dt.timedelta(minutes=10)
        )
        assert ok is False

        # An expired archiving lease can be reclaimed.
        _, ok = await previews.claim_preview_archive(
            "claim", now + dt.timedelta(minutes=6), now + dt.timedelta(minutes=11)
        )
        assert ok is True

        # A ready preview is never claimed again.
        ready = models.RunPreview(
            id="claim-ready", run_id="claim-ready-run", status=constants.PreviewReady
        )
        await previews.put_preview(ready)
        _, ok = await previews.claim_preview_archive("claim-ready", now, now)
        assert ok is False
    finally:
        await st.close()


async def test_preview_ready_write_only_applies_while_archiving() -> None:
    st = await repo.open_test()
    try:
        previews = st.previews
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        preview = models.RunPreview(
            id="ready", run_id="ready-run", status=constants.PreviewArchiving
        )
        await previews.put_preview(preview)
        preview.status = constants.PreviewReady
        preview.storage_key = "archive-key"
        preview.content_sha256 = "a" * 64
        preview.entry_file = "index.html"
        assert await previews.mark_preview_ready_if_archiving(preview) is True

        fresh = await previews.preview("ready")
        assert fresh is not None
        assert fresh.status == constants.PreviewReady
        assert fresh.archive_lease_until is None

        # A concurrent failure already moved the row out of archiving.
        assert await previews.fail_preview_if_open("ready", "boom", now) is False
        assert await previews.mark_preview_ready_if_archiving(preview) is False
        fresh = await previews.preview("ready")
        assert fresh is not None and fresh.status == constants.PreviewReady

        assert await previews.fail_preview_if_open("", "boom", now) is False
        pending = models.RunPreview(
            id="pending", run_id="pending-run", status=constants.PreviewPending
        )
        await previews.put_preview(pending)
        assert await previews.fail_preview_if_open("pending", "boom", now) is True
        fresh = await previews.preview("pending")
        assert fresh is not None
        assert fresh.status == constants.PreviewFailed and fresh.error_text == "boom"
    finally:
        await st.close()


async def test_preview_queries_and_sessions() -> None:
    st = await repo.open_test()
    try:
        previews = st.previews
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        assert await previews.preview("missing") is None
        assert await previews.preview_by_run("missing") is None
        assert await previews.previews_by_status(constants.PreviewReady) == []
        assert await previews.expired_ready_previews(now) == []
        assert await previews.ready_previews_by_storage_key("none") == []

        expired = models.RunPreview(
            id="expired",
            run_id="expired-run",
            project_id="platform",
            status=constants.PreviewReady,
            storage_key="shared-key",
            expires_at=now - dt.timedelta(minutes=1),
        )
        live = models.RunPreview(
            id="live",
            run_id="live-run",
            project_id="platform",
            status=constants.PreviewReady,
            storage_key="shared-key",
            expires_at=now + dt.timedelta(hours=1),
        )
        await previews.put_preview(expired)
        await previews.put_preview(live)

        expired_ids = [p.id for p in await previews.expired_ready_previews(now) or []]
        assert expired_ids == ["expired"]
        shared_ids = sorted(
            p.id for p in await previews.ready_previews_by_storage_key("shared-key") or []
        )
        assert shared_ids == ["expired", "live"]
        ready_ids = [p.id for p in await previews.previews_by_status(constants.PreviewReady)]
        assert ready_ids == ["expired", "live"]
        assert await previews.count_ready_storage_key("shared-key") == 2
        by_run = await previews.preview_by_run("live-run")
        assert by_run is not None and by_run.id == "live"

        await previews.mark_preview_accessed("live", now)
        fresh = await previews.preview("live")
        assert fresh is not None and fresh.last_accessed_at is not None

        await previews.update_preview_backend_url(
            "live", "https://backend.example.test"
        )
        fresh = await previews.preview("live")
        assert fresh is not None
        assert fresh.backend_url == "https://backend.example.test"
        with pytest.raises(ValueError, match="empty preview id"):
            await previews.update_preview_backend_url("  ", "")

        session = models.PreviewSession(
            preview_id="live",
            token_hash="hash",
            backend_url="https://backend.example.test",
        )
        await previews.put_preview_session(session)
        stored = await previews.preview_session_by_token_hash("hash")
        assert stored is not None and stored.id.startswith("ps-")
        assert (await previews.preview_session(stored.id)) is not None

        await previews.touch_preview_session(stored.id, now + dt.timedelta(hours=2), now)
        await previews.update_preview_backend_url("live", "https://next.example.test")
        stored = await previews.preview_session(stored.id)
        assert stored is not None
        assert stored.backend_url == "https://next.example.test"

        await previews.revoke_preview_session(stored.id, now)
        stored = await previews.preview_session(stored.id)
        assert stored is not None and stored.revoked_at is not None
        # Revoked sessions no longer follow backend updates.
        await previews.update_preview_backend_url("live", "https://last.example.test")
        stored = await previews.preview_session(stored.id)
        assert stored is not None
        assert stored.backend_url == "https://next.example.test"

        await previews.delete_preview("live")
        assert await previews.preview("live") is None
        assert await previews.preview_session(stored.id) is None
    finally:
        await st.close()


async def test_preview_blobs_are_content_addressed_and_idempotent() -> None:
    st = await repo.open_test()
    try:
        previews = st.previews
        digest = "b" * 64
        assert await previews.preview_blob(digest) == (None, 0, False)
        with pytest.raises(ValueError, match="invalid preview blob sha256"):
            await previews.put_preview_blob("short", b"x")

        await previews.put_preview_blob(digest.upper(), b"first")
        body, size, ok = await previews.preview_blob(digest)
        assert (body, size, ok) == (b"first", 5, True)
        # A duplicate insert keeps the stored content.
        await previews.put_preview_blob(digest, b"second")
        body, size, _ = await previews.preview_blob(digest)
        assert (body, size) == (b"first", 5)

        await previews.delete_preview_blob(digest)
        assert await previews.preview_blob(digest) == (None, 0, False)
    finally:
        await st.close()


async def test_preview_run_workspace_cleanup_hold_round_trip() -> None:
    st = await repo.open_test()
    try:
        await st.runs.put_run(
            models.Run(
                id="hold",
                status="succeeded",
                execution_context=models.TelemetryContext(),
            )
        )
        until = dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=5)
        await st.previews.set_run_workspace_cleanup_hold("hold", until)
        run = await st.runs.run("hold")
        assert run is not None and run.workspace_cleanup_not_before is not None
        await st.previews.clear_run_workspace_cleanup_hold("hold")
        run = await st.runs.run("hold")
        assert run is not None and run.workspace_cleanup_not_before is None
    finally:
        await st.close()