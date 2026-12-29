"""Project join request repository tests."""

from __future__ import annotations

import copy
import datetime as dt

import pytest

from hhcortex import apperr, repo
from hhcortex.domain import models
from hhcortex.domain import project as project_rules


def _project(owner_id: int = 10, *, members: list[models.ProjectMember] | None = None):
    return models.Project(
        id="p",
        name="P",
        owner_id=owner_id,
        members=members
        if members is not None
        else [models.ProjectMember(user_id=20, role="maintainer")],
    )


async def test_review_project_join_request_checks_locked_project():
    cases = [
        (
            "already viewer",
            10,
            False,
            True,
            "member",
            apperr.Kind.CONFLICT,
            _viewer_member,
        ),
        ("already owner", 10, True, True, "member", apperr.Kind.CONFLICT, _owner_30),
        ("archived approval", 10, True, True, "member", apperr.Kind.NOT_FOUND, _archive),
        ("archived rejection", 10, False, False, "member", apperr.Kind.NOT_FOUND, _archive),
        (
            "revoked maintainer approval",
            20,
            False,
            True,
            "member",
            apperr.Kind.FORBIDDEN,
            _revoke_maintainer,
        ),
        (
            "revoked maintainer rejection",
            20,
            False,
            False,
            "member",
            apperr.Kind.FORBIDDEN,
            _revoke_maintainer,
        ),
        ("previous owner", 10, False, True, "member", apperr.Kind.FORBIDDEN, _owner_40),
        (
            "maintainer cannot promote",
            20,
            False,
            True,
            "maintainer",
            apperr.Kind.FORBIDDEN,
            None,
        ),
    ]
    for name, reviewer, admin, approve, role, want, change in cases:
        st = await repo.open_test()
        try:
            await st.projects.put_project(_project())
            request = await st.projects.create_project_join_request("p", 30, "member", "")
            assert request.id > 0
            before = await st.projects.project("p")
            if change is not None:
                await change(st, before)
            before = await st.projects.project("p")

            with pytest.raises(apperr.AppError) as caught:
                await st.projects.review_project_join_request(
                    request.id, reviewer, admin, approve, role
                )
            assert caught.value.kind == want, name

            stored = await st.projects.project_join_request(request.id)
            assert stored is not None
            assert stored.status == "pending", name
            assert stored.reviewer_id == 0, name
            assert stored.reviewed_at is None, name
            assert stored.role == "member", name

            after = await st.projects.project("p")
            assert after.members_version == before.members_version, name
        finally:
            await st.close()


async def _viewer_member(st, value: models.Project) -> None:
    value.members.append(models.ProjectMember(user_id=30, role="viewer"))
    await st.projects.put_project(value)


async def _owner_30(st, value: models.Project) -> None:
    value.owner_id = 30
    await st.projects.put_project(value)


async def _owner_40(st, value: models.Project) -> None:
    value.owner_id = 40
    await st.projects.put_project(value)


async def _archive(st, value: models.Project) -> None:
    await st.projects.set_project_archived(value.id, dt.datetime.now(dt.UTC), 10)


async def _revoke_maintainer(st, value: models.Project) -> None:
    value.members[0].role = "member"
    await st.projects.put_project(value)


async def test_project_members_version_protects_replacement():
    st = await repo.open_test()
    try:
        await st.projects.put_project(_project())
        stale = await st.projects.project("p")
        for listed in await st.projects.projects():
            if listed.id == stale.id:
                assert listed.members_version == stale.members_version

        request = await st.projects.create_project_join_request("p", 30, "member", "")
        await st.projects.review_project_join_request(request.id, 20, False, True, "viewer")

        stale.description = "old draft"
        with pytest.raises(repo.ProjectConflictError):
            await st.projects.put_project(stale)

        fresh = await st.projects.project("p")
        assert project_rules.project_member_role(fresh, 30) == "viewer"
        assert fresh.description == ""
        assert fresh.members_version != stale.members_version

        unversioned = copy.deepcopy(fresh)
        unversioned.members_version = ""
        unversioned.members = []
        with pytest.raises(repo.ProjectConflictError):
            await st.projects.put_project(unversioned)

        # Settings-only writes read the roster inside the write transaction.
        settings = models.Project(id="p", name="P", description="new description")
        await st.projects.put_project(settings)
        current = await st.projects.project("p")
        assert current.description == "new description"
        assert current.members_version == fresh.members_version
        assert project_rules.project_member_role(current, 30) == "viewer"

        # A current token still permits intentional role changes and removals.
        current.members = [models.ProjectMember(user_id=20, role="member")]
        await st.projects.put_project(current)
        current = await st.projects.project("p")
        assert project_rules.project_member_role(current, 30) == ""
        assert project_rules.project_member_role(current, 20) == "member"

        with pytest.raises(repo.ProjectConflictError):
            await st.projects.put_project(fresh)
    finally:
        await st.close()


async def test_join_request_rules_and_review_flow():
    st = await repo.open_test()
    try:
        await st.projects.put_project(_project())

        with pytest.raises(apperr.AppError) as missing:
            await st.projects.create_project_join_request("nope", 30, "member", "")
        assert missing.value.kind == apperr.Kind.NOT_FOUND

        with pytest.raises(apperr.AppError) as owner:
            await st.projects.create_project_join_request("p", 10, "member", "")
        assert owner.value.kind == apperr.Kind.CONFLICT
        assert str(owner.value) == "你已经是该项目的 Owner"

        with pytest.raises(apperr.AppError) as member:
            await st.projects.create_project_join_request("p", 20, "member", "")
        assert member.value.kind == apperr.Kind.CONFLICT
        assert str(member.value) == "你已经是该项目的成员"

        request = await st.projects.create_project_join_request("p", 30, "member", "hi")
        assert request.project_id == "p"
        assert request.user_id == 30
        assert request.reason == "hi"
        assert request.status == "pending"
        assert request.reviewed_at is None

        with pytest.raises(apperr.AppError) as pending:
            await st.projects.create_project_join_request("p", 30, "member", "")
        assert pending.value.kind == apperr.Kind.CONFLICT
        assert pending.value.fields["requestId"] == request.id

        listed = await st.projects.project_join_requests(["p"], 0, "pending")
        assert [value.id for value in listed] == [request.id]
        assert await st.projects.project_join_requests([], 30, "") == listed

        with pytest.raises(apperr.AppError) as bad_role:
            await st.projects.review_project_join_request(request.id, 10, False, True, "boss")
        assert bad_role.value.kind == apperr.Kind.INVALID

        approved = await st.projects.review_project_join_request(
            request.id, 20, False, True, "viewer"
        )
        assert approved.status == "approved"
        assert approved.role == "viewer"
        assert approved.reviewer_id == 20
        assert approved.reviewed_at is not None
        value = await st.projects.project("p")
        assert project_rules.project_member_role(value, 30) == "viewer"

        with pytest.raises(apperr.AppError) as settled:
            await st.projects.review_project_join_request(request.id, 10, True, False, "member")
        assert settled.value.kind == apperr.Kind.CONFLICT

        second = await st.projects.create_project_join_request("p", 40, "member", "")
        rejected = await st.projects.review_project_join_request(
            second.id, 10, False, False, "maintainer"
        )
        assert rejected.status == "rejected"
        assert rejected.role == "member"
        value = await st.projects.project("p")
        assert project_rules.project_member_role(value, 40) == ""

        third = await st.projects.create_project_join_request("p", 50, "member", "")
        with pytest.raises(apperr.AppError) as not_mine:
            await st.projects.withdraw_project_join_request(third.id, 40)
        assert not_mine.value.kind == apperr.Kind.NOT_FOUND

        withdrawn = await st.projects.withdraw_project_join_request(third.id, 50)
        assert withdrawn.status == "withdrawn"
        with pytest.raises(apperr.AppError) as already:
            await st.projects.withdraw_project_join_request(third.id, 50)
        assert already.value.kind == apperr.Kind.CONFLICT
        assert str(already.value) == "申请已处理，无法撤回"
    finally:
        await st.close()