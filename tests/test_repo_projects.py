"""Project roster semantics and member-version protection tests."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models


async def test_seeded_platform_project_is_readable():
    st = await repo.open_test()
    try:
        project = await st.projects.project("platform")
        assert project is not None
        assert project.id == "platform"
        assert project.key == "AFP"
        assert project.name == "AgentFlow Platform"
        assert project.workflow_id == "requirement-development-production"
        assert project.tapd_workspace_id == "10000000"
        assert project.owner_id == 1
        assert project.members == [models.ProjectMember(user_id=1, role="maintainer")]
        assert project.members_version == repo.project_members_version(
            1, [models.ProjectMember(user_id=1, role="maintainer")]
        )
        assert await st.projects.project("missing") is None
    finally:
        await st.close()


async def test_member_version_rejects_stale_and_unversioned_replacements():
    st = await repo.open_test()
    try:
        projects = st.projects
        await projects.put_project(
            models.Project(
                id="p",
                name="P",
                owner_id=10,
                members=[models.ProjectMember(user_id=20, role="maintainer")],
            )
        )
        stale = await projects.project("p")
        assert stale is not None
        listed = [item for item in await projects.projects() if item.id == "p"]
        assert listed[0].members_version == stale.members_version

        # A service-level roster change moves the snapshot token.
        await projects.put_project(
            models.Project(
                id="p",
                name="P",
                owner_id=10,
                members=[
                    models.ProjectMember(user_id=20, role="maintainer"),
                    models.ProjectMember(user_id=30, role="viewer"),
                ],
                members_version=stale.members_version,
            )
        )
        fresh = await projects.project("p")
        assert fresh is not None
        assert fresh.members_version != stale.members_version

        stale.description = "old draft"
        with pytest.raises(repo.ProjectConflictError, match="项目成员已变化"):
            await projects.put_project(stale)

        unversioned = await projects.project("p")
        assert unversioned is not None
        unversioned.members_version = ""
        unversioned.members = []
        with pytest.raises(repo.ProjectConflictError, match="项目成员已变化"):
            await projects.put_project(unversioned)

        # Settings-only writes keep the stored roster.
        await projects.put_project(
            models.Project(id="p", name="P", description="new description")
        )
        current = await projects.project("p")
        assert current is not None
        assert current.description == "new description"
        assert current.members_version == fresh.members_version
        assert [(m.user_id, m.role) for m in current.members] == [
            (20, "maintainer"),
            (30, "viewer"),
        ]

        # A current token still permits intentional role changes and removals.
        current.members = [models.ProjectMember(user_id=20, role="member")]
        await projects.put_project(current)
        replaced = await projects.project("p")
        assert replaced is not None
        assert replaced.members == [models.ProjectMember(user_id=20, role="member")]

        with pytest.raises(repo.ProjectConflictError):
            await projects.put_project(fresh)
    finally:
        await st.close()


async def test_create_only_never_replaces_an_existing_id():
    st = await repo.open_test()
    try:
        projects = st.projects
        await projects.create_project(models.Project(id="new", key="NEW", name="New"))
        assert await projects.project("new") is not None

        with pytest.raises(repo.ProjectConflictError) as conflict:
            await projects.create_project(models.Project(id="new", key="NEW", name="Other"))
        assert conflict.value.code == "project_id_conflict"
        assert str(conflict.value) == "项目标识已被占用，请换一个"

        stored = await projects.project("new")
        assert stored is not None and stored.name == "New"
    finally:
        await st.close()


async def test_archived_projects_leave_the_list_but_stay_readable():
    st = await repo.open_test()
    try:
        projects = st.projects
        await projects.put_project(models.Project(id="arch", name="Archivable", owner_id=1))
        await projects.set_project_archived("arch", dt.datetime(2026, 5, 1, 10, 0, 0), 1)

        assert "arch" not in [item.id for item in await projects.projects()]
        archived = await projects.project("arch")
        assert archived is not None
        assert archived.archived_at is not None
        assert archived.archived_by == 1

        await projects.set_project_archived("arch", None)
        restored = await projects.project("arch")
        assert restored is not None
        assert restored.archived_at is None
        assert restored.archived_by == 0
        assert "arch" in [item.id for item in await projects.projects()]

        with pytest.raises(LookupError):
            await projects.set_project_archived("missing", None)
    finally:
        await st.close()


async def test_owner_write_backfills_unassigned_issues():
    st = await repo.open_test()
    try:
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO issues (id, project_id, title, payload) "
                    "VALUES (:id, :pid, :title, :payload)"
                ),
                {
                    "id": "i1",
                    "pid": "owned",
                    "title": "Issue",
                    "payload": '{"id":"i1","projectId":"owned","title":"Issue"}',
                },
            )
        await st.projects.put_project(models.Project(id="owned", name="Owned", owner_id=7))

        async with st.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT assignee_user_id, payload FROM issues WHERE id = :id"),
                    {"id": "i1"},
                )
            ).first()
        assert row is not None
        assert row._mapping["assignee_user_id"] == 7
        import json

        payload = json.loads(row._mapping["payload"])
        assert payload["assigneeUserId"] == 7
    finally:
        await st.close()


async def test_project_memberships_batches_identity_and_roster():
    st = await repo.open_test()
    try:
        await st.projects.put_project(
            models.Project(
                id="batch",
                name="Batch",
                owner_id=3,
                members=[models.ProjectMember(user_id=4, role="member")],
            )
        )
        out = await st.projects.project_memberships(["batch", "platform", "missing"])
        assert out["batch"].owner_id == 3
        assert out["batch"].members == [models.ProjectMember(user_id=4)]
        assert out["platform"].owner_id == 1
        assert "missing" not in out
    finally:
        await st.close()