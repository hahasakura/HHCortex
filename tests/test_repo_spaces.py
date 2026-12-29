"""These cases cover the behaviours the handlers rely on: issue lookup, membership, versioned artifacts with stale writes rejected, revision history without bodies, and run threads."""

from __future__ import annotations

import datetime as dt
import os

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


async def _cleanup(st: repo.MysqlStore, space_id: str) -> None:
    async with st.engine.begin() as conn:
        for table, column in (
            ("space_artifact_revisions", "space_id"),
            ("space_artifacts", "space_id"),
            ("space_threads", "space_id"),
            ("space_members", "space_id"),
            ("requirement_spaces", "id"),
        ):
            await conn.execute(
                text(f"DELETE FROM {table} WHERE {column} = :space"), {"space": space_id}
            )


async def test_space_round_trip_keeps_created_at(store: repo.MysqlStore) -> None:
    spaces = store.spaces
    space_id = f"space-{repo.rand_text()}"
    created = dt.datetime(2026, 10, 1, 8, 0, 0)
    try:
        await spaces.put_space(
            models.RequirementSpace(
                id=space_id,
                project_id="platform",
                issue_id=f"issue-{space_id}",
                summary="first",
                created_by=1,
                created_at=created,
            )
        )
        stored = await spaces.space(space_id)
        assert stored is not None
        assert stored.summary == "first"
        assert stored.created_at == created
        assert stored.updated_at is not None and stored.updated_at > created

        # A second write keeps the creation time and the original issue link.
        await spaces.put_space(
            models.RequirementSpace(
                id=space_id,
                project_id="platform",
                issue_id=f"issue-{space_id}",
                summary="second",
            )
        )
        fresh = await spaces.space(space_id)
        assert fresh is not None
        assert (fresh.summary, fresh.created_at) == ("second", created)

        # Lookup by issue is trimmed and returns the earliest row when two
        # spaces share one requirement.
        issue_id = f"issue-{space_id}"
        found = await spaces.space_by_issue(f"  {issue_id}  ")
        assert found is not None and found.id == space_id
        assert await spaces.space_by_issue("") is None
        assert await spaces.space_by_issue(f"missing-{space_id}") is None

        # Unknown ids read as absent rather than raising.
        assert await spaces.space(f"missing-{space_id}") is None
    finally:
        await _cleanup(store, space_id)


async def test_space_members_upsert_and_delete(store: repo.MysqlStore) -> None:
    spaces = store.spaces
    space_id = f"space-{repo.rand_text()}"
    try:
        await spaces.put_space(models.RequirementSpace(id=space_id, project_id="platform"))
        await spaces.put_space_member(
            models.SpaceMember(space_id=space_id, user_id=7, name="alice", added_by=1)
        )
        await spaces.put_space_member(
            models.SpaceMember(space_id=space_id, user_id=8, name="bob", added_by=1)
        )
        members = await spaces.space_members(space_id)
        assert [(item.user_id, item.name) for item in members] == [(7, "alice"), (8, "bob")]
        assert all(item.added_at is not None for item in members)

        # Re-adding a member replaces the row instead of duplicating it.
        await spaces.put_space_member(
            models.SpaceMember(space_id=space_id, user_id=7, name="alice-2", added_by=1)
        )
        members = await spaces.space_members(space_id)
        assert [item.name for item in members if item.user_id == 7] == ["alice-2"]

        await spaces.delete_space_member(space_id, 7)
        assert [item.user_id for item in await spaces.space_members(space_id)] == [8]
        # Deleting an absent member is not an error.
        await spaces.delete_space_member(space_id, 99)
    finally:
        await _cleanup(store, space_id)


async def test_space_artifact_versions_and_conflicts(store: repo.MysqlStore) -> None:
    spaces = store.spaces
    space_id = f"space-{repo.rand_text()}"
    artifact_id = f"artifact-{space_id}"
    try:
        await spaces.put_space(models.RequirementSpace(id=space_id, project_id="platform"))
        created = await spaces.put_space_artifact(
            models.SpaceArtifact(
                id=artifact_id,
                space_id=space_id,
                kind="document",
                title="plan",
                body="v1",
                author_id=7,
            ),
            base_version=0,
        )
        assert created.version == 1

        updated = await spaces.put_space_artifact(
            models.SpaceArtifact(
                id=artifact_id,
                space_id=space_id,
                kind="document",
                title="plan",
                body="v2",
                author_id=8,
            ),
            base_version=1,
        )
        assert updated.version == 2
        assert updated.created_at == created.created_at

        # An editor that started from v1 can no longer save.
        with pytest.raises(repo.ArtifactConflictError) as conflict:
            await spaces.put_space_artifact(
                models.SpaceArtifact(id=artifact_id, space_id=space_id, body="stale"),
                base_version=1,
            )
        assert str(conflict.value) == "产物已被其他人更新，请刷新后再保存"

        # Creating an artifact that already exists is a conflict too.
        with pytest.raises(repo.ArtifactConflictError):
            await spaces.put_space_artifact(
                models.SpaceArtifact(id=artifact_id, space_id=space_id, body="new"),
                base_version=0,
            )

        current = await spaces.space_artifact(space_id, artifact_id)
        assert current is not None and (current.version, current.body) == (2, "v2")
        # Reading through another space never returns the artifact.
        assert await spaces.space_artifact(f"other-{space_id}", artifact_id) is None

        revisions = await spaces.space_artifact_revisions(space_id, artifact_id)
        assert [(item.version, item.body) for item in revisions] == [(2, ""), (1, "")]
        revision = await spaces.space_artifact_revision(space_id, artifact_id, 1)
        assert revision is not None and revision.body == "v1"
        assert await spaces.space_artifact_revision(space_id, artifact_id, 3) is None

        listed = await spaces.space_artifacts(space_id)
        assert [(item.id, item.version) for item in listed] == [(artifact_id, 2)]

        await spaces.delete_space_artifact(space_id, artifact_id)
        assert await spaces.space_artifact(space_id, artifact_id) is None
        assert await spaces.space_artifact_revisions(space_id, artifact_id) == []
    finally:
        await _cleanup(store, space_id)


async def test_space_artifact_rejects_cross_space_write(store: repo.MysqlStore) -> None:
    spaces = store.spaces
    owner, intruder = f"space-{repo.rand_text()}", f"space-{repo.rand_text()}"
    artifact_id = f"artifact-{owner}"
    try:
        await spaces.put_space_artifact(
            models.SpaceArtifact(id=artifact_id, space_id=owner, body="v1"), base_version=0
        )
        with pytest.raises(ValueError) as raised:
            await spaces.put_space_artifact(
                models.SpaceArtifact(id=artifact_id, space_id=intruder, body="hijack"),
                base_version=1,
            )
        assert str(raised.value) == f"artifact {artifact_id} belongs to another space"
        stored = await spaces.space_artifact(owner, artifact_id)
        assert stored is not None and stored.body == "v1"
    finally:
        await _cleanup(store, owner)
        await _cleanup(store, intruder)


async def test_space_threads_and_run_lookup(store: repo.MysqlStore) -> None:
    spaces = store.spaces
    space_id = f"space-{repo.rand_text()}"
    try:
        await spaces.put_space(models.RequirementSpace(id=space_id, project_id="platform"))
        await spaces.put_space_thread(
            models.SpaceThread(id=f"thread-a-{space_id}", space_id=space_id, title="a")
        )
        await spaces.put_space_thread(
            models.SpaceThread(
                id=f"thread-b-{space_id}",
                space_id=space_id,
                title="b",
                run_id=f"run-{space_id}",
            )
        )
        threads = await spaces.space_threads(space_id)
        assert [(item.title, item.run_id) for item in threads] == [
            ("a", ""),
            ("b", f"run-{space_id}"),
        ]
        assert all(item.created_at is not None for item in threads)

        by_run = await spaces.space_run_thread(space_id, f"run-{space_id}")
        assert by_run is not None and by_run.title == "b"
        assert await spaces.space_run_thread(space_id, f"missing-{space_id}") is None

        thread = await spaces.space_thread(space_id, f"thread-a-{space_id}")
        assert thread is not None and thread.title == "a"
        assert await spaces.space_thread(f"other-{space_id}", f"thread-a-{space_id}") is None
    finally:
        await _cleanup(store, space_id)