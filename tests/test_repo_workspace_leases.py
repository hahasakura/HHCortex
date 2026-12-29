"""Workspace lease rows, background saves, renewal and clock tests."""

from __future__ import annotations

import datetime as dt
import os
import time

import pytest
from sqlalchemy import text
from sqlalchemy.engine import CursorResult

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.repo._db import time_ptr


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


async def _open_clock_store() -> repo.MysqlStore:
    """Pin the pool to one connection so ``SET timestamp`` sticks."""
    st = await repo.open_store(_dsn(), pool=repo.EnginePool(max_open=1, max_idle=1))
    if not st.is_mysql():
        raise AssertionError("lease clock acceptance requires real MySQL")
    return st


async def _skew(st: repo.MysqlStore, offset: dt.timedelta) -> None:
    value = time.time() + offset.total_seconds()
    async with st.engine.begin() as conn:
        await conn.exec_driver_sql(f"SET timestamp = {value:.6f}")


async def _reset_clock(st: repo.MysqlStore) -> None:
    async with st.engine.begin() as conn:
        await conn.exec_driver_sql("SET timestamp = DEFAULT")


def _workspace_run(run_id: str) -> models.Run:
    return models.Run(
        id=run_id,
        kind=constants.RunKindWorkspace,
        status="waiting",
        execution_context=models.TelemetryContext(),
        nodes={},
    )


def _run(run_id: str) -> models.Run:
    return models.Run(
        id=run_id,
        status="succeeded",
        execution_context=models.TelemetryContext(),
        nodes={},
    )


async def test_workspace_lease_touches_survive_unchanged_rows_like_mysql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MySQL reports changed rows; parallel touches within one millisecond change none."""
    st = await repo.open_test()
    try:
        await st.runs.put_run(_workspace_run("lease-rows"))
        now = _now()
        token = await st.runs.begin_workspace_use("lease-rows", now)

        original = CursorResult.rowcount.fget

        def changed_rows(result: CursorResult) -> int:
            if result.context.isupdate:
                try:
                    sql = str(result.statement)
                except Exception:
                    return original(result)
                if "run_workspace_checkpoints" in sql:
                    return 0
            return original(result)

        monkeypatch.setattr(CursorResult, "rowcount", property(changed_rows))
        for _ in range(2):  # the second touch changes nothing
            await st.runs.mark_workspace_follow_up("lease-rows", token, now)
            await st.runs.renew_workspace_use("lease-rows", token, now)
        monkeypatch.undo()
        with pytest.raises(repo.WorkspaceInUseError):
            await st.runs.mark_workspace_follow_up("lease-rows", "foreign", now)
        with pytest.raises(repo.WorkspaceInUseError):
            await st.runs.mark_workspace_follow_up("lease-rows", "", now)
        with pytest.raises(repo.WorkspaceInUseError):
            await st.runs.renew_workspace_use("lease-rows", "foreign", now)
    finally:
        await st.close()


async def test_workspace_background_save_preemption_fences_old_publisher() -> None:
    st = await repo.open_test()
    try:
        run_id = "background-save"
        await st.runs.put_run(_workspace_run(run_id))
        now = _now()
        use = await st.runs.begin_workspace_use(run_id, now)
        save = await st.runs.handoff_workspace_use_to_save(run_id, use, now)
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        assert meta.save_retry_at is not None and meta.error == ""
        with pytest.raises(repo.WorkspaceInUseError):
            # Maintenance must not steal a live background save.
            await st.runs.begin_workspace_checkpoint_save(run_id, now)
        nxt, previous = await st.runs.begin_workspace_use_preempting_save(
            run_id, now + dt.timedelta(milliseconds=1)
        )
        assert previous == save
        assert nxt != save
        with pytest.raises(repo.WorkspaceInUseError):
            # The preempted publisher cannot publish its stale archive.
            await st.runs.save_workspace_checkpoint(
                run_id, save, now, b"stale archive"
            )
        with pytest.raises(repo.WorkspaceInUseError):
            # Nor may it release the next lease.
            await st.runs.finish_workspace_use(
                run_id, save, now, None, "late old failure"
            )
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        assert meta.lease_token == nxt and meta.error == "" and meta.saved_at is None
        with pytest.raises(repo.WorkspaceInUseError):
            await st.runs.handoff_workspace_use_to_save(run_id, use, now)
        await st.runs.finish_workspace_use(run_id, nxt, now, None, "")
        maintenance = await st.runs.begin_workspace_checkpoint_save(run_id, now)
        with pytest.raises(repo.WorkspaceInUseError):
            # Foreground use must not steal a cleanup-capable maintenance lease.
            await st.runs.begin_workspace_use(run_id, now)
        await st.runs.finish_workspace_use(run_id, maintenance, now, None, "")
    finally:
        await st.close()


async def test_background_save_finish_does_not_revive_released_workspace() -> None:
    st = await repo.open_test()
    try:
        run_id = "released-background-save"
        await st.runs.put_run(_workspace_run(run_id))
        used_at = _now()
        use = await st.runs.begin_workspace_use(run_id, used_at)
        save = await st.runs.handoff_workspace_use_to_save(run_id, use, used_at)
        await st.runs.release_workspace(
            run_id, used_at + dt.timedelta(milliseconds=1)
        )
        await st.runs.save_workspace_checkpoint(
            run_id, save, used_at + dt.timedelta(seconds=1), b"saved after switching"
        )
        await st.runs.finish_workspace_use(run_id, save, used_at, None, "")
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        # Background completion must not move the real activity time.
        assert meta.released() is True
    finally:
        await st.close()


async def test_release_abandoned_workspace_use_judges_by_stamp_or_lease_until() -> (
    None
):
    st = await repo.open_test()
    try:
        now = _now()
        for run_id in (
            "stamped-take",
            "legacy-silent",
            "legacy-renewed",
            "stamp-decides",
        ):
            await st.runs.put_run(_run(run_id))

        async def set_row(run_id: str, values: dict[str, object]) -> None:
            columns = ", ".join(f"{name} = :{name}" for name in values)
            async with st.engine.begin() as conn:
                await conn.execute(
                    text(
                        f"UPDATE run_workspace_checkpoints SET {columns} "
                        "WHERE run_id = :run_id"
                    ),
                    {**values, "run_id": run_id},
                )

        async def release(run_id: str, token: str) -> bool:
            return await st.runs.release_abandoned_workspace_use(run_id, token, now)

        # Taking the lease stamps lease_renewed_at on the caller's clock.
        taken = now - dt.timedelta(seconds=20)
        await st.runs.begin_workspace_use("stamped-take", taken)
        row = await st.runs.workspace_checkpoint("stamped-take")
        assert row is not None and row.lease_renewed_at is not None
        assert abs(row.lease_renewed_at - taken) <= dt.timedelta(milliseconds=1)

        # An unstamped lease whose lease_until says its renewal is a minute old.
        legacy = await st.runs.begin_workspace_use("legacy-silent", now)
        await set_row(
            "legacy-silent",
            {
                "lease_renewed_at": None,
                "lease_until": time_ptr(
                    now + repo.WORKSPACE_USE_TERM - dt.timedelta(minutes=1)
                ),
            },
        )
        assert await release("legacy-silent", legacy) is True

        # An unstamped lease renewed ten seconds ago by its lease_until.
        renewed = await st.runs.begin_workspace_use("legacy-renewed", now)
        await set_row(
            "legacy-renewed",
            {
                "lease_renewed_at": None,
                "lease_until": time_ptr(
                    now + repo.WORKSPACE_USE_TERM - dt.timedelta(seconds=10)
                ),
            },
        )
        assert await release("legacy-renewed", renewed) is False

        # A fresh stamp keeps the lease although lease_until looks a minute old.
        stamped = await st.runs.begin_workspace_use("stamp-decides", now)
        await set_row(
            "stamp-decides",
            {
                "lease_renewed_at": time_ptr(now - dt.timedelta(seconds=10)),
                "lease_until": time_ptr(
                    now + repo.WORKSPACE_USE_TERM - dt.timedelta(minutes=1)
                ),
            },
        )
        assert await release("stamp-decides", stamped) is False
    finally:
        await st.close()


async def test_mysql_abandoned_lease_age_is_measured_on_the_database_clock() -> None:
    st = await _open_clock_store()
    run_id = f"lease-clock-{int(time.time() * 1e9)}"
    try:
        await st.runs.put_run(_run(run_id))
        now = _now()
        token = await st.runs.begin_workspace_use(run_id, now)
        # The holder's clock runs two minutes behind and it renews now.
        await st.runs.renew_workspace_use(run_id, token, now - dt.timedelta(minutes=2))
        released = await st.runs.release_abandoned_workspace_use(run_id, token, now)
        assert released is False
        # Two minutes later on the database clock nothing renewed it.
        await _skew(st, dt.timedelta(minutes=2))
        released = await st.runs.release_abandoned_workspace_use(run_id, token, now)
        assert released is True
        await _skew(st, dt.timedelta())
        # A lease taken before lease_renewed_at existed falls back to lease_until.
        legacy = await st.runs.begin_workspace_use(run_id, now)
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET lease_renewed_at = NULL, "
                    "lease_until = :until WHERE run_id = :id"
                ),
                {
                    "until": time_ptr(
                        now + repo.WORKSPACE_USE_TERM - dt.timedelta(minutes=1)
                    ),
                    "id": run_id,
                },
            )
        released = await st.runs.release_abandoned_workspace_use(run_id, legacy, now)
        assert released is True
    finally:
        await _reset_clock(st)
        await st.runs.delete_run(run_id)
        await st.close()


async def test_mysql_lease_just_taken_by_a_holder_with_a_slow_clock_is_kept() -> None:
    st = await _open_clock_store()
    run_id = f"lease-take-clock-{int(time.time() * 1e9)}"
    try:
        await st.runs.put_run(_run(run_id))
        now = _now()
        token = await st.runs.begin_workspace_use(
            run_id, now - dt.timedelta(minutes=2)
        )
        released = await st.runs.release_abandoned_workspace_use(run_id, token, now)
        assert released is False
        await _skew(st, dt.timedelta(minutes=2))
        released = await st.runs.release_abandoned_workspace_use(run_id, token, now)
        assert released is True
    finally:
        await _reset_clock(st)
        await st.runs.delete_run(run_id)
        await st.close()


async def test_begin_workspace_restore_fences_expired_restore() -> None:
    st = await repo.open_test()
    run_id = "restore-binding"
    try:
        await st.runs.put_run(_run(run_id))
        now = _now()
        # A bound workspace needs no restore at all.
        assert await st.runs.begin_workspace_restore(run_id, now) == ""
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET workspace_cleaned_at = :now WHERE id = :id"),
                {"now": time_ptr(now), "id": run_id},
            )
        token = await st.runs.begin_workspace_restore(run_id, now)
        assert token != ""
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None and meta.restore_status == "restoring"
        # Reporting success without binding the workspace keeps the restore failed.
        await st.runs.finish_workspace_restore(run_id, token, now, "")
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        assert meta.restore_status == "failed"
        assert meta.restore_error == "工作区恢复尚未完成，请重试"

        token = await st.runs.begin_workspace_restore(run_id, now)
        await st.runs.restore_checkpoint_workspace_binding(
            run_id, token, "host", "root", now
        )
        await st.runs.finish_workspace_restore(run_id, token, now, "")
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None and meta.restore_status == "ready"

        # Taking over an expired restore lease records it as interrupted.
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET workspace_cleaned_at = :now WHERE id = :id"),
                {"now": time_ptr(now), "id": run_id},
            )
        token = await st.runs.begin_workspace_restore(run_id, now)
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE run_workspace_checkpoints SET lease_until = :past "
                    "WHERE run_id = :id"
                ),
                {"past": time_ptr(now - dt.timedelta(minutes=1)), "id": run_id},
            )
        await st.runs.begin_workspace_use(run_id, now)
        meta = await st.runs.workspace_checkpoint(run_id)
        assert meta is not None
        assert meta.restore_status == "failed"
        assert meta.restore_error == repo.WORKSPACE_RESTORE_INTERRUPTED
        assert meta.lease_token != token
    finally:
        await st.close()