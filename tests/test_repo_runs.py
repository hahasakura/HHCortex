"""Run lease repository tests."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _put_lease_run(st: repo.MysqlStore, run_id: str) -> models.Run:
    now = _now()
    run = models.Run(
        id=run_id,
        status="running",
        nodes={"node": models.NodeRun(node_id="node", status="pending")},
        created_at=now,
        updated_at=now,
    )
    await st.runs.put_run(run)
    return run


async def test_run_lease_mutual_exclusion_and_expiry_takeover() -> None:
    st = await repo.open_test()
    try:
        run = await _put_lease_run(st, "run-lease")
        await st.runs.try_acquire_run_lease(
            run.id, "instance-a", run.generation, dt.timedelta(minutes=1)
        )
        owned = await st.runs.run_state(run.id)
        assert owned is not None
        assert owned.generation == 1
        with pytest.raises(repo.RunLeaseHeldError):
            await st.runs.try_acquire_run_lease(
                run.id, "instance-b", owned.generation, dt.timedelta(seconds=1)
            )
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET lease_until = :expired WHERE id = :id"),
                {"expired": _now() - dt.timedelta(minutes=1), "id": run.id},
            )
        await st.runs.try_acquire_run_lease(
            run.id, "instance-b", owned.generation, dt.timedelta(seconds=1)
        )
        taken = await st.runs.run_state(run.id)
        assert taken is not None
        assert taken.owner_instance_id == "instance-b"
        assert taken.generation == 2
        with pytest.raises(repo.RunLeaseLostError):
            await st.runs.renew_run_lease(
                run.id, "instance-a", 1, dt.timedelta(seconds=1)
            )
        owned.status = "failed"
        with pytest.raises(repo.RunLeaseLostError):
            await st.runs.put_run(owned)
    finally:
        await st.close()


async def test_park_run_for_approval_rejects_snapshot_before_rework() -> None:
    st = await repo.open_test()
    try:
        run = await _put_lease_run(st, "run-park-rework")
        await st.runs.try_acquire_run_lease(
            run.id, "instance-a", run.generation, dt.timedelta(minutes=1)
        )
        waiting = await st.runs.run_state(run.id)
        assert waiting is not None
        waiting.nodes["node"].status = "waiting_approval"
        await st.runs.put_run(waiting)
        before_rework = await st.runs.run_state(run.id)
        reset = await st.runs.run_state(run.id)
        assert before_rework is not None and reset is not None
        reset.nodes["node"].status = "pending"
        await st.runs.put_run(reset)
        assert await st.runs.park_run_for_approval(before_rework, False) is False
        current = await st.runs.run_state(run.id)
        assert current is not None
        assert current.status == "running"
        assert current.nodes["node"].status == "pending"
    finally:
        await st.close()


async def test_put_run_allows_terminal_status_after_lease_expiry() -> None:
    st = await repo.open_test()
    try:
        run = await _put_lease_run(st, "run-expired-success")
        await st.runs.try_acquire_run_lease(
            run.id, "instance-a", run.generation, dt.timedelta(milliseconds=15)
        )
        owned = await st.runs.run_state(run.id)
        assert owned is not None
        await _sleep_ms(25)
        owned.status = "running"
        with pytest.raises(repo.RunLeaseLostError):
            await st.runs.put_run(owned)
        owned.status = "succeeded"
        await st.runs.put_run(owned)
        got = await st.runs.run_state(run.id)
        assert got is not None
        assert got.status == "succeeded"
    finally:
        await st.close()


async def test_put_run_inserts_lease_on_create() -> None:
    st = await repo.open_test()
    try:
        now = _now()
        run = models.Run(
            id="run-create-lease",
            status="running",
            owner_instance_id="instance-a",
            generation=1,
            lease_until=now + dt.timedelta(seconds=1),
            nodes={"node": models.NodeRun(node_id="node", status="pending")},
            created_at=now,
            updated_at=now,
        )
        await st.runs.put_run(run)
        got = await st.runs.run_state(run.id)
        assert got is not None
        assert got.owner_instance_id == "instance-a"
        assert got.generation == 1
        assert got.lease_until is not None
    finally:
        await st.close()


async def test_put_run_preserves_lease_fields() -> None:
    st = await repo.open_test()
    try:
        run = await _put_lease_run(st, "run-put")
        await st.runs.try_acquire_run_lease(
            run.id, "instance-a", 0, dt.timedelta(seconds=1)
        )
        stale = await st.runs.run_state(run.id)
        assert stale is not None
        stale.owner_instance_id = "stale"
        stale.lease_until = None
        stale.status = "waiting"
        await st.runs.put_run(stale)
        got = await st.runs.run_state(run.id)
        assert got is not None
        assert got.owner_instance_id == "instance-a"
        assert got.generation == 1
        assert got.lease_until is not None
    finally:
        await st.close()


async def test_bind_run_workspace_is_first_writer_wins() -> None:
    st = await repo.open_test()
    try:
        run = await _put_lease_run(st, "run-bind")
        await st.runs.try_acquire_run_lease(
            run.id, "instance-a", 0, dt.timedelta(seconds=1)
        )
        owned = await st.runs.run_state(run.id)
        assert owned is not None
        first = await st.runs.bind_run_workspace(
            owned.id, "instance-a", owned.generation, "host-a", "/ws-a"
        )
        assert first is True
        again = await st.runs.bind_run_workspace(
            owned.id, "instance-a", owned.generation, "host-a", "/ws-a"
        )
        assert again is False
        with pytest.raises(repo.RunWorkspaceBoundError):
            await st.runs.bind_run_workspace(
                owned.id, "instance-a", owned.generation, "host-b", "/ws-b"
            )
    finally:
        await st.close()


async def test_put_run_preserves_control_flags() -> None:
    st = await repo.open_test()
    try:
        run = await _put_lease_run(st, "run-ctl")
        await st.runs.request_run_pause(run.id)
        worker = await st.runs.run_state(run.id)
        assert worker is not None
        worker.pause_requested = False
        worker.status = "waiting"
        await st.runs.put_run(worker)
        got = await st.runs.run_state(run.id)
        assert got is not None
        assert got.pause_requested is True
        await st.runs.request_run_cancel(run.id)
        worker = await st.runs.run_state(run.id)
        assert worker is not None
        worker.cancel_requested = False
        worker.pause_requested = False
        await st.runs.put_run(worker)
        got = await st.runs.run_state(run.id)
        assert got is not None
        assert got.cancel_requested is True
        await st.runs.clear_run_control(run.id)
        got = await st.runs.run_state(run.id)
        assert got is not None
        assert not got.cancel_requested
        assert not got.pause_requested
    finally:
        await st.close()


async def test_run_control_requested_reads_flags_only() -> None:
    st = await repo.open_test()
    try:
        run = await _put_lease_run(st, "run-ctl-watch")
        assert await st.runs.run_control_requested(run.id) is False
        await st.runs.request_run_pause(run.id)
        assert await st.runs.run_control_requested(run.id) is True
    finally:
        await st.close()


async def test_clear_run_control_reports_unknown_run() -> None:
    st = await repo.open_test()
    try:
        with pytest.raises(LookupError) as err:
            await st.runs.clear_run_control("nope")
        assert str(err.value) == "run not found"
    finally:
        await st.close()


async def test_waiting_run_can_be_explicitly_paused() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(
            id="pause-waiting",
            status="waiting",
            nodes={
                "gate": models.NodeRun(node_id="gate", status="waiting_approval")
            },
        )
        await st.runs.put_run(run)
        paused = await st.runs.request_run_pause(run.id)
        full = await st.runs.run_state(run.id)
        assert paused.pause_requested is True
        assert paused.status == "waiting"
        assert full is not None
        assert full.nodes["gate"] is not None
        assert full.nodes["gate"].status == "waiting_approval"
    finally:
        await st.close()


async def test_settle_run_pause_at_gate_preserves_newer_cancellation() -> None:
    st = await repo.open_test()
    try:
        run = await _put_lease_run(st, "run-gate-cancel")
        run.status = "waiting"
        await st.runs.put_run(run)
        paused = await st.runs.request_run_pause(run.id)
        cancelled = await st.runs.request_run_cancel(run.id)
        assert await st.runs.settle_run_pause_at_gate(paused) is False
        current = await st.runs.run_state(run.id)
        assert current is not None
        assert current.cancel_requested is True
        assert current.revision == cancelled.revision
    finally:
        await st.close()


async def _sleep_ms(ms: int) -> None:
    import asyncio

    await asyncio.sleep(ms / 1000)