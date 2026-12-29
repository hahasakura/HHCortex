"""Workspace checkpoint, chunk and publish tests."""

from __future__ import annotations

import datetime as dt
import os

import pytest
import sqlalchemy.ext.asyncio as sa_asyncio
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.repo._db import json_text, time_ptr

INLINE_BYTES = repo.WORKSPACE_CHECKPOINT_INLINE_BYTES
CHUNK_BYTES = repo.WORKSPACE_CHECKPOINT_CHUNK_BYTES


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


async def _insert_run(
    st: repo.MysqlStore,
    run_id: str,
    *,
    status: str = "succeeded",
    revision: int = 0,
    updated_at: dt.datetime | None = None,
    cleaned_at: dt.datetime | None = None,
    cleanup_not_before: dt.datetime | None = None,
    pause_requested: bool = False,
    execution_context: models.TelemetryContext | None = None,
    kind: str | None = None,
    workflow_id: str | None = None,
) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runs (id, status, revision, updated_at, "
                "workspace_cleaned_at, workspace_cleanup_not_before, "
                "pause_requested, execution_context, kind, workflow_id) "
                "VALUES (:id, :status, :revision, :updated_at, :cleaned_at, "
                ":not_before, :paused, :context, :kind, :workflow)"
            ),
            {
                "id": run_id,
                "status": status,
                "revision": revision,
                "updated_at": time_ptr(updated_at) if updated_at else None,
                "cleaned_at": time_ptr(cleaned_at) if cleaned_at else None,
                "not_before": time_ptr(cleanup_not_before)
                if cleanup_not_before
                else None,
                "paused": pause_requested,
                "context": json_text(execution_context or models.TelemetryContext()),
                "kind": kind,
                "workflow": workflow_id,
            },
        )


def _run(run_id: str) -> models.Run:
    return models.Run(
        id=run_id,
        status="succeeded",
        execution_context=models.TelemetryContext(),
        nodes={},
    )


async def test_claim_checkpoint_workspace_cleanup_requires_idle_hour_for_sop() -> None:
    st = await repo.open_test()
    try:
        now = _now().replace(microsecond=0)
        cases = (
            ("failed", now - dt.timedelta(hours=1), now - dt.timedelta(hours=2)),
            ("waiting", now - dt.timedelta(hours=2), now - dt.timedelta(hours=1)),
        )
        for status, updated, last_used in cases:
            await _insert_run(
                st, status, status=status, revision=3, updated_at=updated
            )
            await st.runs.release_workspace(status, last_used)
            token = await st.runs.begin_workspace_checkpoint_save(
                status, now - dt.timedelta(minutes=1)
            )
            await st.runs.save_workspace_checkpoint(status, token, now, b"snapshot")
            claimed = await st.runs.claim_checkpoint_workspace_cleanup(
                status, token, 3, now - dt.timedelta(seconds=1)
            )
            assert claimed is False, status
            claimed = await st.runs.claim_checkpoint_workspace_cleanup(
                status, token, 3, now
            )
            assert claimed is True, status
    finally:
        await st.close()


async def test_idle_reclaimable_sop_runs_includes_legacy_top_level_runs() -> None:
    st = await repo.open_test()
    try:
        now = _now()
        cutoff = now - dt.timedelta(hours=1)
        later = now + dt.timedelta(hours=1)
        rows = (
            {"status": "failed"},
            {"status": "waiting", "pause_requested": True},
        )
        for index, extra in enumerate(rows):
            await _insert_run(
                st,
                ("legacy", "paused")[index],
                updated_at=cutoff,
                **extra,
            )
        await _insert_run(st, "fresh", status="failed", updated_at=now)
        await _insert_run(
            st, "delayed", status="waiting", updated_at=cutoff,
            cleanup_not_before=later,
        )
        await _insert_run(
            st,
            "child",
            status="failed",
            updated_at=cutoff,
            execution_context=models.TelemetryContext(parent_run_id="legacy"),
        )
        await _insert_run(
            st,
            "conversation",
            status="waiting",
            updated_at=cutoff,
            kind=constants.RunKindWorkspace,
        )
        await _insert_run(
            st,
            "legacy-group",
            status="waiting",
            updated_at=cutoff,
            workflow_id=constants.FreeCollaborationWorkflowID,
        )
        await _insert_run(st, "running", status="running", updated_at=cutoff)
        await _insert_run(
            st, "cleaned", status="failed", updated_at=cutoff, cleaned_at=now
        )
        got = {run.id for run in (await st.runs.idle_reclaimable_sop_runs(cutoff) or [])}
        assert got == {"legacy", "paused"}, got
        cleaned = await st.runs.cleaned_sop_runs_holding_admission()
        assert [run.id for run in cleaned or []] == ["cleaned"]
    finally:
        await st.close()


async def test_release_abandoned_workspace_use_frees_only_the_reaped_turns_lease() -> (
    None
):
    st = await repo.open_test()
    try:
        now = _now()
        taken = now - dt.timedelta(minutes=2)
        for run_id in (
            "abandoned-use",
            "renewed-use",
            "replaced-use",
            "background-save",
        ):
            await st.runs.put_run(_run(run_id))

        async def release(run_id: str, token: str) -> bool:
            return await st.runs.release_abandoned_workspace_use(run_id, token, now)

        async def lease_of(run_id: str) -> str:
            item = await st.runs.workspace_checkpoint(run_id)
            return "" if item is None else item.lease_token

        abandoned = await st.runs.begin_workspace_use("abandoned-use", taken)
        assert await release("abandoned-use", abandoned) is True
        assert await release("abandoned-use", abandoned) is False
        # The abandoned foreground lease must not block the next turn.
        await st.runs.begin_workspace_use("abandoned-use", now)

        # Another replica still executing the turn renews its lease.
        renewed = await st.runs.begin_workspace_use("renewed-use", taken)
        await st.runs.renew_workspace_use(
            "renewed-use", renewed, now - dt.timedelta(seconds=10)
        )
        assert await release("renewed-use", renewed) is False
        assert await lease_of("renewed-use") == renewed

        # A newer turn took the workspace; the stale token must not free it.
        old = await st.runs.begin_workspace_use("replaced-use", taken)
        await st.runs.finish_workspace_use("replaced-use", old, taken, None, "")
        newer = await st.runs.begin_workspace_use("replaced-use", taken)
        assert await release("replaced-use", old) is False
        assert await lease_of("replaced-use") == newer

        token = await st.runs.begin_workspace_use("background-save", taken)
        save = await st.runs.handoff_workspace_use_to_save(
            "background-save", token, taken
        )
        assert await release("background-save", token) is False
        assert await release("background-save", save) is False
        assert await lease_of("background-save") == save

        assert await release("", abandoned) is False
        assert await release("missing-run", abandoned) is False
    finally:
        await st.close()


async def test_workspace_checkpoint_lease_cas_and_durable_idle_deadline() -> None:
    st = await repo.open_test()
    try:
        now = _now()
        await st.runs.put_run(_run("checkpoint"))
        run = await st.runs.run_state("checkpoint")
        assert run is not None
        token = await st.runs.begin_workspace_use(run.id, now)
        with pytest.raises(repo.WorkspaceInUseError):
            await st.runs.begin_workspace_use(run.id, now)
        with pytest.raises(repo.WorkspaceInUseError):
            await st.runs.renew_workspace_use(run.id, "wrong", now)
        with pytest.raises(ValueError):
            # Unsaved files cannot be reclaimed.
            await st.runs.claim_checkpoint_workspace_cleanup(
                run.id, token, run.revision, now
            )
        await st.runs.mark_workspace_follow_up(run.id, token, now)
        await st.runs.finish_workspace_use(
            run.id, token, now, b"test snapshot", ""
        )
        before = await st.runs.workspace_checkpoint(run.id)
        assert before is not None
        token = await st.runs.begin_workspace_checkpoint_save(
            run.id, now + dt.timedelta(minutes=1)
        )
        after = await st.runs.workspace_checkpoint(run.id)
        assert after is not None
        # Maintenance must not move the idle deadline.
        assert after.last_used_at == before.last_used_at
        assert (
            await st.runs.claim_checkpoint_workspace_cleanup(
                run.id, token, run.revision + 1, now + dt.timedelta(minutes=1)
            )
            is False
        )
        with pytest.raises(ValueError):
            await st.runs.save_workspace_checkpoint(run.id, token, now, b"")
        assert (
            await st.runs.claim_checkpoint_workspace_cleanup(
                run.id, token, run.revision, now + dt.timedelta(minutes=1)
            )
            is False
        )
        await st.runs.renew_workspace_use(run.id, token, now + dt.timedelta(hours=1))
        assert (
            await st.runs.claim_checkpoint_workspace_cleanup(
                run.id, token, run.revision, now + dt.timedelta(hours=1)
            )
            is True
        )
        await st.runs.restore_checkpoint_workspace_binding(
            run.id, token, "host", "root", now + dt.timedelta(minutes=1)
        )
        restored = await st.runs.run_state(run.id)
        assert restored is not None
        assert restored.status == "succeeded"
        assert restored.workspace_cleaned_at is None
        await st.runs.finish_workspace_use(run.id, token, now, None, "")
        # The private archive/lease columns are excluded from JSON, so no inline
        # copy leaks them into an API payload; Python keeps them off the wire by
        # never marshalling WorkspaceCheckpoint.
        await st.runs.delete_run(run.id)
        assert await st.runs.workspace_checkpoint(run.id) is None
    finally:
        await st.close()


async def test_workspace_checkpoint_detects_corrupt_archive_and_keeps_last_good() -> (
    None
):
    st = await repo.open_test()
    try:
        await st.runs.put_run(_run("bad-checkpoint"))
        now = _now()
        token = await st.runs.begin_workspace_use("bad-checkpoint", now)
        await st.runs.finish_workspace_use(
            "bad-checkpoint", token, now, b"good", ""
        )
        token = await st.runs.begin_workspace_use("bad-checkpoint", now)
        await st.runs.finish_workspace_use(
            "bad-checkpoint", token, now, None, "database unavailable"
        )
        assert await st.runs.workspace_checkpoint_archive("bad-checkpoint") == b"good"
        meta = await st.runs.workspace_checkpoint("bad-checkpoint")
        assert meta is not None and meta.error != ""
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET archive = :body "
                    "WHERE run_id = :id"
                ),
                {"body": b"tampered", "id": "bad-checkpoint"},
            )
        with pytest.raises(ValueError):
            await st.runs.workspace_checkpoint_archive("bad-checkpoint")
    finally:
        await st.close()


class _FailingReader:
    """Reads zeros until ``remaining`` runs out, then fails the transfer."""

    def __init__(self, remaining: int) -> None:
        self.remaining = remaining

    def read(self, size: int) -> bytes:
        if self.remaining == 0:
            raise OSError("interrupted transfer")
        count = min(size, self.remaining)
        self.remaining -= count
        return b"\x00" * count


async def _checkpoint_chunk_round_trip(st: repo.MysqlStore) -> None:
    run_id = f"checkpoint-chunks-{time_nanos()}"
    await st.runs.put_run(_run(run_id))
    try:
        now = _now().replace(microsecond=1000)
        token = await st.runs.begin_workspace_use(run_id, now)
        # Larger than one MEDIUMBLOB; every row must stay <= 4 MiB.
        data = b"checkpoint-content" * ((20 << 20) // 18 + 1)
        await st.runs.save_workspace_checkpoint_stream(
            run_id, token, now, _BytesReader(data)
        )
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        assert meta.archive_id != ""
        assert meta.archive_bytes == len(data)
        assert meta.archive_chunks >= 5
        async with st.engine.connect() as conn:
            large = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM run_workspace_checkpoint_chunks "
                        "WHERE run_id = :id AND LENGTH(data) > :max"
                    ),
                    {"id": run_id, "max": CHUNK_BYTES},
                )
            ).scalar()
        assert int(large or 0) == 0
        assert await st.runs.workspace_checkpoint_archive(run_id) == data

        failing = _FailingReader(INLINE_BYTES + CHUNK_BYTES + 100)
        with pytest.raises(OSError):
            await st.runs.save_workspace_checkpoint_stream(
                run_id, token, now, failing
            )
        current = await st.runs.workspace_checkpoint(run_id)
        assert current is not None and current.archive_id == meta.archive_id
        assert await st.runs.workspace_checkpoint_archive(run_id) == data

        with pytest.raises(repo.WorkspaceInUseError):
            await st.runs.save_workspace_checkpoint_stream(
                run_id, "stale-token", now, _BytesReader(data)
            )

        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoint_chunks SET data = :body "
                    "WHERE run_id = :id AND sequence = :seq"
                ),
                {"body": b"x" * CHUNK_BYTES, "id": run_id, "seq": 1},
            )
        with pytest.raises(ValueError):
            await st.runs.workspace_checkpoint_archive(run_id)

        await st.runs.save_workspace_checkpoint_stream(
            run_id, token, now, _BytesReader(data)
        )
        async with st.engine.connect() as conn:
            count = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM run_workspace_checkpoint_chunks "
                        "WHERE run_id = :id"
                    ),
                    {"id": run_id},
                )
            ).scalar()
        assert int(count or 0) == meta.archive_chunks
        await st.runs.finish_workspace_use(run_id, token, now, None, "")
        await st.runs.delete_run(run_id)
        async with st.engine.connect() as conn:
            left = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM run_workspace_checkpoint_chunks "
                        "WHERE run_id = :id"
                    ),
                    {"id": run_id},
                )
            ).scalar()
        assert int(left or 0) == 0
    finally:
        await st.close()


class _BytesReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._offset = 0

    def read(self, size: int) -> bytes:
        chunk = self._data[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk


def time_nanos() -> int:
    return int(dt.datetime.now(dt.UTC).timestamp() * 1e9) % (1 << 62)


async def test_workspace_checkpoint_chunks_atomic_round_trip() -> None:
    st = await repo.open_test()
    await _checkpoint_chunk_round_trip(st)


async def test_mysql_workspace_checkpoint_chunks() -> None:
    st = await repo.open_store(_dsn())
    if not st.is_mysql():
        raise AssertionError("checkpoint chunks require the real MySQL dialect")
    await _checkpoint_chunk_round_trip(st)


async def test_workspace_checkpoint_small_stream_replaces_inline_archive() -> None:
    st = await repo.open_test()
    try:
        await st.runs.put_run(_run("small-checkpoint"))
        now = _now()
        token = await st.runs.begin_workspace_use("small-checkpoint", now)
        legacy = b"legacy inline archive"
        await st.runs.save_workspace_checkpoint(
            "small-checkpoint", token, now, legacy
        )
        assert (
            await st.runs.workspace_checkpoint_archive("small-checkpoint") == legacy
        )
        nxt = b"small streamed archive"
        await st.runs.save_workspace_checkpoint_stream(
            "small-checkpoint", token, now, _BytesReader(nxt)
        )
        async with st.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT archive_id, archive_chunks, archive "
                        "FROM run_workspace_checkpoints WHERE run_id = :id"
                    ),
                    {"id": "small-checkpoint"},
                )
            ).mappings().first()
        assert row is not None
        assert row["archive_id"] != ""
        assert int(row["archive_chunks"] or 0) == 1
        assert not row["archive"]
        assert await st.runs.workspace_checkpoint_archive("small-checkpoint") == nxt
    finally:
        await st.close()


async def _checkpoint_backoff(st: repo.MysqlStore, other: repo.RunsRepo) -> None:
    now = _now().replace(microsecond=1000)
    idle = now - dt.timedelta(hours=24)
    run_id = f"checkpoint-backoff-{time_nanos()}"
    run = _run(run_id)
    run.updated_at = idle
    await st.runs.put_run(run)
    try:
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET updated_at = :idle WHERE id = :id"),
                {"idle": time_ptr(idle), "id": run_id},
            )
        token = await st.runs.begin_workspace_checkpoint_save(run_id, now)
        await st.runs.finish_workspace_checkpoint_save(
            run_id, token, idle, now, "archive too large"
        )
        for index in range(10):
            with pytest.raises(repo.WorkspaceCheckpointBackoffError):
                await other.begin_workspace_checkpoint_save(
                    run_id, now + dt.timedelta(seconds=index * 20)
                )
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        assert meta.last_used_at == idle
        assert meta.save_retry_at is not None and meta.save_retry_at > now
        # A real foreground turn is always allowed and can repair the workspace.
        token = await other.begin_workspace_use(
            run_id, now + dt.timedelta(seconds=1)
        )
        await st.runs.finish_workspace_use(
            run_id, token, now + dt.timedelta(seconds=1), None, ""
        )
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        assert meta.error != "" and meta.save_failures == 1
        token = await other.begin_workspace_use(
            run_id, now + dt.timedelta(seconds=2)
        )
        await st.runs.save_workspace_checkpoint_stream(
            run_id,
            token,
            now + dt.timedelta(seconds=2),
            _BytesReader(b"repaired"),
        )
        await st.runs.finish_workspace_use(
            run_id, token, now + dt.timedelta(seconds=2), None, ""
        )
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        assert meta.error == ""
        assert meta.save_retry_at is None
        assert meta.save_failures == 0
        assert await st.runs.workspace_checkpoint_archive(run_id) == b"repaired"
    finally:
        await st.runs.delete_run(run_id)


async def test_workspace_checkpoint_shared_backoff() -> None:
    st = await repo.open_test()
    await _checkpoint_backoff(st, st.runs)


async def test_mysql_workspace_checkpoint_shared_backoff() -> None:
    first = await repo.open_store(_dsn())
    second = await repo.open_store(_dsn())
    await _checkpoint_backoff(first, second.runs)
    await second.close()


async def test_workspace_checkpoint_heartbeat_during_capture_defers_cleanup() -> None:
    st = await repo.open_test()
    try:
        now = _now().replace(microsecond=1000)
        idle = now - dt.timedelta(hours=2)
        run = _run("heartbeat-during-capture")
        run.updated_at = idle
        await st.runs.put_run(run)
        state = await st.runs.run_state(run.id)
        assert state is not None
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET updated_at = :idle WHERE id = :id"),
                {"idle": time_ptr(idle), "id": run.id},
            )
        token = await st.runs.begin_workspace_checkpoint_save(run.id, now)
        await st.runs.save_workspace_checkpoint_stream(
            run.id, token, now, _BytesReader(b"snapshot")
        )
        touched = now + dt.timedelta(seconds=1)
        await st.runs.touch_workspace_use(run.id, touched)
        assert (
            await st.runs.claim_checkpoint_workspace_cleanup(
                run.id, token, state.revision, now + dt.timedelta(seconds=2)
            )
            is False
        )
        await st.runs.finish_workspace_checkpoint_save(
            run.id, token, idle, now + dt.timedelta(seconds=2), ""
        )
        meta = await st.runs.workspace_checkpoint(run.id)
        assert meta is not None
        # The background release must not overwrite the newer heartbeat.
        assert meta.last_used_at == touched
    finally:
        await st.close()


class _CommitReplyLost(Exception):
    """A publish commit whose reply never reached the caller."""


async def _checkpoint_publish_commit_error(
    st: repo.MysqlStore, monkeypatch: pytest.MonkeyPatch, *, committed: bool
) -> None:
    run_id = f"checkpoint-commit-{time_nanos()}"
    await st.runs.put_run(_run(run_id))
    try:
        now = _now()
        token = await st.runs.begin_workspace_use(run_id, now)
        old_archive, new_archive = b"old checkpoint", b"new checkpoint"
        await st.runs.save_workspace_checkpoint(run_id, token, now, old_archive)

        state = {"inject": True, "publish": False}
        original_execute = sa_asyncio.AsyncConnection.execute
        original_exit = sa_asyncio.AsyncTransaction.__aexit__

        async def record_publish(conn, statement, *args, **kwargs):
            result = await original_execute(conn, statement, *args, **kwargs)
            sql = str(statement)
            if (
                sql.startswith("UPDATE")
                and "run_workspace_checkpoints" in sql
                and "archive_id" in sql
            ):
                state["publish"] = True
            return result

        async def fault_exit(transaction, type_, value, traceback):
            if state["publish"] and state["inject"]:
                state["publish"] = False
                state["inject"] = False
                if committed:
                    await original_exit(transaction, type_, value, traceback)
                else:
                    await transaction.rollback()
                raise _CommitReplyLost()
            return await original_exit(transaction, type_, value, traceback)

        monkeypatch.setattr(sa_asyncio.AsyncConnection, "execute", record_publish)
        monkeypatch.setattr(
            sa_asyncio.AsyncTransaction, "__aexit__", fault_exit
        )
        with pytest.raises(_CommitReplyLost):
            await st.runs.save_workspace_checkpoint_stream(
                run_id, token, now, _BytesReader(new_archive)
            )
        assert state["inject"] is False
        want = new_archive if committed else old_archive
        assert await st.runs.workspace_checkpoint_archive(run_id) == want

        await st.runs.save_workspace_checkpoint_stream(
            run_id, token, now, _BytesReader(new_archive)
        )
        async with st.engine.connect() as conn:
            chunks = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM run_workspace_checkpoint_chunks "
                        "WHERE run_id = :id"
                    ),
                    {"id": run_id},
                )
            ).scalar()
        # A retry keeps only the published chunk.
        assert int(chunks or 0) == 1
    finally:
        monkeypatch.undo()
        await st.runs.delete_run(run_id)


async def test_workspace_checkpoint_publish_commit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st = await repo.open_test()
    for committed in (True, False):
        await _checkpoint_publish_commit_error(
            st, monkeypatch, committed=committed
        )


async def test_mysql_workspace_checkpoint_publish_commit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st = await repo.open_store(_dsn())
    for committed in (True, False):
        await _checkpoint_publish_commit_error(
            st, monkeypatch, committed=committed
        )
    await st.close()