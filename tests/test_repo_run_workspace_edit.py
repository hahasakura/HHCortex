"""Run workspace edit tests."""

from __future__ import annotations

import datetime as dt

import pytest

from hhcortex import repo
from hhcortex.domain import models


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def test_workspace_editor_edits_without_pausing() -> None:
    st = await repo.open_test()
    try:
        run = models.Run(
            id="edit",
            status="waiting",
            pause_requested=True,
            nodes={"dev": models.NodeRun(node_id="dev", status="waiting_approval")},
        )
        await st.runs.put_run(run)
        await st.runs.acquire_workspace_editor(run.id, 10)
        # No exclusive lease: a second writer may also enable edit once paused.
        await st.runs.acquire_workspace_editor(run.id, 11)
        wrote = False

        def writer(_: models.Run) -> None:
            nonlocal wrote
            wrote = True

        await st.runs.with_workspace_editor(run.id, 11, writer)
        assert wrote is True
        await st.runs.clear_run_control(run.id)
        loaded = await st.runs.run_state(run.id)
        assert loaded is not None
        loaded.status = "running"
        await st.runs.put_run(loaded)
        # Like an AI IDE, people edit beside running agents.
        await st.runs.acquire_workspace_editor(run.id, 10)
        await st.runs.with_workspace_editor(run.id, 10, lambda _: None)
        # Main Bot still needs a borrowed LOOP stopped first.
        with pytest.raises(ValueError):
            await st.runs.with_main_bot_workspace(run.id, 10, lambda _: None)
    finally:
        await st.close()


async def test_workspace_editor_terminal_runs_and_release_failure() -> None:
    st = await repo.open_test()
    try:
        for status in ("succeeded", "failed", "cancelled"):
            run = models.Run(id="edit-" + status, status=status, nodes={})
            await st.runs.put_run(run)
            await st.runs.acquire_workspace_editor(run.id, 10)

            def failing(_: models.Run) -> None:
                raise ValueError("terminal disconnect")

            with pytest.raises(ValueError):
                await st.runs.release_workspace_editor(run.id, 10, [failing])
            await st.runs.release_workspace_editor(run.id, 10)
    finally:
        await st.close()


async def test_workspace_editor_release_only_updates_run_for_legacy_lease() -> None:
    st = await repo.open_test()
    try:
        user_id = 10
        run = models.Run(
            id="editor-release",
            status="running",
            workspace_editor_id=user_id,
            workspace_edit_until=_now() + dt.timedelta(minutes=1),
        )
        await st.runs.put_run(run)
        before = await st.runs.run_state(run.id)
        assert before is not None
        closed = 0

        def close_terminals(_: models.Run) -> None:
            nonlocal closed
            closed += 1

        await st.runs.release_workspace_editor(run.id, user_id, [close_terminals])
        released = await st.runs.run_state(run.id)
        assert released is not None
        assert released.workspace_editor_id == 0
        assert released.workspace_edit_until is None
        assert released.revision == before.revision + 1
        await st.runs.release_workspace_editor(run.id, user_id, [close_terminals])
        revision, ok = await st.runs.run_revision(run.id)
        assert ok is True
        assert revision == released.revision
        assert closed == 2
    finally:
        await st.close()