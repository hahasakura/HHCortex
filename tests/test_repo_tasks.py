"""Task idempotency and platform settings tests."""

from __future__ import annotations

import pytest

from hhcortex import repo
from hhcortex.domain import models


async def test_task_reservations_are_idempotent_by_primary_key():
    st = await repo.open_test()
    try:
        tasks = st.tasks
        task = models.Task(id="t-1", issue_id="i-1", status="queued")
        stored, created = await tasks.create_task(task)
        assert created and stored.id == "t-1"

        # A repeated reservation returns the stored row instead of erroring.
        repeat = models.Task(id="t-1", issue_id="i-1", status="running", run_id="r-1")
        stored, created = await tasks.create_task(repeat)
        assert not created
        assert stored.status == "queued"
        assert stored.run_id == ""

        assert await tasks.issue_has_tasks("i-1")
        assert not await tasks.issue_has_tasks("i-2")

        # Only an unstarted reservation can be released.
        await tasks.release_task_reservation("t-1")
        assert await tasks.task("t-1") is None
        await tasks.create_task(
            models.Task(id="t-2", issue_id="i-2", status="queued", run_id="r-2")
        )
        await tasks.release_task_reservation("t-2")
        assert await tasks.task("t-2") is not None

        with pytest.raises(ValueError, match="task id and issue id are required"):
            await tasks.create_task(models.Task(id="", issue_id="i-1"))
    finally:
        await st.close()


async def test_put_task_preserves_creation_and_marks_updates():
    st = await repo.open_test()
    try:
        tasks = st.tasks
        await tasks.put_task(models.Task(id="t-3", issue_id="i-3", status="queued"))
        first = await tasks.task("t-3")
        assert first is not None

        await tasks.put_task(models.Task(id="t-3", issue_id="i-3", status="running", run_id="r-9"))
        second = await tasks.task("t-3")
        assert second is not None
        assert second.status == "running"
        assert second.created_at == first.created_at
        assert second.updated_at >= first.updated_at

        # UpdateTaskStatus only touches a still-existing row.
        second.status = "queued"
        await tasks.update_task_status(second, "failed")
        updated = await tasks.task("t-3")
        assert updated is not None and updated.status == "failed"

        await tasks.put_task(models.Task(id="t-4", issue_id="i-4", status="queued"))
        assert await tasks.task("t-4") is not None
        gone = await tasks.task("t-4")
        assert gone is not None
        await tasks.release_task_reservation("t-4")
        assert await tasks.task("t-4") is None
        # A reconcile of a deleted task must not re-create it.
        await tasks.update_task_status(gone, "running")
        assert await tasks.task("t-4") is None

        listed = await tasks.tasks()
        assert [task.id for task in listed] == ["t-3"]
    finally:
        await st.close()


async def test_platform_settings_round_trip_and_trim():
    st = await repo.open_test()
    try:
        settings_repo = st.platform_settings
        assert (await settings_repo.platform_settings()).public_url == ""

        await settings_repo.put_platform_settings(
            models.PlatformSettings(public_url="  https://flow.example.com  ", updated_by="  root ")
        )
        stored = await settings_repo.platform_settings()
        assert stored.public_url == "https://flow.example.com"
        assert stored.updated_by == "root"
        assert stored.updated_at is not None

        # An empty URL is a real "clear" value, not a no-op.
        await settings_repo.put_platform_settings(models.PlatformSettings(updated_by="root"))
        cleared = await settings_repo.platform_settings()
        assert cleared.public_url == ""
        assert cleared.updated_by == "root"
    finally:
        await st.close()
