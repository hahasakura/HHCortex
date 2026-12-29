"""AGENTFLOW_TEST_MYSQL_DSN must point at a disposable database; these tests share
it with the other MySQL-gated suites and never read AGENTFLOW_MYSQL_DSN.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import os
import secrets

import pytest
from sqlalchemy import bindparam, text

from hhcortex import repo
from hhcortex.domain import constants, models

RUN_CHILD_TABLES = ("run_artifacts", "run_logs", "run_telemetry", "run_events", "run_nodes")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


async def _open_pair() -> tuple[list[repo.MysqlStore], str]:
    dsn = _dsn()
    prefix = "mysql-admit-" + secrets.token_hex(6)
    stores: list[repo.MysqlStore] = []
    for _ in range(2):
        store = await repo.open_store(dsn)
        if not store.is_mysql():
            raise AssertionError("admission acceptance requires the real MySQL dialect")
        stores.append(store)
    await _truncate_runs()
    return stores, prefix


async def _truncate_runs() -> None:
    """Disposable test database: start every scenario from an empty queue."""
    store = await repo.open_store(_dsn())
    try:
        async with store.engine.begin() as conn:
            await conn.execute(text("DELETE FROM run_admission_locks"))
            await conn.execute(text("DELETE FROM platform_runner_settings"))
            for table in RUN_CHILD_TABLES:
                await conn.execute(text(f"DELETE FROM {table}"))
            await conn.execute(text("DELETE FROM runs"))
    finally:
        await store.close()


async def _delete_runs(store: repo.MysqlStore, ids: list[str]) -> None:
    if not ids:
        return
    async with store.engine.begin() as conn:
        for table in RUN_CHILD_TABLES:
            await conn.execute(
                text(f"DELETE FROM {table} WHERE run_id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": ids},
            )
        await conn.execute(
            text("DELETE FROM runs WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": ids},
        )


def _mysql_run(run_id: str, project: str) -> models.Run:
    return models.Run(
        id=run_id,
        status="running",
        created_at=_now(),
        execution_context=models.TelemetryContext(project_id=project),
        nodes={},
    )


def _personal_mysql_run(run_id: str, project: str, runner_id: str) -> models.Run:
    run = _mysql_run(run_id, project)
    run.execution_context.execution_runner_id = runner_id
    return run


def _auto_mysql_run(run_id: str, project: str, user_id: int) -> models.Run:
    run = _mysql_run(run_id, project)
    run.execution_context.responsible_user_id = user_id
    run.execution_context.execution_pool = constants.ExecutionPoolProjectAuto
    run.nodes["work"] = models.NodeRun(node_id="work", status="pending")
    return run


def _auto_mysql_plan(
    run: models.Run, target: str, runner: models.Runner | None = None
) -> tuple[repo.AutoAssignPlan, bool]:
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


async def _state(store: repo.MysqlStore, run_id: str, status: str) -> models.Run:
    run = await store.runs.run_state(run_id)
    assert run is not None
    assert run.status == status
    return run


async def _no_foreign_queue(store: repo.MysqlStore, ids: list[str]) -> None:
    statement = text(
        "SELECT COUNT(*) FROM runs WHERE status = 'queued' AND id NOT IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    async with store.engine.connect() as conn:
        count = (await conn.execute(statement, {"ids": ids})).scalar()
    assert int(count or 0) == 0


async def _promote_concurrently(
    stores: list[repo.MysqlStore], ids: list[str]
) -> list[str]:
    await _no_foreign_queue(stores[0], ids)

    async def promote(store: repo.MysqlStore) -> list[str]:
        return await store.runs.promote_queued_runs()

    promoted: list[str] = []
    for result in await asyncio.gather(*(promote(store) for store in stores)):
        promoted.extend(result)
    return promoted


async def test_mysql_platform_run_admission_concurrent_across_stores() -> None:
    stores, prefix = await _open_pair()
    try:
        total = 24
        ids = [f"{prefix}-run-{index:02d}" for index in range(total + 1)]
        try:
            await asyncio.gather(
                *(
                    stores[index % len(stores)].runs.put_run(
                        _mysql_run(ids[index], f"{prefix}-project-{index % 3}")
                    )
                    for index in range(total)
                )
            )
            for store in stores:
                async with store.engine.connect() as conn:
                    rows = (
                        await conn.execute(
                            text(
                                "SELECT id, status, queue_entered_at, admission_state "
                                "FROM runs WHERE id IN :ids"
                            ).bindparams(bindparam("ids", expanding=True)),
                            {"ids": ids[:total]},
                        )
                    ).all()
                assert len(rows) == total
                running = sum(1 for row in rows if row[1] == "running")
                queued = [row for row in rows if row[1] == "queued"]
                assert running == 10
                assert len(queued) == total - 10
                for row in queued:
                    assert row[2] is not None
                    assert row[3] == "queued"
            await stores[1].runs.put_run(_mysql_run(ids[total], prefix + "-other-project"))
            await _state(stores[0], ids[total], "queued")
        finally:
            await _delete_runs(stores[0], ids)
    finally:
        for store in stores:
            await store.close()


async def test_mysql_project_run_admission_started_outcomes_and_fifo() -> None:
    stores, prefix = await _open_pair()
    try:
        project = prefix + "-project"
        held = [f"{prefix}-held-{index:02d}" for index in range(10)]
        first, second, newcomer = prefix + "-q-z", prefix + "-q-a", prefix + "-q-0"
        ids = [*held, first, second, newcomer]
        try:
            for index, run_id in enumerate(held):
                await stores[index % 2].runs.put_run(_mysql_run(run_id, project))
                run = await _state(stores[(index + 1) % 2], run_id, "running")
                run.status = ("failed", "waiting", "cancelled")[index % 3]
                await stores[(index + 1) % 2].runs.put_run(run)
                run = await _state(stores[index % 2], run_id, run.status)
                assert run.admission_state == "held"
            for run_id in (first, second):
                await stores[1].runs.put_run(_mysql_run(run_id, project))
                await _state(stores[0], run_id, "queued")
                # MySQL stores millisecond precision; queue order must beat reversed IDs.
                await asyncio.sleep(0.01)
            async with stores[0].engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE runs SET quota_bucket = :bucket WHERE id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"bucket": "project:" + project, "ids": [held[0], first]},
                )
            first_run = await _state(stores[0], first, "queued")
            second_run = await _state(stores[1], second, "queued")
            assert first_run.queue_entered_at < second_run.queue_entered_at
            assert await _promote_concurrently(stores, ids) == []
            run = await _state(stores[1], held[0], "failed")
            run.workspace_cleaned_at = _now()
            await stores[1].runs.put_run(run)
            assert await stores[0].runs.release_cleaned_run_admission(run.id, "archived") is True
            run = await _state(stores[1], run.id, "failed")
            assert run.admission_state == "released"
            assert len(run.events) == 1
            assert run.events[0].type == "workspace.reclaimed"
            await stores[0].runs.put_run(_mysql_run(newcomer, project))
            await _state(stores[1], newcomer, "queued")
            for index, expected in enumerate((first, second, newcomer)):
                promoted = await _promote_concurrently(stores, ids)
                assert promoted == [expected]
                run = await _state(stores[1], expected, "running")
                assert run.admission_state == "held"
                if index < 2:
                    run.status = "succeeded"
                    await stores[0].runs.put_run(run)
            run = await _state(stores[1], held[0], "failed")
            run.status = "running"
            await stores[1].runs.put_run(run)
            run = await _state(stores[0], run.id, "queued")
            assert run.admission_state == "queued"
            assert len(run.events) == 2
            assert run.events[1].type == "run.queued"
        finally:
            await _delete_runs(stores[0], ids)
    finally:
        for store in stores:
            await store.close()


async def test_mysql_admission_buckets_do_not_block_each_other() -> None:
    stores, prefix = await _open_pair()
    try:
        runner_id = prefix + "-runner"
        await stores[0].runners.put_runner(
            models.Runner(id=runner_id, owner_user_id=1)
        )
        blocked, other = prefix + "-blocked", prefix + "-other"
        try:
            locked = asyncio.Event()
            release = asyncio.Event()

            async def hold_gate() -> None:
                async with repo.admission_transaction(
                    stores[0].engine, repo.PlatformAdmissionBucketKey
                ):
                    locked.set()
                    await release.wait()

            holder = asyncio.create_task(hold_gate())
            await locked.wait()
            platform_claim = asyncio.create_task(
                stores[1].runs.put_run(_mysql_run(blocked, prefix + "-project"))
            )
            started = dt.datetime.now(dt.UTC)
            await stores[1].runs.put_run(
                _personal_mysql_run(other, prefix + "-project", runner_id)
            )
            elapsed = (dt.datetime.now(dt.UTC) - started).total_seconds()
            assert elapsed < 2
            await _state(stores[0], other, "running")
            done, _ = await asyncio.wait({platform_claim}, timeout=0.3)
            assert done == set()
            release.set()
            await holder
            await platform_claim
            await _state(stores[0], blocked, "running")
        finally:
            await stores[0].runners.deregister_runner(runner_id, _now())
            async with stores[0].engine.begin() as conn:
                await conn.execute(
                    text("DELETE FROM run_admission_locks WHERE id = :id"),
                    {"id": repo.runner_admission_bucket_key(runner_id)},
                )
            await _delete_runs(stores[0], [blocked, other])
    finally:
        for store in stores:
            await store.close()


async def test_mysql_conversation_workspaces_do_not_hold_sop_slots() -> None:
    stores, prefix = await _open_pair()
    project = prefix + "-project"
    tag = prefix + "-"
    ids: list[str] = []

    def build(name: str) -> models.Run:
        run_id = tag + name
        ids.append(run_id)
        return models.Run(
            id=run_id,
            status="running",
            created_at=_now(),
            execution_context=models.TelemetryContext(project_id=project),
            nodes={},
        )

    try:
        for index in range(constants.DefaultRunnerRunLimit + 4):
            group = build(f"chat-workspace-{index:02d}")
            group.kind = constants.RunKindWorkspace
            group.workflow_id = constants.ConversationWorkspaceWorkflowID
            group.status = "waiting"
            await stores[0].runs.put_run(group)
        for index in range(constants.DefaultRunnerRunLimit - 1):
            await stores[0].runs.put_run(build(f"sop-{index}"))
            await _state(stores[0], tag + f"sop-{index}", "running")
        await stores[0].runs.put_run(build("child-sop"))
        await stores[0].runs.put_run(build("over-limit"))
        await _state(stores[0], tag + "over-limit", "queued")
        child = await _state(stores[0], tag + "child-sop", "running")
        child.status = "succeeded"
        await stores[0].runs.put_run(child)
        assert await _promote_concurrently(stores, ids) == [tag + "over-limit"]
    finally:
        await _delete_runs(stores[0], ids)
        for store in stores:
            await store.close()


async def test_mysql_auto_assign_admission_concurrent_across_targets() -> None:
    stores, prefix = await _open_pair()
    store = stores[0]
    limit, total, owner = 3, 32, 7
    projects = [prefix + "-one", prefix + "-two"]
    runner = models.Runner(
        id=prefix + "-shared",
        owner_user_id=owner,
        status=constants.RunnerStatusOnline,
        runner_version=constants.RunnerVersionDefaultSelection,
    )
    shared = repo.runner_admission_bucket_key(runner.id)
    ids = [f"{prefix}-{index:02d}" for index in range(total)]
    try:
        for project_id in projects:
            await store.projects.put_project(
                models.Project(id=project_id, name=project_id, owner_id=owner)
            )
        await store.runners.put_runner(runner)
        await store.runners.set_runner_shared_projects(runner.id, owner, projects)
        await store.runners.set_runner_run_limit(runner.id, limit)
        await store.runners.set_platform_runner_run_limit(limit, owner)
        assert await stores[1].runners.platform_runner_run_limit() == limit

        async def claim(index: int) -> None:
            run = _auto_mysql_run(ids[index], projects[index % len(projects)], owner)
            keys = [repo.PlatformAdmissionBucketKey, shared]
            admitted = False
            for key in (keys[index % 2], keys[(index + 1) % 2]):
                target = runner if key == shared else None
                plan, _ = _auto_mysql_plan(run, key, target)
                bound = copy.deepcopy(run)
                bound.execution_context = plan.execution_context
                if await stores[index % len(stores)].runs.try_admit_run_on_candidate(
                    bound, key
                ):
                    admitted = True
                    break
            if not admitted:
                await stores[index % len(stores)].runs.enqueue_project_auto_run(run)

        await asyncio.gather(*(claim(index) for index in range(total)))

        async def assert_load(platform_limit: int, shared_limit: int) -> None:
            loads = await stores[1].runs.load_snapshots([runner.id])
            assert loads[repo.PlatformAdmissionBucketKey].occupied_runs == platform_limit
            assert loads[shared].occupied_runs == shared_limit

        await assert_load(limit, limit)
        await _no_foreign_queue(store, ids)
        async with store.engine.connect() as conn:
            running = [
                str(row[0])
                for row in (
                    await conn.execute(
                        text(
                            "SELECT id FROM runs WHERE id IN :ids AND status = 'running'"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": ids},
                    )
                ).all()
            ]
        assert len(running) == 2 * limit
        for run_id in running:
            run = await _state(store, run_id, "running")
            run.status = "succeeded"
            await store.runs.put_run(run)
        # Give both machines the same pre-evaluated queue so the conditional
        # update must resolve cross-target races after each gate is taken.
        evaluator = repo.AutoAssignEvaluator(evaluate_auto_run=_auto_mysql_plan)
        queue_keys = [
            repo.PROJECT_AUTO_BUCKET_PREFIX + projects[0],
            repo.PROJECT_AUTO_BUCKET_PREFIX + projects[1],
        ]
        target_keys = [repo.PlatformAdmissionBucketKey, shared]
        pool_plans = await store.runs._plan_auto_runs(
            queue_keys, target_keys[0], None, evaluator
        )
        runner_plans = await store.runs._plan_auto_runs(
            queue_keys, target_keys[1], runner, evaluator
        )
        plans = [pool_plans, runner_plans]

        async def promote(index: int) -> list[str]:
            return await stores[index].runs._promote_bucket(
                target_keys[index], plans[index]
            )

        promoted = list(await asyncio.gather(*(promote(index) for index in range(2))))
        merged = sorted(item for group in promoted for item in group)
        assert len(merged) == 2 * limit
        assert len(set(merged)) == 2 * limit
        await assert_load(limit, limit)
        for run_id in merged:
            run = await _state(store, run_id, "running")
            assert len(run.events) == 3
            assert run.events[1].type == "execution.bound"
            assert run.events[2].type == "run.started"
        await store.runners.set_platform_runner_run_limit(0, owner)
        rest = await stores[1].runs.promote_queued_runs_with_auto(evaluator)
        assert len(rest) == total - 4 * limit
        await assert_load(total - 3 * limit, limit)
    finally:
        await store.runners.deregister_runner(runner.id, _now())
        async with store.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM run_admission_locks WHERE id = :id"),
                {"id": shared},
            )
            await conn.execute(
                text("DELETE FROM platform_runner_settings WHERE id = 1")
            )
            await conn.execute(
                text("DELETE FROM projects WHERE id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ids": projects},
            )
        await _delete_runs(store, ids)
        for item in stores:
            await item.close()