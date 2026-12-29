"""Business-domain dictionary and project assignment.

These assertions follow the business-domain and project-assignment paths directly.
"""

from __future__ import annotations

import copy
import datetime as dt

import pytest

from hhcortex import repo
from hhcortex.domain import models


def _domain(domain_id: str, name: str, *, active: bool = True) -> models.BusinessDomain:
    return models.BusinessDomain(id=domain_id, name=name, active=active)


async def test_business_domain_put_list_and_conflict():
    st = await repo.open_test()
    try:
        domains = st.business_domains
        assert await domains.business_domains() == []
        with pytest.raises(repo.BusinessDomainNotFoundError):
            await domains.business_domain("nope")

        with pytest.raises(ValueError, match="业务域标识和名称不能为空"):
            await domains.put_business_domain(models.BusinessDomain(id=" ", name="x"))

        await domains.put_business_domain(_domain("d1", "搜索"))
        await domains.put_business_domain(_domain("d2", "广告", active=False))
        listed = await domains.business_domains()
        assert [value.id for value in listed] == ["d2", "d1"]

        first = await domains.business_domain("d1")
        assert first.name == "搜索"
        assert first.active is True
        assert first.created_at is not None

        with pytest.raises(repo.BusinessDomainConflictError):
            await domains.put_business_domain(_domain("d1", "新名字"))

        updated = copy.deepcopy(first)
        updated.name = " 搜索2 "
        updated.description = "desc"
        await domains.put_business_domain(updated, first.updated_at)
        got = await domains.business_domain("d1")
        assert got.name == "搜索2"
        assert got.description == "desc"
        assert got.created_at == first.created_at
        assert got.updated_at >= first.updated_at

        with pytest.raises(repo.BusinessDomainConflictError):
            await domains.put_business_domain(updated, first.updated_at)
    finally:
        await st.close()


async def test_project_business_domain_assignment_is_compare_and_swap():
    st = await repo.open_test()
    try:
        domains = st.business_domains
        await domains.put_business_domain(_domain("d1", "搜索"))
        await domains.put_business_domain(_domain("off", "停用", active=False))
        project = models.Project(id="p", key="P", name="P", owner_id=7)
        await st.projects.create_project(project)

        with pytest.raises(repo.BusinessAssignmentForbiddenError):
            await domains.set_project_business_domain("p", "", "d1", 8, "", True)

        await domains.set_project_business_domain("p", "", "d1", 7, "初次归属", True)
        stored = await st.projects.project("p")
        assert stored.business_domain_id == "d1"

        with pytest.raises(repo.BusinessAssignmentConflictError):
            await domains.set_project_business_domain("p", "", "off", 7, "", False)

        with pytest.raises(repo.BusinessDomainNotFoundError):
            await domains.set_project_business_domain("p", "d1", "nope", 7, "", False)

        with pytest.raises(ValueError, match="已停用的业务域不能接收项目"):
            await domains.set_project_business_domain("p", "d1", "off", 7, "", False)

        # No-op assignments never append history.
        await domains.set_project_business_domain("p", "d1", "d1", 7, "", False)
        assert len(await domains.project_business_domain_history("p")) == 1

        await domains.set_project_business_domain("p", "d1", "", 7, " 清理 ", False)
        stored = await st.projects.project("p")
        assert stored.business_domain_id == ""

        history = await domains.project_business_domain_history("p")
        assert [value.from_domain_id for value in history] == ["d1", ""]
        assert [value.to_domain_id for value in history] == ["", "d1"]
        assert history[0].reason == "清理"
        assert history[1].reason == "初次归属"
        assert history[0].actor_id == 7
        assert isinstance(history[0].id, int)

        with pytest.raises(repo.BusinessDomainNotFoundError):
            await domains.set_project_business_domain("nope", "", "d1", 7, "", False)
    finally:
        await st.close()


async def test_project_settings_save_keeps_business_domain():
    st = await repo.open_test()
    try:
        await st.business_domains.put_business_domain(_domain("d1", "搜索"))
        project = models.Project(id="p", key="P", name="P", owner_id=7)
        await st.projects.create_project(project)
        await st.business_domains.set_project_business_domain("p", "", "d1", 7, "", True)

        stale = models.Project(id="p", name="P2")
        stale.business_domain_id = ""
        await st.projects.put_project(stale)

        stored = await st.projects.project("p")
        assert stored.name == "P2"
        assert stored.business_domain_id == "d1"
        assert stored.updated_at is not None
        assert stored.updated_at.tzinfo is None
        assert (stored.updated_at - dt.datetime.now(dt.UTC).replace(tzinfo=None)) < dt.timedelta(
            minutes=5
        )
    finally:
        await st.close()