"""Schedule trigger configuration tests."""

from __future__ import annotations

import asyncio
import os
import time

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models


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


async def _cleanup(st: repo.MysqlStore, prefix: str, project_ids: list[str]) -> None:
    """Remove every row keyed by the unique ``prefix`` (shared MySQL)."""
    if not st.is_mysql():
        return
    async with st.engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM schedule_jobs WHERE id LIKE :like"), {"like": prefix + "%"}
        )
        for project_id in project_ids:
            await conn.execute(
                text("DELETE FROM projects WHERE id = :id"), {"id": project_id}
            )


async def test_project_trigger_config_singleton(store: repo.MysqlStore) -> None:
    st = store
    prefix = f"single-trigger-{time.time_ns()}"
    project_ids = [prefix, f"{prefix}-other"]
    try:
        for project_id in project_ids:
            await st.projects.put_project(
                models.Project(id=project_id, name="Trigger test")
            )
        job = models.ScheduleJob(
            id=f"{prefix}-config",
            project_id=prefix,
            name="Trigger",
            interval_sec=3600,
        )
        await st.catalog.put_project_trigger_config(job)
        duplicate = models.ScheduleJob.from_wire(job.to_wire())
        duplicate.id = job.id + "-duplicate"
        with pytest.raises(repo.ProjectTriggerConfigExistsError) as caught:
            await st.catalog.put_project_trigger_config(duplicate)
        assert str(caught.value) == repo.ERR_PROJECT_TRIGGER_CONFIG_EXISTS

        job.max_dispatch = 3
        await st.catalog.put_project_trigger_config(job)
        stored = await st.catalog.schedule_job(job.id)
        assert stored is not None and stored.max_dispatch == 3

        other = models.ScheduleJob.from_wire(job.to_wire())
        other.id = f"{prefix}-other-config"
        other.project_id = f"{prefix}-other"
        await st.catalog.put_project_trigger_config(other)

        for i in range(2):
            ai = models.ScheduleJob(
                id=f"{prefix}-ai-{i}",
                project_id=prefix,
                name="AI",
                skip_dispatch=True,
                assistant_prompt="Summarize",
                interval_sec=3600,
            )
            await st.catalog.put_schedule_job(ai)

        # Exercise first creation from distinct API instances/connections.
        await st.catalog.delete_schedule_job(job.id)
        peer: repo.MysqlStore | None = None
        if st.is_mysql():
            peer = await repo.open_store(_dsn())
        try:

            async def create(index: int) -> Exception | None:
                writer = st if index % 2 == 0 or peer is None else peer
                candidate = models.ScheduleJob.from_wire(job.to_wire())
                candidate.id = f"{prefix}-concurrent-{index}"
                try:
                    await writer.catalog.put_project_trigger_config(candidate)
                except Exception as err:
                    return err
                return None

            results = await asyncio.gather(*(create(i) for i in range(8)))
        finally:
            if peer is not None:
                await peer.close()

        saved = sum(1 for err in results if err is None)
        unexpected = [
            err
            for err in results
            if err is not None and not isinstance(err, repo.ProjectTriggerConfigExistsError)
        ]
        assert unexpected == []
        assert saved == 1

        triggers = assistants = 0
        for stored_job in await st.catalog.schedule_jobs():
            if stored_job.project_id != prefix:
                continue
            if stored_job.skip_dispatch:
                assistants += 1
            else:
                triggers += 1
        assert (triggers, assistants) == (1, 2)
    finally:
        await _cleanup(st, prefix, project_ids)


async def test_project_trigger_config_updates_existing_job_without_project() -> None:
    st = await repo.open_test()
    try:
        job = models.ScheduleJob(
            id="orphan-trigger",
            project_id="missing-project",
            name="Existing",
            owner_user_id=42,
            interval_sec=60,
        )
        await st.catalog.put_schedule_job(job)
        job.interval_sec = 300
        await st.catalog.put_project_trigger_config(job)
        stored = await st.catalog.schedule_job(job.id)
        assert stored is not None
        assert stored.owner_user_id == 42
        assert stored.interval_sec == 300

        for candidate in (
            models.ScheduleJob(id="new-trigger", project_id=job.project_id, name="New"),
            models.ScheduleJob(
                id=job.id, project_id="another-missing-project", name="Moved"
            ),
        ):
            with pytest.raises((LookupError, ValueError)):
                await st.catalog.put_project_trigger_config(candidate)

        ai = models.ScheduleJob(
            id="orphan-ai", project_id=job.project_id, name="AI", skip_dispatch=True
        )
        await st.catalog.put_schedule_job(ai)
        ai.skip_dispatch = False
        with pytest.raises((LookupError, ValueError)):
            await st.catalog.put_project_trigger_config(ai)
    finally:
        await st.close()