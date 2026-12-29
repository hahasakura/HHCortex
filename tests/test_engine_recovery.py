"""Recovery, lease and settle tests.

Covers interrupted-run resumption, lease takeover, rework-aware finishing,
orphan cancellation and stale all-sinks-skipped settlement guards.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from hhcortex import repo as repo_mod
from hhcortex.domain.models import (
    NodeRun,
    RepositoryContext,
    Run,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from hhcortex.engine import (
    FINISH_ALL_SINKS_SKIPPED,
    FINISH_FAILED_NODE,
    PIPELINE_FAILED_MESSAGE,
    Engine,
)
from hhcortex.runtime.sandbox_manager import new_manager_with_limit


@asynccontextmanager
async def _recovery_engine() -> AsyncIterator[tuple[Engine, repo_mod.Store]]:
    root = tempfile.mkdtemp(prefix="hhcortex-recovery-")
    store = await repo_mod.open_test()
    engine = Engine(store, new_manager_with_limit(root, 1))
    try:
        yield engine, store
    finally:
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(engine.drain(), timeout=2)
        await store.close()


async def _hold_execute(engine: Engine) -> None:
    """Replace ``execute`` with a hold so started schedulers do not advance."""

    async def hold(ctx: object, run_id: str) -> None:
        try:
            cancelled = getattr(ctx, "cancelled", None)
            while not (callable(cancelled) and cancelled()):
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            pass
        finally:
            engine.clear_running(run_id)

    engine.execute = hold  # type: ignore[method-assign]


def _has_event(run: Run, event_type: str) -> bool:
    return any(ev.type == event_type for ev in run.events or [])


async def _wait_scheduler_tasks(engine: Engine, timeout: float = 15.0) -> None:
    """Await background schedulers started by ``resume`` (test SQLite safety)."""
    tasks = [task for task in list(getattr(engine, "_scheduler_tasks", ()) or ()) if not task.done()]
    if tasks:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
        )


async def test_resume_interrupted_runs_resumes_orphans_and_spares_gated_runs() -> None:
    async with _recovery_engine() as (engine, store):
        now = dt.datetime.now(dt.UTC)
        orphan = Run(
            id="run-orphan",
            workflow_id="wf",
            status="running",
            created_at=now,
            updated_at=now,
            workflow_snapshot=WorkflowDefinition(
                id="wf",
                nodes=[
                    WorkflowNode(id="a", type="command", command="true"),
                    WorkflowNode(id="b", type="command", command="true"),
                ],
                edges=[WorkflowEdge(source="a", target="b", when="success")],
            ),
            nodes={
                "a": NodeRun(node_id="a", status="running"),
                "b": NodeRun(node_id="b", status="pending"),
            },
        )
        gated = Run(
            id="run-gated",
            workflow_id="wf",
            status="waiting",
            created_at=now,
            updated_at=now,
            nodes={"a": NodeRun(node_id="a", status="waiting_approval")},
        )
        done = Run(
            id="run-done",
            workflow_id="wf",
            status="succeeded",
            created_at=now,
            updated_at=now,
            nodes={"a": NodeRun(node_id="a", status="succeeded")},
        )
        for run in (orphan, gated, done):
            await store.runs.put_run(run)
        await _hold_execute(engine)

        resumed = await engine.resume_interrupted_runs()
        assert resumed == ["run-orphan"]

        got = await store.runs.run("run-orphan")
        assert got is not None
        assert got.status == "running"
        assert got.nodes["a"].status == "pending"
        assert got.nodes["b"].status == "pending"
        assert engine.active_run_count() == 1

        still = await store.runs.run("run-gated")
        assert still is not None and still.status == "waiting"
        finished = await store.runs.run("run-done")
        assert finished is not None and finished.status == "succeeded"

        engine.stop_run_scheduler("run-orphan")
        await asyncio.sleep(0.05)


async def test_resume_interrupted_runs_settles_completed_graph() -> None:
    async with _recovery_engine() as (engine, store):
        engine.configure_execution("worker", "host", 1, True)
        wf = WorkflowDefinition(
            id="wf-stuck",
            name="stuck",
            nodes=[
                WorkflowNode(id="analyze", name="analyze"),
                WorkflowNode(id="close", name="close"),
            ],
        )
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-stuck-complete",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="running",
            owner_instance_id="dead-worker",
            lease_until=now - dt.timedelta(minutes=1),
            generation=3,
            nodes={
                "analyze": NodeRun(node_id="analyze", status="succeeded"),
                "close": NodeRun(node_id="close", status="succeeded"),
            },
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)

        assert await engine.resume_interrupted_runs() == []
        got = await store.runs.run(run.id)
        assert got is not None
        assert got.status == "succeeded"
        assert _has_event(got, "run.succeeded")


async def test_resume_interrupted_runs_leaves_scheduled_integrate_to_the_owner() -> None:
    async with _recovery_engine() as (engine, store):
        engine.configure_execution("worker", "host", 60, True)
        wf = WorkflowDefinition(
            id="wf-align",
            name="align",
            nodes=[
                WorkflowNode(id="resolve", name="resolve"),
                WorkflowNode(id="verify", name="verify"),
            ],
        )
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-align-open",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="running",
            owner_instance_id="worker",
            lease_until=now + dt.timedelta(minutes=1),
            generation=2,
            execution_context=TelemetryContext(schedule_job_id="job-align"),
            repository=RepositoryContext(
                repository_id="skillhub",
                work_branch="agentflow/align-default",
                integrate_branch="agentflow/integration",
            ),
            nodes={
                "resolve": NodeRun(node_id="resolve", status="succeeded"),
                "verify": NodeRun(node_id="verify", status="succeeded"),
            },
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)

        assert await engine.resume_interrupted_runs() == []
        got = await store.runs.run(run.id)
        assert got is not None
        assert got.status == "running"
        assert not _has_event(got, "run.succeeded")


async def test_resume_interrupted_runs_resumes_scheduled_run_so_integrate_can_finish() -> None:
    async with _recovery_engine() as (engine, store):
        engine.configure_execution("worker", "host", 60, True)
        wf = WorkflowDefinition(
            id="wf-align-orphan",
            name="align",
            nodes=[
                WorkflowNode(id="resolve", name="resolve"),
                WorkflowNode(id="verify", name="verify"),
            ],
        )
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-align-orphan",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="running",
            owner_instance_id="dead-worker",
            lease_until=now - dt.timedelta(minutes=1),
            generation=1,
            execution_context=TelemetryContext(schedule_job_id="job-align"),
            repository=RepositoryContext(
                repository_id="skillhub",
                work_branch="agentflow/align-default",
                integrate_branch="agentflow/integration",
            ),
            nodes={
                "resolve": NodeRun(node_id="resolve", status="succeeded"),
                "verify": NodeRun(node_id="verify", status="succeeded"),
            },
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)

        resumed = await engine.resume_interrupted_runs()
        assert resumed == [run.id]
        await _wait_scheduler_tasks(engine)

        got = await store.runs.run(run.id)
        assert got is not None
        assert got.status == "failed"
        assert any(
            ev.type == "run.failed" and "合入 integration" in (ev.message or "")
            for ev in got.events or []
        ), [(ev.type, ev.message) for ev in got.events or []]


async def test_finish_at_keeps_rewound_run_alive() -> None:
    async with _recovery_engine() as (engine, store):
        engine.configure_execution("worker", "host", 60, True)
        wf = WorkflowDefinition(
            id="wf-rework",
            sandbox_profile_id="test-native",
            nodes=[
                WorkflowNode(id="fix", name="fix"),
                WorkflowNode(
                    id="verify", name="verify", on_failure="reject", reject_to="fix"
                ),
            ],
            edges=[WorkflowEdge(source="fix", target="verify")],
        )
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-rewound",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="running",
            nodes={
                "fix": NodeRun(node_id="fix", status="pending", rework_count=1),
                "verify": NodeRun(node_id="verify", status="pending"),
            },
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)

        owned = await engine.acquire_lease(run)
        await engine.finish_at_reason(
            run.id,
            owned.generation,
            "failed",
            PIPELINE_FAILED_MESSAGE,
            FINISH_FAILED_NODE,
        )
        got = await store.runs.run(run.id)
        assert got is not None
        assert got.status == "running"
        assert not _has_event(got, "run.failed")


async def test_finish_at_fails_when_a_node_is_still_failed() -> None:
    async with _recovery_engine() as (engine, store):
        engine.configure_execution("worker", "host", 60, True)
        wf = WorkflowDefinition(
            id="wf-still-failed",
            sandbox_profile_id="test-native",
            nodes=[
                WorkflowNode(id="fix", name="fix"),
                WorkflowNode(id="verify", name="verify"),
                WorkflowNode(id="close", name="close"),
            ],
            edges=[
                WorkflowEdge(source="fix", target="verify"),
                WorkflowEdge(source="verify", target="close"),
            ],
        )
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-still-failed",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="running",
            nodes={
                "fix": NodeRun(node_id="fix", status="succeeded"),
                "verify": NodeRun(node_id="verify", status="failed"),
                "close": NodeRun(node_id="close", status="pending"),
            },
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)

        owned = await engine.acquire_lease(run)
        await engine.finish_at_reason(
            run.id,
            owned.generation,
            "failed",
            PIPELINE_FAILED_MESSAGE,
            FINISH_FAILED_NODE,
        )
        got = await store.runs.run(run.id)
        assert got is not None
        assert got.status == "failed"


async def test_finish_interrupted_settles_completed_graph_instead_of_parking() -> None:
    async with _recovery_engine() as (engine, store):
        engine.configure_execution("owner", "host", 1, True)
        wf = WorkflowDefinition(
            id="wf-drain",
            nodes=[WorkflowNode(id="close", name="close")],
        )
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-drain-complete",
            workflow_id=wf.id,
            workflow_snapshot=wf,
            status="running",
            nodes={"close": NodeRun(node_id="close", status="succeeded")},
            created_at=now,
            updated_at=now,
        )
        await store.runs.put_run(run)

        owned = await engine.acquire_lease(run)
        await engine.finish_interrupted_at(run.id, owned.generation)
        got = await store.runs.run(run.id)
        assert got is not None
        assert got.status == "succeeded"


async def test_cancel_settles_orphaned_run_without_scheduler() -> None:
    async with _recovery_engine() as (engine, store):
        now = dt.datetime.now(dt.UTC)
        await store.runs.put_run(
            Run(
                id="run-stale",
                workflow_id="wf",
                status="running",
                created_at=now,
                updated_at=now,
                nodes={"a": NodeRun(node_id="a", status="running")},
            )
        )
        await engine.cancel("run-stale")
        got = await store.runs.run("run-stale")
        assert got is not None
        assert got.status == "cancelled"

        with pytest.raises(RuntimeError):
            await engine.cancel("run-stale")
        with pytest.raises(RuntimeError):
            await engine.cancel("run-missing")


async def test_resume_interrupted_runs_skips_unexpired_lease() -> None:
    async with _recovery_engine() as (engine, store):
        engine.configure_execution("instance-b", "host-b", 1, True)
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-live-owner",
            workflow_id="wf",
            status="running",
            created_at=now,
            updated_at=now,
            nodes={"a": NodeRun(node_id="a", status="running")},
        )
        await store.runs.put_run(run)
        await store.runs.try_acquire_run_lease(
            run.id, "instance-a", 0, dt.timedelta(seconds=1)
        )

        assert await engine.resume_interrupted_runs() == []
        got = await store.runs.run_state(run.id)
        assert got is not None
        assert got.owner_instance_id == "instance-a"
        assert got.nodes["a"].status == "running"


async def test_resume_interrupted_runs_takes_expired_lease_and_bumps_generation() -> None:
    async with _recovery_engine() as (engine, store):
        engine.configure_execution("instance-b", "host-b", 1, True)
        now = dt.datetime.now(dt.UTC)
        run = Run(
            id="run-expired-owner",
            workflow_id="wf",
            status="running",
            created_at=now,
            updated_at=now,
            nodes={
                "running": NodeRun(
                    node_id="running",
                    status="running",
                    attempt=4,
                    started_at=now,
                    session_id="sess-running",
                ),
                "input": NodeRun(node_id="input", status="pending_input"),
                "gate": NodeRun(node_id="gate", status="waiting_approval"),
            },
        )
        await store.runs.put_run(run)
        await store.runs.try_acquire_run_lease(
            run.id, "instance-a", 0, dt.timedelta(milliseconds=10)
        )
        await asyncio.sleep(0.02)
        await _hold_execute(engine)

        resumed = await engine.resume_interrupted_runs()
        assert resumed == [run.id]
        got = await store.runs.run_state(run.id)
        assert got is not None
        assert got.generation == 2
        assert got.owner_instance_id in ("", "instance-b")
        assert got.nodes["running"].status != "running"
        assert got.nodes["input"].status != "pending_input"
        assert got.nodes["gate"].status == "waiting_approval"
        assert got.nodes["running"].attempt == 4
        assert got.nodes["running"].resume_session_id == "sess-running"
        engine.stop_run_scheduler(run.id)


async def test_all_sinks_skipped_finish_uses_reason_and_rechecks_graph() -> None:
    cases = [
        ("still skipped", "skipped", "failed"),
        ("restarted", "pending", "running"),
        ("now succeeded", "succeeded", "running"),
    ]
    for _name, sink_status, want_status in cases:
        async with _recovery_engine() as (engine, store):
            engine.configure_execution("worker", "host", 60, True)
            wf = WorkflowDefinition(
                id="wf",
                nodes=[
                    WorkflowNode(id="source"),
                    WorkflowNode(id="sink"),
                ],
                edges=[WorkflowEdge(source="source", target="sink")],
            )
            now = dt.datetime.now(dt.UTC)
            run = Run(
                id="sink-" + sink_status,
                workflow_snapshot=wf,
                status="running",
                nodes={
                    "source": NodeRun(node_id="source", status="succeeded"),
                    "sink": NodeRun(node_id="sink", status=sink_status),
                },
                created_at=now,
                updated_at=now,
            )
            await store.runs.put_run(run)
            owned = await engine.acquire_lease(run)
            scheduler_cancelled = {"value": False}

            def cancel_scheduler(
                flag: dict[str, bool] = scheduler_cancelled,
            ) -> None:
                flag["value"] = True

            with engine.mu:
                engine.running[run.id] = cancel_scheduler
            try:
                await engine.finish_at_reason(
                    run.id,
                    owned.generation,
                    "failed",
                    "alternate display text",
                    FINISH_ALL_SINKS_SKIPPED,
                )
                if want_status == "running":
                    assert scheduler_cancelled["value"] is False
            finally:
                with engine.mu:
                    engine.running.pop(run.id, None)
            got = await store.runs.run_state(run.id)
            assert got is not None
            assert got.status == want_status
