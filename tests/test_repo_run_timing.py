"""Run timing, artifact blob and group run view tests."""

from __future__ import annotations

import datetime as dt
import io

import pytest

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.domain.ids import runner_output_blob_id


def _t0() -> dt.datetime:
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    return (now - dt.timedelta(hours=48)).replace(microsecond=0)


async def test_run_summaries_attach_event_timing() -> None:
    st = await repo.open_test()
    try:
        t0 = _t0()

        def at(delta: dt.timedelta) -> dt.datetime:
            return t0 + delta

        run = models.Run(
            id="run-timed",
            status="succeeded",
            created_at=t0,
            nodes={
                "code": models.NodeRun(
                    node_id="code",
                    status="succeeded",
                    started_at=at(dt.timedelta(hours=24)),
                    finished_at=at(dt.timedelta(hours=24, minutes=5)),
                )
            },
            events=[
                models.RunEvent(
                    id="e0", node_id="code", type="node.started", timestamp=at(dt.timedelta())
                ),
                models.RunEvent(
                    id="e1",
                    node_id="code",
                    type="node.failed",
                    timestamp=at(dt.timedelta(minutes=10)),
                ),
                models.RunEvent(
                    id="e2", type="run.failed", timestamp=at(dt.timedelta(minutes=10))
                ),
                models.RunEvent(
                    id="e3", type="run.resumed", timestamp=at(dt.timedelta(hours=1))
                ),
                models.RunEvent(
                    id="e4",
                    node_id="code",
                    type="node.started",
                    timestamp=at(dt.timedelta(hours=24)),
                ),
                models.RunEvent(
                    id="e5",
                    node_id="code",
                    type="node.succeeded",
                    timestamp=at(dt.timedelta(hours=24, minutes=5)),
                ),
                models.RunEvent(
                    id="e6",
                    type="run.succeeded",
                    timestamp=at(dt.timedelta(hours=24, minutes=5)),
                ),
            ],
        )
        await st.runs.put_run(run)
        runs = await st.runs.run_summaries()
        assert runs is not None
        assert len(runs) == 1
        timing = runs[0].timing
        assert timing is not None
        assert timing.execution_ms == int(dt.timedelta(minutes=15).total_seconds() * 1000)
        assert timing.wall_ms == int(
            dt.timedelta(hours=24, minutes=5).total_seconds() * 1000
        )
        assert repo.run_execution_duration(runs[0]) == timing.execution_ms
        view = await st.runs.run_view(run.id)
        assert view is not None
        assert view.timing is not None
        assert view.timing.execution_ms == timing.execution_ms
        assert view.timing.wall_ms == timing.wall_ms
    finally:
        await st.close()


async def test_group_run_view_retains_bounded_communication() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(
            id="group-view",
            status="waiting",
            workflow_snapshot=models.WorkflowDefinition(collaboration_mode="group"),
            nodes={},
            events=[
                models.RunEvent(
                    id=f"event-{index}",
                    run_id="group-view",
                    type="group.message",
                    message=str(index),
                )
                for index in range(100)
            ],
        )
        await st.runs.put_run(run)
        view = await st.runs.run_view(run.id)
        assert view is not None
        assert len(view.events) == 80
        assert view.events[0].message == "20"
        assert view.events[79].message == "99"
    finally:
        await st.close()


async def test_artifact_blob_round_trip_and_replay() -> None:
    st = await repo.open_test()
    try:
        run_id = "upload-run"
        blob_id = runner_output_blob_id("task", "plan.md")
        content = b"a" * (4 << 20) + b"\x00\xff"
        blob = await st.runs.save_artifact_blob(run_id, blob_id, content)
        replayed = await st.runs.save_artifact_blob(run_id, blob_id, b"another body")
        assert replayed == blob
        assert blob.size == len(content)
        async with st.engine.connect() as conn:
            stored, body = await st.runs.open_artifact_blob(conn, run_id, blob_id)
        assert stored.size == len(content)
        assert body == content
        # A second save of identical bytes keeps the original digest.
        again = await st.runs.artifact_blob(run_id, blob_id)
        assert again.sha256 == blob.sha256
    finally:
        await st.close()


class _InterruptedUpload(io.RawIOBase):
    """A body that fails after one full chunk, like a dropped upload."""

    def __init__(self, first: bytes) -> None:
        self._first = first
        self._served = False

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if not self._served:
            self._served = True
            return self._first
        raise EOFError("unexpected EOF")


async def test_artifact_blob_interrupted_upload_restarts_cleanly() -> None:
    st = await repo.open_test()
    try:
        run_id = "upload-run"
        blob_id = runner_output_blob_id("task", "plan.md")
        content = b"a" * (4 << 20) + b"\x00\xff"
        interrupted = _InterruptedUpload(content[: 4 << 20])
        with pytest.raises(EOFError):
            await st.runs.save_artifact_blob(run_id, blob_id, interrupted)
        # The manifest and chunk rows commit together, so a failed upload leaves
        # nothing behind.
        with pytest.raises(LookupError):
            await st.runs.artifact_blob(run_id, blob_id)
        blob = await st.runs.save_artifact_blob(
            run_id, blob_id, io.BytesIO(content)
        )
        assert blob.size == len(content)
        async with st.engine.connect() as conn:
            stored, body = await st.runs.open_artifact_blob(conn, run_id, blob_id)
            with pytest.raises(LookupError):
                await st.runs.open_artifact_blob(conn, run_id, "task/missing.md")
        assert stored == blob
        assert body == content
    finally:
        await st.close()