"""Run admission queue, limit and FIFO tests."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.repo._db import json_text, time_ptr

PROJECT_RUN_LIMIT = constants.DefaultRunnerRunLimit


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _admission_run(run_id: str, project: str) -> models.Run:
    return models.Run(
        id=run_id,
        status="running",
        created_at=_now(),
        execution_context=models.TelemetryContext(project_id=project),
        nodes={},
    )


def _personal_run(run_id: str, project: str, runner_id: str) -> models.Run:
    run = _admission_run(run_id, project)
    run.execution_context.execution_runner_id = runner_id
    return run


def _auto_admission_run(run_id: str, project: str, user_id: int) -> models.Run:
    run = _admission_run(run_id, project)
    run.execution_context.responsible_user_id = user_id
    run.execution_context.execution_pool = constants.ExecutionPoolProjectAuto
    run.nodes["work"] = models.NodeRun(node_id="work", status="pending")
    return run


def _auto_admission_plan(
    run: models.Run, target: str, runner: models.Runner | None = None
) -> tuple[repo.AutoAssignPlan, bool]:
    # TelemetryContext is treated as a value object; copy it so the queued run
    # keeps its unbound project-auto pool.
    context = copy.deepcopy(run.execution_context)
    context.execution_mode = constants.ExecutionModeCloud
    if runner is not None:
        context.execution_runner_id = runner.id
        context.execution_mode = constants.ExecutionModeRunner
        context.runner_workspace_layout = constants.RunnerWorkspaceLayoutShared
    return (
        repo.AutoAssignPlan(
            execution_context=context,
            event_message="bound to " + target,
            executor_defaults={"work": models.AssistantDefaults(executor="codex")},
        ),
        True,
    )


async def _insert_run(
    st: repo.MysqlStore,
    run_id: str,
    *,
    status: str = "running",
    admission_state: str | None = None,
    revision: int = 0,
    updated_at: dt.datetime | None = None,
    cleaned_at: dt.datetime | None = None,
    execution_context: models.TelemetryContext | None = None,
    kind: str | None = None,
    workflow_id: str | None = None,
    quota_bucket: str | None = None,
    quota_exempt: bool | None = None,
    queue_entered_at: dt.datetime | None = None,
) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runs (id, status, admission_state, revision, "
                "updated_at, workspace_cleaned_at, execution_context, kind, "
                "workflow_id, quota_bucket, quota_exempt, queue_entered_at) "
                "VALUES (:id, :status, :admission_state, :revision, :updated_at, "
                ":cleaned_at, :execution_context, :kind, :workflow_id, "
                ":quota_bucket, :quota_exempt, :queue_entered_at)"
            ),
            {
                "id": run_id,
                "status": status,
                "admission_state": admission_state,
                "revision": revision,
                "updated_at": time_ptr(updated_at) if updated_at else None,
                "cleaned_at": time_ptr(cleaned_at) if cleaned_at else None,
                "execution_context": json_text(execution_context or models.TelemetryContext()),
                "kind": kind,
                "workflow_id": workflow_id,
                "quota_bucket": quota_bucket,
                "quota_exempt": quota_exempt,
                "queue_entered_at": time_ptr(queue_entered_at) if queue_entered_at else None,
            },
        )


async def _occupied(st: repo.MysqlStore, key: str) -> int:
    async with st.engine.connect() as conn:
        return await st.runs._scope(conn).occupied(key, "")


async def _lock_rows(st: repo.MysqlStore) -> list[str]:
    async with st.engine.connect() as conn:
        rows = (
            await conn.execute(text("SELECT id FROM run_admission_locks ORDER BY id"))
        ).all()
    return [str(row[0]) for row in rows]


async def _status(st: repo.MysqlStore, run_id: str) -> str:
    run = await st.runs.run_state(run_id)
    assert run is not None
    return run.status


async def test_released_outcomes_free_slots_and_rejoin_the_queue() -> None:
    st = await repo.open_test()
    try:
        project = "reclaimed"
        for outcome in ("failed", "waiting", "cancelled"):
            run = _admission_run(outcome, project)
            await st.runs.put_run(run)
            loaded = await st.runs.run_state(run.id)
            assert loaded is not None
            loaded.status = outcome
            loaded.workspace_cleaned_at = _now()
            await st.runs.put_run(loaded)
            assert await st.runs.release_cleaned_run_admission(run.id, "") is True
        assert await _occupied(st, repo.PlatformAdmissionBucketKey) == 0
        for index in range(PROJECT_RUN_LIMIT):
            await st.runs.put_run(_admission_run(f"holder-{index}", project))
        first = _admission_run("first", project)
        await st.runs.put_run(first)
        for run_id in ("failed", "waiting", "cancelled"):
            loaded = await st.runs.run_state(run_id)
            assert loaded is not None
            assert await st.runs.run_would_queue_on_admission(loaded) is True
            loaded.status = "running"
            loaded.events.append(models.RunEvent(type="control.decision"))
            await st.runs.put_run(loaded)
            got = await st.runs.run_state(run_id)
            assert got is not None
            assert got.status == "queued"
            assert got.admission_state == "queued"
            assert got.queue_entered_at is not None
            assert got.workspace_cleaned_at is not None
            assert len(got.events) == 2
            assert got.events[0].type == "control.decision"
            assert got.events[1].type == "run.queued"
            assert got.events[1].message == repo.queued_message(
                repo.PlatformAdmissionBucketKey
            )
        holder = await st.runs.run_state("holder-0")
        assert holder is not None
        holder.status = "succeeded"
        await st.runs.put_run(holder)
        holder = await st.runs.run_state("holder-0")
        assert holder is not None
        assert await st.runs.run_would_queue_on_admission(holder) is True
        assert await st.runs.promote_queued_runs() == [first.id]
    finally:
        await st.close()


async def test_release_cleaned_run_admission_guards_and_idempotency() -> None:
    st = await repo.open_test()
    try:
        now = _now().replace(microsecond=0)
        cases = [
            ("running", "running", "held", True, False),
            ("queued", "queued", "queued", True, False),
            ("uncleaned", "waiting", "held", False, False),
            ("unstarted", "cancelled", "unstarted", True, False),
            ("already-released", "waiting", "released", False, False),
            ("cleaned", "waiting", "held", True, True),
            ("legacy", "cancelled", "", True, True),
        ]
        for run_id, status, admission, cleaned, want_release in cases:
            await _insert_run(
                st,
                run_id,
                status=status,
                admission_state=admission or None,
                revision=7,
                updated_at=now,
                cleaned_at=now if cleaned else None,
            )
            if run_id == "legacy":
                async with st.engine.begin() as conn:
                    await conn.execute(
                        text("UPDATE runs SET admission_state = NULL WHERE id = :id"),
                        {"id": run_id},
                    )
            released = await st.runs.release_cleaned_run_admission(run_id, "reclaimed")
            assert released is want_release
            assert await st.runs.release_cleaned_run_admission(run_id, "duplicate") is False
            run = await st.runs.run_state(run_id)
            assert run is not None
            assert run.updated_at == now
            assert run.status == status
            if want_release:
                assert run.admission_state == "released"
                assert run.revision == 8
                assert len(run.events) == 1
                assert run.events[0].type == "workspace.reclaimed"
                assert run.events[0].message == "reclaimed"
            else:
                assert run.admission_state == (admission or None)
                assert run.revision == 7
                assert len(run.events) == 0
        child = _admission_run("child-of-released", "project")
        child.execution_context.parent_run_id = "already-released"
        with pytest.raises(ValueError, match="父流程尚未获得运行名额"):
            await st.runs.put_run(child)
        assert await _lock_rows(st) == []
    finally:
        await st.close()


async def test_platform_run_admission_concurrent_across_projects() -> None:
    # The SQLite test store pins a single connection, so concurrent readers
    # serialize. Aiosqlite gives each session its own connection and would let
    # all 24 readers see an empty bucket, so the local run keeps the same
    # admission order sequentially; the real race is covered on MySQL.
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if dsn:
        st = await repo.open_store(dsn)
        await _truncate_runs(st)
        concurrent = True
    else:
        st = await repo.open_test()
        concurrent = False
    try:

        async def put(index: int) -> None:
            run = _admission_run(f"parallel-{index:02d}", f"p-{index % 3}")
            if concurrent:
                # A deadlock victim is retried by the caller, as production does;
                # 24 writers on one gate row makes victims common.
                await repo.retry_deadlock(lambda: st.runs.put_run(run), attempts=25)
            else:
                await st.runs.put_run(run)

        if concurrent:
            results = await asyncio.gather(
                *(put(index) for index in range(24)), return_exceptions=True
            )
            failures = [item for item in results if isinstance(item, BaseException)]
            assert failures == []
        else:
            for index in range(24):
                await put(index)
        runs = [run for run in await st.runs.runs() if run.id.startswith("parallel-")]
        running = sum(1 for run in runs if run.status == "running")
        queued = sum(1 for run in runs if run.status == "queued")
        assert (running, queued) == (10, 14)
        await st.runs.put_run(_admission_run("other", "other"))
        assert await _status(st, "other") == "queued"
    finally:
        await st.close()


async def _truncate_runs(st: repo.MysqlStore) -> None:
    """Give the shared MySQL test database the isolation open_test() has."""
    async with st.engine.begin() as conn:
        for table in (
            "run_events",
            "run_logs",
            "run_telemetry",
            "run_nodes",
            "run_artifacts",
            "run_admission_locks",
            "runs",
        ):
            await conn.execute(text(f"DELETE FROM {table}"))


async def test_project_run_admission_retains_all_started_outcomes() -> None:
    st = await repo.open_test()
    try:
        outcomes = ("failed", "waiting", "cancelled")
        for index in range(10):
            run = _admission_run(f"held-{index}", "p")
            await st.runs.put_run(run)
            loaded = await st.runs.run_state(run.id)
            assert loaded is not None
            loaded.status = outcomes[index % 3]
            await st.runs.put_run(loaded)
        await st.runs.put_run(_admission_run("first-queued", "p"))
        await st.runs.put_run(_admission_run("second-queued", "p"))
        assert await st.runs.promote_queued_runs() == []
        held = await st.runs.run_state("held-0")
        assert held is not None
        held.status = "succeeded"
        await st.runs.put_run(held)
        await st.runs.put_run(_admission_run("no-insert-ahead", "p"))
        assert await st.runs.promote_queued_runs() == ["first-queued"]
        assert await st.runs.cancel_queued_run("second-queued") is True
        cancelled = await st.runs.run_state("second-queued")
        assert cancelled is not None
        assert cancelled.admission_state == "unstarted"
        cancelled.status = "running"
        await st.runs.put_run(cancelled)
        replayed = await st.runs.run_state("second-queued")
        assert replayed is not None
        assert replayed.status == "queued"
    finally:
        await st.close()


async def test_project_run_admission_personal_runner_child_and_empty_project() -> None:
    st = await repo.open_test()
    try:
        await st.runners.put_runner(models.Runner(id="personal", owner_user_id=7))
        await st.runners.set_runner_run_limit("personal", 0)
        for index in range(12):
            run = _admission_run(f"personal-{index}", "")
            run.execution_context.execution_runner_id = "personal"
            await st.runs.put_run(run)
            got = await st.runs.run_state(run.id)
            assert got is not None
            assert got.status == "running"
            assert got.concurrency_exempt is True
        for index in range(10):
            await st.runs.put_run(_admission_run(f"empty-{index}", ""))
        child = _admission_run("child", "")
        child.execution_context.parent_run_id = "empty-0"
        await st.runs.put_run(child)
        assert await _status(st, child.id) == "running"
        await st.runs.put_run(_admission_run("empty-eleventh", ""))
        assert await _status(st, "empty-eleventh") == "queued"
    finally:
        await st.close()


async def test_project_run_admission_legacy_over_limit_and_successful_replay() -> None:
    st = await repo.open_test()
    try:
        for index in range(12):
            await _insert_run(
                st,
                f"legacy-{index}",
                status="failed",
                execution_context=models.TelemetryContext(project_id="p"),
            )
        await st.runs.put_run(_admission_run("new", "p"))
        assert await _status(st, "new") == "queued"
        legacy = await st.runs.run_state("legacy-0")
        assert legacy is not None
        legacy.status = "running"
        await st.runs.put_run(legacy)
        assert await _status(st, "legacy-0") == "running"
        good = _admission_run("successful", "p")
        good.status = "succeeded"
        await st.runs.put_run(good)
        good = await st.runs.run_state("successful")
        assert good is not None
        good.status = "running"
        await st.runs.put_run(good)
        assert await _status(st, "successful") == "queued"
    finally:
        await st.close()


async def test_personal_runner_run_limit() -> None:
    st = await repo.open_test()
    try:
        for runner_id in ("laptop", "desktop"):
            await st.runners.put_runner(models.Runner(id=runner_id, owner_user_id=7))
        await st.runners.set_runner_run_limit("laptop", 2)
        # Re-registration and heartbeats rewrite the runner row; the user's limit must survive.
        await st.runners.put_runner(
            models.Runner(
                id="laptop",
                owner_user_id=7,
                max_concurrency=4,
                status=constants.RunnerStatusOnline,
            )
        )
        laptop = await st.runners.runner("laptop")
        assert laptop is not None
        assert laptop.run_limit == 2
        with pytest.raises(ValueError):
            await st.runners.set_runner_run_limit("laptop", -1)
        with pytest.raises(repo.RunnerNotFoundError):
            await st.runners.set_runner_run_limit("missing", 3)

        # Fill the global platform bucket: personal machine runs must not be blocked by it.
        for index in range(PROJECT_RUN_LIMIT):
            await st.runs.put_run(_admission_run(f"cloud-{index}", "p"))
        for run_id in ("lap-1", "lap-2", "lap-3", "lap-4"):
            await st.runs.put_run(_personal_run(run_id, "p", "laptop"))
        assert [
            await _status(st, run_id) for run_id in ("lap-1", "lap-2", "lap-3", "lap-4")
        ] == ["running", "running", "queued", "queued"]
        assert repo.queued_message("runner:laptop") == "等待执行机器可用运行名额"
        assert repo.queued_message(repo.PlatformAdmissionBucketKey) == (
            "等待平台执行机器可用运行名额"
        )
        assert repo.queued_message("project-auto:p") == "等待项目内可用执行机器名额"
        # Both projects use the desktop's ten default slots, independently of cloud and laptop.
        projects = ["p", "q"]
        for index in range(11):
            run_id = f"desk-{index}"
            await st.runs.put_run(
                _personal_run(run_id, projects[index % len(projects)], "desktop")
            )
            want = "queued" if index == 10 else "running"
            assert await _status(st, run_id) == want
        # Personal runs use only the machine bucket.
        await st.runs.put_run(_admission_run("cloud-extra", "p"))
        assert await _status(st, "cloud-extra") == "queued"
        cloud = await st.runs.run_state("cloud-0")
        assert cloud is not None
        cloud.status = "succeeded"
        await st.runs.put_run(cloud)
        assert await st.runs.promote_queued_runs() == ["cloud-extra"]
        # Failed personal runs keep their slot; success releases it in FIFO order.
        lap = await st.runs.run_state("lap-1")
        assert lap is not None
        lap.status = "failed"
        await st.runs.put_run(lap)
        assert await st.runs.promote_queued_runs() == []
        lap = await st.runs.run_state("lap-2")
        assert lap is not None
        lap.status = "succeeded"
        await st.runs.put_run(lap)
        assert await st.runs.promote_queued_runs() == ["lap-3"]
        # Clearing the limit releases the remaining queue on the next pass.
        await st.runners.set_runner_run_limit("laptop", 0)
        laptop = await st.runners.runner("laptop")
        assert laptop is not None
        assert laptop.run_limit == 0
        assert await st.runs.promote_queued_runs() == ["lap-4"]
        await st.runners.set_runner_run_limit("desktop", 250)
        assert await st.runs.promote_queued_runs() == ["desk-10"]
    finally:
        await st.close()


async def test_admission_locks_only_when_claiming_and_persists_bucket() -> None:
    st = await repo.open_test()
    try:
        owner_id = 7
        await _insert_runner(st, "free", owner_id)
        # An existing unlimited machine has a NULL limit and keeps it on re-registration.
        await st.runners.put_runner(models.Runner(id="free", owner_user_id=owner_id))
        await st.runs.put_run(_admission_run("p1", "alpha"))
        await st.runs.put_run(_personal_run("mine", "alpha", "free"))
        assert await _lock_rows(st) == ["platform", "runner:free"]
        # Progress/terminal writes of an admitted run never touch a bucket lock.
        async with st.engine.begin() as conn:
            await conn.execute(text("DELETE FROM run_admission_locks"))
        run = await st.runs.run_state("p1")
        assert run is not None
        for status in ("waiting", "failed", "succeeded"):
            run.status = status
            await st.runs.put_run(run)
            loaded = await st.runs.run_state("p1")
            assert loaded is not None
            run = loaded
        assert await _lock_rows(st) == []
        async with st.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT id, quota_bucket FROM runs ORDER BY id")
                )
            ).all()
        buckets = {str(row[0]): row[1] for row in rows}
        assert buckets["p1"] == repo.PlatformAdmissionBucketKey
        assert buckets["mine"] == "runner:free"
    finally:
        await st.close()


async def _insert_runner(
    st: repo.MysqlStore, runner_id: str, owner_id: int, *, run_limit: int | None = None
) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO runners (id, owner_user_id, run_limit) "
                "VALUES (:id, :owner, :run_limit)"
            ),
            {"id": runner_id, "owner": owner_id, "run_limit": run_limit},
        )


async def test_admission_counts_legacy_rows_without_bucket() -> None:
    st = await repo.open_test()
    try:
        await st.issues.put_issue(
            models.Issue(id="legacy-issue", project_id="beta", title="t", status="todo")
        )
        # Rows written by the previous binary: no quota columns at all. Half carry
        # the project only through the linked issue.
        for index in range(PROJECT_RUN_LIMIT):
            context = models.TelemetryContext(project_id="beta")
            if index % 2 == 1:
                context = models.TelemetryContext(issue_id="legacy-issue")
            await _insert_run(st, f"old-{index}", status="waiting", execution_context=context)
        await st.runs.put_run(_admission_run("new-beta", "beta"))
        assert await _status(st, "new-beta") == "queued"
        await st.runs.put_run(_admission_run("new-gamma", "gamma"))
        assert await _status(st, "new-gamma") == "queued"
    finally:
        await st.close()


async def test_platform_admission_settings_legacy_fifo_and_loads() -> None:
    st = await repo.open_test()
    try:
        await st.runners.put_runner(models.Runner(id="isolated", owner_user_id=7))
        async with st.engine.connect() as conn:
            count = (
                await conn.execute(text("SELECT COUNT(*) FROM platform_runner_settings"))
            ).scalar()
        assert int(count or 0) == 0
        assert await st.runners.platform_runner_run_limit() == constants.DefaultRunnerRunLimit
        with pytest.raises(ValueError):
            await st.runners.set_platform_runner_run_limit(-1, 7)
        await st.runners.set_platform_runner_run_limit(2, 7)
        held = [
            _admission_run("active", "one"),
            _admission_run("idle", "two"),
            _personal_run("personal", "one", "isolated"),
        ]
        for run in held:
            await st.runs.put_run(run)
        idle = await st.runs.run_state("idle")
        assert idle is not None
        idle.status = "failed"
        await st.runs.put_run(idle)
        for run in (
            _admission_run("first", "one"),
            _admission_run("second", "two"),
            _admission_run("third", ""),
        ):
            await st.runs.put_run(run)
        now = _now()
        for index, run_id in enumerate(("first", "second", "third")):
            async with st.engine.begin() as conn:
                await conn.execute(
                    text("UPDATE runs SET queue_entered_at = :at WHERE id = :id"),
                    {"at": time_ptr(now + dt.timedelta(seconds=index)), "id": run_id},
                )
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET quota_bucket = 'project:one' "
                    "WHERE id IN ('active', 'first')"
                )
            )
            await conn.execute(
                text(
                    "UPDATE runs SET quota_bucket = NULL, quota_exempt = NULL "
                    "WHERE id IN ('idle', 'personal')"
                )
            )
        await _insert_run(st, "chat", status="running", kind=constants.RunKindWorkspace)
        await _insert_run(
            st,
            "child",
            status="running",
            execution_context=models.TelemetryContext(parent_run_id="active"),
        )
        await _insert_run(
            st, "historical-group", status="waiting", workflow_id=constants.FreeCollaborationWorkflowID
        )
        await _insert_run(st, "released", status="failed", admission_state="released")
        loads = await st.runs.load_snapshots(["isolated", "unused"])
        assert loads[repo.PlatformAdmissionBucketKey] == models.RunnerLoad(
            running_runs=1, occupied_runs=2, queued_runs=3
        )
        assert loads["runner:isolated"] == models.RunnerLoad(
            running_runs=1, occupied_runs=1
        )
        assert loads["runner:unused"] == models.RunnerLoad()
        assert await st.runs.promote_queued_runs() == []
        await st.runners.set_platform_runner_run_limit(3, 8)
        assert await st.runs.promote_queued_runs() == ["first"]
        await st.runners.set_platform_runner_run_limit(0, 9)
        assert await st.runs.promote_queued_runs() == ["second", "third"]
        async with st.engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, run_limit, updated_by, updated_at "
                        "FROM platform_runner_settings"
                    )
                )
            ).first()
        assert row is not None
        assert int(row[0]) == 1
        assert int(row[1]) == 0
        assert int(row[2]) == 9
        assert row[3] is not None
        assert await st.runners.platform_runner_run_limit() == 0
        assert len(await st.runners.runners()) == 1
    finally:
        await st.close()


async def test_auto_assign_admission_try_claim_and_recheck() -> None:
    st = await repo.open_test()
    try:
        project = "claim-project"
        owner = 7
        await st.projects.put_project(
            models.Project(id=project, name=project, owner_id=owner)
        )
        runner = models.Runner(
            id="claim-runner",
            owner_user_id=owner,
            status=constants.RunnerStatusOnline,
            runner_version=constants.RunnerVersionDefaultSelection,
        )
        await st.runners.put_runner(runner)
        key = repo.runner_admission_bucket_key(runner.id)
        run = _auto_admission_run("new", project, owner)
        plan, _ = _auto_admission_plan(run, key, runner)
        run.execution_context = plan.execution_context

        async def admit(want: bool) -> None:
            assert await st.runs.try_admit_run_on_candidate(run, key) is want

        await admit(False)
        await st.runners.set_runner_shared_projects(runner.id, owner, [project])
        runner.status = constants.RunnerStatusOffline
        await st.runners.put_runner(runner)
        await admit(False)
        runner.status = constants.RunnerStatusOnline
        await st.runners.put_runner(runner)
        await st.runners.set_runner_run_limit(runner.id, 1)
        for run_id in ("holding", "fixed-queued"):
            await st.runs.put_run(_personal_run(run_id, project, runner.id))
        await admit(False)
        released = await st.runs.run_state("holding")
        assert released is not None
        released.status = "succeeded"
        await st.runs.put_run(released)
        await admit(False)
        assert await st.runs.cancel_queued_run("fixed-queued") is True
        await admit(True)
        bound = await st.runs.run_state(run.id)
        assert bound is not None
        assert bound.status == "running"
        assert bound.admission_state == "held"
        assert bound.concurrency_exempt is True
        assert len(bound.events) == 1
        assert bound.events[0].type == "execution.bound"
        assert bound.nodes["work"].status == "pending"
        bound.execution_context.execution_runner_id = "changed"
        bound.execution_context.execution_mode = "cloud"
        bound.execution_context.execution_pool = ""
        bound.status = "failed"
        await st.runs.put_run(bound)
        frozen = await st.runs.run_state(run.id)
        assert frozen is not None
        assert frozen.execution_context.execution_runner_id == runner.id
        assert frozen.execution_context.execution_mode == constants.ExecutionModeRunner
        assert (
            frozen.execution_context.execution_pool
            == constants.ExecutionPoolProjectAuto
        )
        assert repo.run_admission_bucket_key(frozen) == key
    finally:
        await st.close()


async def test_auto_assign_admission_skips_incompatible_queue_pages_and_cancellation() -> None:
    st = await repo.open_test()
    try:
        project = "elastic"
        await st.projects.put_project(
            models.Project(id=project, name=project, owner_id=5)
        )
        for index in range(repo.AUTO_QUEUE_PAGE_SIZE + 2):
            await st.runs.enqueue_project_auto_run(
                _auto_admission_run(f"auto-{index:02d}", project, 5)
            )
        assert await st.runs.promote_queued_runs() == []

        async def evaluate(
            run: models.Run, target: str, runner: models.Runner | None
        ) -> tuple[repo.AutoAssignPlan, bool]:
            if run.id == "auto-20":
                assert await st.runs.cancel_queued_run(run.id) is True
            elif run.id == "auto-21":
                return _auto_admission_plan(run, target, runner)
            return repo.AutoAssignPlan(), False

        evaluator = repo.AutoAssignEvaluator(evaluate_auto_run=evaluate)
        assert await st.runs.promote_queued_runs_with_auto(evaluator) == ["auto-21"]
        promoted = await st.runs.run_state("auto-21")
        assert promoted is not None
        assert promoted.execution_context.execution_mode == "cloud"
        assert not promoted.concurrency_exempt
        assert (
            promoted.workflow_snapshot.executor_defaults["work"].executor == "codex"
        )
        assert [event.type for event in promoted.events] == [
            "run.queued",
            "execution.bound",
            "run.started",
        ]
        cancelled = await st.runs.run_state("auto-20")
        assert cancelled is not None
        assert cancelled.status == "cancelled"
        assert cancelled.admission_state == "unstarted"
    finally:
        await st.close()


async def test_auto_assign_admission_batch_keeps_fifo_when_limit_is_cleared() -> None:
    st = await repo.open_test()
    try:
        project = "large-fifo"
        await st.projects.put_project(
            models.Project(id=project, name=project, owner_id=5)
        )
        for index in range(repo.AUTO_QUEUE_PAGE_SIZE + 1):
            await st.runs.enqueue_project_auto_run(
                _auto_admission_run(f"elastic-{index:02d}", project, 5)
            )
        fixed = _admission_run("fixed-after-batch", "elsewhere")
        fixed.status = "queued"
        fixed.admission_state = "queued"
        fixed.queue_entered_at = _now()
        await st.runs.put_run(fixed)
        await st.runners.set_platform_runner_run_limit(0, 5)
        evaluator = repo.AutoAssignEvaluator(evaluate_auto_run=_auto_admission_plan)
        first = await st.runs.promote_queued_runs_with_auto(evaluator)
        assert len(first) == repo.AUTO_QUEUE_PAGE_SIZE
        assert first[0] == "elastic-00"
        assert first[-1] == "elastic-19"
        second = await st.runs.promote_queued_runs_with_auto(evaluator)
        assert second == ["elastic-20", fixed.id]
    finally:
        await st.close()


async def test_conversation_workspaces_do_not_hold_sop_slots() -> None:
    st = await repo.open_test()
    try:
        await _check_conversation_workspaces(st, "p", "")
    finally:
        await st.close()


async def _check_conversation_workspaces(
    st: repo.MysqlStore, project: str, prefix: str
) -> None:
    def build(name: str) -> models.Run:
        return models.Run(
            id=prefix + name,
            status="running",
            created_at=_now(),
            execution_context=models.TelemetryContext(project_id=project),
            nodes={},
        )

    for index in range(PROJECT_RUN_LIMIT + 4):
        group = build(f"chat-workspace-{index:02d}")
        group.kind = constants.RunKindWorkspace
        group.workflow_id = constants.ConversationWorkspaceWorkflowID
        group.status = "waiting"
        await st.runs.put_run(group)
    for index in range(PROJECT_RUN_LIMIT - 1):
        await st.runs.put_run(build(f"sop-{index}"))
        assert await _status(st, prefix + f"sop-{index}") == "running"
    await st.runs.put_run(build("child-sop"))
    # Nine LOOPs plus the independent child fill the ten slots.
    await st.runs.put_run(build("over-limit"))
    assert await _status(st, prefix + "over-limit") == "queued"
    child = await st.runs.run_state(prefix + "child-sop")
    assert child is not None
    child.status = "succeeded"
    await st.runs.put_run(child)
    assert await st.runs.promote_queued_runs() == [prefix + "over-limit"]