"""Schedule job, execution, statistics and usage tests."""

from __future__ import annotations

import datetime as dt
import os
import time

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.domain.schedule_execution import record_usage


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


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _delete_job(catalog: repo.CatalogRepo, job_id: str) -> None:
    """Cleanup helper: deleting twice is not an error in a test fixture."""
    try:
        await catalog.delete_schedule_job(job_id)
    except LookupError:
        pass


async def test_disable_schedule_job_keeps_edits_saved_meanwhile() -> None:
    st = await repo.open_test()
    catalog = st.catalog
    try:
        job = models.ScheduleJob(
            id="disable-race",
            name="巡检",
            project_id="platform",
            skip_dispatch=True,
            assistant_prompt="p",
            interval_sec=3600,
            enabled=True,
            run_as_user_id=1,
        )
        await catalog.put_schedule_job(job)
        # An edit lands after the stop request read the job.
        edited = models.ScheduleJob.from_wire(job.to_wire())
        edited.name = "巡检 v2"
        edited.assistant_prompt = "p2"
        edited.run_as_user_id = 2
        await catalog.put_schedule_job(edited)

        checked: list[models.ScheduleJob] = []

        def reject(current: models.ScheduleJob) -> bool:
            checked.append(current)
            return False

        with pytest.raises(ValueError, match=repo.ERR_SCHEDULE_JOB_CHANGED):
            await catalog.disable_schedule_job(job.id, reject)
        assert checked and checked[0].assistant_prompt == "p2"
        stored = await catalog.schedule_job(job.id)
        assert stored is not None and stored.enabled is True

        returned = await catalog.disable_schedule_job(job.id, lambda _: True)
        stored = await catalog.schedule_job(job.id)
        assert stored is not None
        assert stored.enabled is False
        assert stored.name == "巡检 v2"
        assert stored.assistant_prompt == "p2"
        assert stored.run_as_user_id == 2
        assert returned.enabled is False and returned.name == "巡检 v2"

        for listed in await catalog.schedule_jobs():
            assert not (listed.id == job.id and listed.enabled)

        with pytest.raises(ValueError, match=repo.ERR_SCHEDULE_JOB_CHANGED):
            await catalog.disable_schedule_job("missing", lambda _: True)
    finally:
        await st.close()


async def test_schedule_job_dispatch_limit_persistence(store: repo.MysqlStore) -> None:
    catalog = store.catalog
    job = models.ScheduleJob(
        id=f"limit-{time.time_ns()}",
        name="触发上限",
        project_id="platform",
        workflow_id="wf",
    )
    try:
        for limit in (0, 1, 3, 10):
            job.max_dispatch = limit
            await catalog.put_schedule_job(job)
            got = await catalog.schedule_job(job.id)
            assert got is not None and got.max_dispatch == limit
            found = False
            for listed in await catalog.schedule_jobs():
                if listed.id == job.id:
                    found = True
                    assert listed.max_dispatch == limit
            assert found

        job.last_run_at = _now()
        job.last_status = "running"
        await catalog.put_schedule_job(job)
        edited = models.ScheduleJob.from_wire(job.to_wire())
        edited.max_dispatch = 2
        await catalog.put_schedule_job(edited)

        job.last_status = "success"
        job.last_dispatched = 10
        await catalog.save_schedule_job_result(job)
        got = await catalog.schedule_job(job.id)
        assert got is not None
        assert got.max_dispatch == 2
        assert got.last_dispatched == 10
        assert got.last_status == "success"
    finally:
        await catalog.delete_schedule_job(job.id)


async def test_schedule_job_executions_prune_and_follow_job_delete(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    suffix = time.time_ns()
    job_id = f"exec-job-{suffix}"
    other_id = f"exec-other-{suffix}"

    def trace(index: int) -> str:
        return f"{suffix}-{index:03d}"

    await catalog.put_schedule_job(
        models.ScheduleJob(
            id=job_id,
            name="AI",
            project_id="platform",
            skip_dispatch=True,
            assistant_prompt="p",
        )
    )
    try:
        base = dt.datetime(2026, 11, 1)
        total = repo.MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB + 5
        for index in range(total):
            await catalog.put_schedule_job_execution(
                models.ScheduleJobExecution(
                    job_id=job_id,
                    project_id="platform",
                    trace_id=trace(index),
                    status="running",
                    started_at=base + dt.timedelta(minutes=index),
                )
            )
        # Finishing an execution rewrites the same row.
        await catalog.put_schedule_job_execution(
            models.ScheduleJobExecution(
                job_id=job_id,
                project_id="platform",
                trace_id=trace(total - 1),
                status="failed",
                error="boom",
                started_at=base + dt.timedelta(minutes=total - 1),
                finished_at=base + dt.timedelta(minutes=total),
            )
        )
        await catalog.put_schedule_job_execution(
            models.ScheduleJobExecution(
                job_id=other_id,
                project_id="platform",
                trace_id=trace(999),
                status="failed",
                started_at=base,
            )
        )

        got = await catalog.schedule_job_executions(
            repo.ScheduleJobExecutionQuery(job_ids=[job_id], limit=500)
        )
        assert len(got) == repo.MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB
        assert got[0].trace_id == trace(total - 1)
        assert got[0].status == "failed" and got[0].error == "boom"
        assert got[-1].trace_id == trace(5)

        by_trace = await catalog.schedule_job_executions(
            repo.ScheduleJobExecutionQuery(trace_id=trace(total - 1))
        )
        assert len(by_trace) == 1
        assert (
            await catalog.schedule_job_executions(
                repo.ScheduleJobExecutionQuery(job_ids=[])
            )
            == []
        )

        await _delete_job(catalog, job_id)
        left = await catalog.schedule_job_executions(
            repo.ScheduleJobExecutionQuery(job_ids=[job_id, other_id], limit=500)
        )
        assert len(left) == 1 and left[0].job_id == other_id
    finally:
        await _delete_job(catalog, job_id)


async def test_schedule_job_execution_overview_outlives_the_kept_history(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    suffix = time.time_ns()
    job_id = f"stat-job-{suffix}"
    other_id = f"stat-other-{suffix}"

    def trace(index: int) -> str:
        return f"{suffix}-{index:03d}"

    for identifier in (job_id, other_id):
        await catalog.put_schedule_job(
            models.ScheduleJob(
                id=identifier,
                name="AI",
                project_id="platform",
                skip_dispatch=True,
                assistant_prompt="p",
            )
        )
    try:
        now = _now().replace(minute=30, second=0, microsecond=0)

        async def run(
            job: str, index: int, started: dt.datetime, status: str, duration_ms: int
        ) -> None:
            execution = models.ScheduleJobExecution(
                job_id=job,
                project_id="platform",
                trace_id=trace(index),
                status="running",
                started_at=started,
            )
            await catalog.put_schedule_job_execution(execution)
            execution.status = status
            execution.duration_ms = duration_ms
            if status == "failed":
                execution.error = "boom"
            await catalog.put_schedule_job_execution(execution)

        # This week: 230 finished, every 10th failed, 1s each.
        this_week = repo.MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB + 30
        for index in range(this_week):
            status = "success" if index % 10 else "failed"
            await run(
                job_id,
                index,
                now - dt.timedelta(hours=100) + dt.timedelta(minutes=index),
                status,
                1000,
            )
        # Rewriting a finished execution does not count it again.
        await catalog.put_schedule_job_execution(
            models.ScheduleJobExecution(
                job_id=job_id,
                project_id="platform",
                trace_id=trace(this_week - 1),
                status="success",
                duration_ms=1000,
                started_at=now
                - dt.timedelta(hours=100)
                + dt.timedelta(minutes=this_week - 1),
            )
        )
        # Last week: 3 successes, 4s each. Before that: outside both windows.
        for index in range(3):
            await run(
                job_id,
                500 + index,
                now - dt.timedelta(hours=200) + dt.timedelta(hours=index),
                "success",
                4000,
            )
        await run(job_id, 600, now - dt.timedelta(days=20), "failed", 9000)
        await catalog.put_schedule_job_execution(
            models.ScheduleJobExecution(
                job_id=job_id,
                project_id="platform",
                trace_id=trace(700),
                status="running",
                started_at=now - dt.timedelta(minutes=1),
            )
        )
        await run(other_id, 800, now - dt.timedelta(hours=1), "failed", 1000)

        kept = await catalog.count_schedule_job_executions([job_id])
        assert kept == repo.MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB

        current, previous = await catalog.schedule_job_execution_overview([job_id], now)
        assert current.total == this_week + 1
        assert current.finished == this_week
        assert current.success == this_week - 23
        assert current.failed == 23
        assert current.running == 1
        assert current.avg_ms == 1000
        assert previous.total == 3 and previous.finished == 3
        assert previous.success == 3 and previous.avg_ms == 4000

        both, _ = await catalog.schedule_job_execution_overview(
            [job_id, other_id], now
        )
        assert both.failed == 24

        history = await catalog.schedule_job_executions(
            repo.ScheduleJobExecutionQuery(job_ids=[job_id], limit=500)
        )
        failed_kept = sum(1 for item in history if item.status == "failed")

        page, total = await catalog.schedule_job_execution_page(
            repo.ScheduleJobExecutionPageQuery(
                job_ids=[job_id], status="failed", offset=2, limit=5
            )
        )
        assert total == failed_kept and len(page) == 5
        for index in range(1, len(page)):
            assert page[index].status == "failed"
            assert not page[index].started_at > page[index - 1].started_at

        first, total = await catalog.schedule_job_execution_page(
            repo.ScheduleJobExecutionPageQuery(job_ids=[job_id], limit=1)
        )
        assert total == repo.MAX_SCHEDULE_JOB_EXECUTIONS_PER_JOB
        assert len(first) == 1 and first[0].trace_id == trace(700)

        since, total = await catalog.schedule_job_execution_page(
            repo.ScheduleJobExecutionPageQuery(
                job_ids=[job_id], since=now - dt.timedelta(minutes=30), limit=50
            )
        )
        assert total == 1 and since[0].trace_id == trace(700)

        found, total = await catalog.schedule_job_execution_page(
            repo.ScheduleJobExecutionPageQuery(
                job_ids=[job_id],
                search=trace(this_week - 2).upper(),
                limit=10,
            )
        )
        assert total == 1 and found[0].trace_id == trace(this_week - 2)

        _, total = await catalog.schedule_job_execution_page(
            repo.ScheduleJobExecutionPageQuery(job_ids=[job_id], search="BOOM", limit=10)
        )
        assert total == failed_kept

        # "running" appears in every payload's history only as a status,
        # which search does not cover.
        _, total = await catalog.schedule_job_execution_page(
            repo.ScheduleJobExecutionPageQuery(
                job_ids=[job_id], search="running", limit=10
            )
        )
        assert total == 0

        await catalog.delete_schedule_job(job_id)
        current, previous = await catalog.schedule_job_execution_overview([job_id], now)
        assert current == models.ScheduleExecutionWindow()
        assert previous == models.ScheduleExecutionWindow()
    finally:
        await _delete_job(catalog, job_id)
        await _delete_job(catalog, other_id)


async def test_schedule_job_execution_search_matches_escaped_characters(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    suffix = time.time_ns()
    job_id = f"esc-job-{suffix}"
    plain_id = f"esc-plain-{suffix}"
    for identifier in (job_id, plain_id):
        await catalog.put_schedule_job(
            models.ScheduleJob(
                id=identifier,
                name="AI",
                project_id="platform",
                skip_dispatch=True,
                assistant_prompt="p",
            )
        )
    try:
        started = _now() - dt.timedelta(hours=1)

        async def put(execution: models.ScheduleJobExecution) -> None:
            execution.project_id = "platform"
            execution.started_at = started
            await catalog.put_schedule_job_execution(execution)

        await put(
            models.ScheduleJobExecution(
                job_id=job_id,
                job_name='构建 & 发布 "日报"',
                trace_id=f"esc-{suffix}-a",
                status="failed",
                error='open "C:\\tmp\\report.md": <nil>',
                assistant_message="第一行\n第二行 a<b",
            )
        )
        await put(
            models.ScheduleJobExecution(
                job_id=plain_id,
                job_name="构建 发布 日报",
                trace_id=f"esc-{suffix}-b",
                status="success",
                error="tmp report",
            )
        )

        cases = {
            "构建 & 发布": 1,
            '"日报"': 1,
            '发布 "日': 1,
            "C:\\tmp\\REPORT": 1,
            "<nil>": 1,
            "&": 1,
            "第一行\n第二行": 1,
            "A<B": 1,
            "构建": 2,
            "tmp": 2,
            "构建 & 不存在": 0,
            '"构建': 0,
            'report.md": <nil>': 1,
        }
        jobs = [job_id, plain_id]
        for keyword, want in cases.items():
            items, total = await catalog.schedule_job_execution_page(
                repo.ScheduleJobExecutionPageQuery(
                    job_ids=jobs, search=keyword, limit=10
                )
            )
            assert total == want, keyword
            assert len(items) == want, keyword
    finally:
        await _delete_job(catalog, job_id)
        await _delete_job(catalog, plain_id)


async def test_schedule_job_execution_usage_overview(store: repo.MysqlStore) -> None:
    catalog = store.catalog
    job_id = f"usage-overview-{time.time_ns()}"
    await catalog.put_schedule_job(
        models.ScheduleJob(
            id=job_id,
            name="AI",
            project_id="platform",
            skip_dispatch=True,
            assistant_prompt="inspect",
        )
    )
    try:
        now = _now().replace(minute=30, second=0, microsecond=0)

        async def put(
            tag: str,
            started: dt.datetime,
            status: str,
            usage: models.TokenUsage | None,
        ) -> None:
            execution = models.ScheduleJobExecution(
                job_id=job_id,
                project_id="platform",
                trace_id=job_id + tag,
                status="running",
                started_at=started,
            )
            await catalog.put_schedule_job_execution(execution)
            execution.status = status
            execution.duration_ms = 1000
            record_usage(execution, "unpriced-test-model", usage)
            for _ in range(2):
                await catalog.put_schedule_job_execution(execution)

        await put(
            "success",
            now - dt.timedelta(hours=2),
            "success",
            models.TokenUsage(
                input_tokens=10,
                output_tokens=5,
                total_tokens=20,
                cache_read_tokens=100,
                cache_write_tokens=3,
            ),
        )
        await put(
            "failed",
            now - dt.timedelta(hours=1),
            "failed",
            models.TokenUsage(
                input_tokens=20,
                output_tokens=10,
                cache_read_tokens=200,
                cache_write_tokens=6,
            ),
        )
        await put("unreported", now - dt.timedelta(hours=1), "success", None)
        await put(
            "cache-only-failed",
            now - dt.timedelta(hours=1),
            "failed",
            models.TokenUsage(cache_read_tokens=40000),
        )
        await put(
            "previous",
            now - dt.timedelta(hours=200),
            "success",
            models.TokenUsage(input_tokens=4, output_tokens=2, total_tokens=6),
        )
        await catalog.put_schedule_job_execution(
            models.ScheduleJobExecution(
                job_id=job_id,
                project_id="platform",
                trace_id=job_id + "running",
                status="running",
                started_at=now,
            )
        )

        current, previous = await catalog.schedule_job_execution_overview([job_id], now)
        assert current.total == 5
        assert current.finished == 4
        assert current.success == 2 and current.failed == 2 and current.running == 1
        assert current.avg_ms == 1000
        assert current.metered == 3 and current.avg_tokens == 16
        assert current.tokens.total == 50
        assert current.tokens.input == 30
        assert current.tokens.output == 15
        assert current.tokens.cache_read == 40300
        assert current.tokens.cache_write == 9

        assert previous.total == 1 and previous.finished == 1
        assert previous.success == 1 and previous.avg_ms == 1000
        assert previous.metered == 1 and previous.avg_tokens == 6
        assert previous.tokens.total == 6
        assert previous.tokens.input == 4 and previous.tokens.output == 2

        async with store.engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM schedule_job_executions WHERE job_id = :job"),
                {"job": job_id},
            )
        current, _ = await catalog.schedule_job_execution_overview([job_id], now)
        assert current.total == 4 and current.running == 0
    finally:
        await catalog.delete_schedule_job(job_id)


async def test_fail_running_schedule_job_executions(store: repo.MysqlStore) -> None:
    """Executions left running by a stopped process become failed."""
    catalog = store.catalog
    job_id = f"fail-running-{time.time_ns()}"
    await catalog.put_schedule_job(
        models.ScheduleJob(
            id=job_id,
            name="AI",
            project_id="platform",
            skip_dispatch=True,
            assistant_prompt="p",
        )
    )
    try:
        cutoff = _now()
        started = cutoff - dt.timedelta(hours=1)
        await catalog.put_schedule_job_execution(
            models.ScheduleJobExecution(
                job_id=job_id,
                project_id="platform",
                trace_id=f"fail-{time.time_ns()}",
                status="running",
                started_at=started,
            )
        )
        await catalog.fail_running_schedule_job_executions(cutoff, "服务重启")
        kept = await catalog.schedule_job_executions(
            repo.ScheduleJobExecutionQuery(job_ids=[job_id])
        )
        assert len(kept) == 1
        assert kept[0].status == "failed" and kept[0].error == "服务重启"
        assert kept[0].finished_at is not None
        assert kept[0].duration_ms == 3600000
    finally:
        await catalog.delete_schedule_job(job_id)