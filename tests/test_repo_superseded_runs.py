"""Superseded run repository tests."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _issue_run(
    st: repo.MysqlStore, run_id: str, issue_id: str, status: str
) -> None:
    await st.runs.put_run(
        models.Run(
            id=run_id,
            status=status,
            execution_context=models.TelemetryContext(issue_id=issue_id),
            nodes={},
        )
    )


async def test_superseded_issue_run_ids_finds_replaced_runs() -> None:
    st = await repo.open_test()
    try:
        await _issue_run(st, "run-old-failed", "issue-1", "failed")
        await _issue_run(st, "run-old-cancelled", "issue-1", "cancelled")
        await _issue_run(st, "run-old-succeeded", "issue-1", "succeeded")
        await _issue_run(st, "run-new", "issue-1", "running")
        await _issue_run(st, "run-other-issue", "issue-2", "failed")

        got = set(
            (await st.runs.superseded_issue_run_ids("issue-1", "run-new")) or []
        )
        assert "run-old-failed" in got
        assert "run-old-cancelled" in got
        assert "run-new" not in got
        assert "run-other-issue" not in got
        # Succeeded runs are handled by terminal cleanup, not this path.
        assert "run-old-succeeded" not in got
    finally:
        await st.close()


async def test_superseded_issue_run_ids_skips_already_cleaned() -> None:
    st = await repo.open_test()
    try:
        await _issue_run(st, "run-cleaned", "issue-1", "cancelled")
        claimed = await st.runs.claim_run_workspace_cleanup("run-cleaned", _now())
        assert claimed is True
        ids = await st.runs.superseded_issue_run_ids("issue-1", "")
        assert not ids
    finally:
        await st.close()


async def test_idle_sandbox_run_ids_uses_per_status_cutoff() -> None:
    st = await repo.open_test()
    try:
        for status in ("failed", "waiting", "running", "succeeded", "cancelled"):
            await _issue_run(st, "run-" + status, "", status)
        await _issue_run(st, "run-failed-cleaned", "", "failed")
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleaned_at = :now "
                    "WHERE id = 'run-failed-cleaned'"
                ),
                {"now": _now()},
            )
        now = _now()

        async def ids(terminal_before, waiting_before) -> set[str]:
            return set(
                (await st.runs.idle_sandbox_run_ids(terminal_before, waiting_before))
                or []
            )

        assert not await ids(now - dt.timedelta(hours=1), now - dt.timedelta(hours=1))
        got = await ids(now + dt.timedelta(hours=1), now - dt.timedelta(hours=1))
        assert got == {"run-failed", "run-succeeded", "run-cancelled"}
        got = await ids(now + dt.timedelta(hours=1), now + dt.timedelta(hours=1))
        assert got == {"run-failed", "run-succeeded", "run-cancelled", "run-waiting"}
    finally:
        await st.close()


async def test_superseded_issue_run_ids_ignores_empty_issue() -> None:
    st = await repo.open_test()
    try:
        await _issue_run(st, "run-no-issue", "", "failed")
        assert not await st.runs.superseded_issue_run_ids("", "")
    finally:
        await st.close()


async def test_live_sandbox_dockerfiles_reads_frozen_snapshots() -> None:
    st = await repo.open_test()
    try:
        async def put(run_id: str, content: str) -> None:
            run = models.Run(id=run_id, status="failed", nodes={})
            if content:
                run.workflow_snapshot.sandbox_snapshot = models.RunnerSandboxSpec(
                    dockerfile=models.DockerfileDefinition(id="df", content=content)
                )
            await st.runs.put_run(run)

        await put("run-live", "FROM old")
        await put("run-no-snapshot", "")
        await put("run-cleaned", "FROM cleaned")
        await put("run-restoring", "FROM restoring")
        now = _now()
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE runs SET workspace_cleaned_at = :now "
                    "WHERE id IN ('run-cleaned', 'run-restoring')"
                ),
                {"now": now},
            )
            await conn.execute(
                text(
                    "INSERT INTO run_workspace_checkpoints (run_id, lease_until) "
                    "VALUES ('run-restoring', :lease)"
                ),
                {"lease": now + dt.timedelta(minutes=1)},
            )
        got = await st.runs.live_sandbox_dockerfiles()
        assert got is not None
        assert {item.content for item in got} == {"FROM old", "FROM restoring"}
    finally:
        await st.close()


async def test_sandbox_dockerfile_keep_lists_report_read_failures() -> None:
    st = await repo.open_test()
    await st.close()
    assert await st.runs.live_sandbox_dockerfiles() is None
    assert await st.catalog.sandbox_dockerfiles() is None


async def test_sandbox_dockerfile_keep_lists_read_only_build_recipes() -> None:
    st = await repo.open_test()
    try:
        content = "FROM scratch\nCOPY entry.txt /entry.txt"
        recipe = (
            '{"content":"FROM scratch\\nCOPY entry.txt /entry.txt",'
            '"files":{"entry.txt":"recipe file"},"updatedAt":false}'
        )

        def matches(item: models.DockerfileDefinition) -> bool:
            return item.content == content and (item.files or {}).get(
                "entry.txt"
            ) == "recipe file"

        async with st.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO sandboxes (id, payload) VALUES (:id, :payload)"),
                {
                    "id": "cache-keep-test-profile",
                    "payload": '{"id":42,"dockerfile":' + recipe + "}",
                },
            )
        got = await st.catalog.sandbox_dockerfiles()
        assert got is not None
        assert any(matches(item) for item in got)
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE sandboxes SET payload = :payload WHERE id = :id"),
                {"id": "cache-keep-test-profile", "payload": '{"dockerfile":{"content":42}}'},
            )
        try:
            await st.catalog.sandbox_dockerfiles()
            raise AssertionError("invalid catalog recipe must block the sweep")
        except ValueError as err:
            assert "cache-keep-test-profile" in str(err)
    finally:
        await st.close()


async def test_live_sandbox_dockerfiles_rejects_invalid_recipe() -> None:
    st = await repo.open_test()
    try:
        content = "FROM scratch\nCOPY entry.txt /entry.txt"
        recipe = (
            '{"content":"FROM scratch\\nCOPY entry.txt /entry.txt",'
            '"files":{"entry.txt":"recipe file"},"updatedAt":false}'
        )
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO runs (id, status, snapshot) VALUES (:id, 'failed', :snapshot)"
                ),
                {
                    "id": "cache-keep-test-run",
                    "snapshot": '{"sandboxSnapshot":{"dockerfile":' + recipe + "}}",
                },
            )
        got = await st.runs.live_sandbox_dockerfiles()
        assert got is not None
        assert any(
            item.content == content
            and (item.files or {}).get("entry.txt") == "recipe file"
            for item in got
        )
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE runs SET snapshot = :snapshot WHERE id = :id"),
                {
                    "id": "cache-keep-test-run",
                    "snapshot": '{"sandboxSnapshot":{"dockerfile":"null"}}',
                },
            )
        try:
            await st.runs.live_sandbox_dockerfiles()
            raise AssertionError("invalid frozen recipe must block the sweep")
        except ValueError as err:
            assert "cache-keep-test-run" in str(err)
    finally:
        await st.close()