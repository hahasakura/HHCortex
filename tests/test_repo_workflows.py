"""Workflow publish and generic store tests."""

from __future__ import annotations

import pytest

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.domain.user import DomainError
from hhcortex.repo import catalog as catalog_mod
from hhcortex.repo.opentest import seed_test_generic_templates


async def _store_with_generic_templates():
    st = await repo.open_test()
    await seed_test_generic_templates(st)
    return st


def test_default_workflow_id_matches_source_defaults():
    assert repo.default_workflow_id("gongfeng", "") == catalog_mod.ISSUE_FIX_WORKFLOW_ID
    assert (
        repo.default_workflow_id("tapd", "requirement")
        == catalog_mod.REQUIREMENT_WORKFLOW_ID
    )
    assert (
        repo.default_workflow_id("local", "issue") == catalog_mod.ISSUE_FIX_WORKFLOW_ID
    )


async def test_generic_templates_live_in_dedicated_table():
    st = await _store_with_generic_templates()
    try:
        catalog = st.catalog
        for template_id in (
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID,
            catalog_mod.GENERIC_PRODUCT_DELIVERY_WORKFLOW_ID,
            catalog_mod.GENERIC_FRONTEND_DELIVERY_WORKFLOW_ID,
        ):
            assert await catalog.stored_workflow(template_id) is None
            template = await catalog.generic_template_by_workflow(template_id)
            assert template is not None
            assert template.workflow.generic is True
            assert template.workflow.id == template_id
            workflow = await catalog.workflow(template_id)
            assert workflow is not None and workflow.generic is True

        listed = await catalog.workflows()
        assert sum(1 for workflow in listed if workflow.generic) >= 3
    finally:
        await st.close()


async def test_workflow_first_publish_uses_version_one():
    for generic in (False, True):
        st = await _store_with_generic_templates()
        try:
            catalog = st.catalog
            draft = models.WorkflowDefinition(
                id="first-publish", name="First publish", status="draft", version=1, revision=1
            )
            if generic:
                await catalog.put_generic_template(catalog_mod.GenericTemplate(workflow=draft))

                async def save(value, _catalog=catalog):
                    await _catalog.update_generic_workflow(value)

                publish = catalog.publish_generic_workflow
            else:
                await catalog.put_workflow(draft)

                async def save(value, _catalog=catalog):
                    await _catalog.put_workflow(value)

                publish = catalog.publish_workflow

            draft = await catalog.workflow(draft.id)
            draft.description = "Saved before publishing"
            await save(draft)

            draft = await catalog.workflow(draft.id)
            assert draft.status == "draft"
            assert draft.version == 1
            assert draft.published_revision == 0

            first = await publish(draft.id)
            assert first.status == "published"
            assert first.version == 1
            assert first.published_revision == first.revision
            assert first.revision > draft.revision

            again = await publish(draft.id)
            assert again.version == first.version
            assert again.revision == first.revision

            first.status = "draft"
            first.description = "Saved after publishing v1"
            await save(first)

            second = await publish(draft.id)
            assert second.version == 2
            assert second.published_revision == second.revision
        finally:
            await st.close()


async def test_workflow_publish_only_after_changes():
    for generic in (False, True):
        st = await _store_with_generic_templates()
        try:
            catalog = st.catalog
            workflow_id = "publish-check"
            if generic:
                workflow_id = catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID

                async def save(value, _catalog=catalog):
                    await _catalog.update_generic_workflow(value)

                publish = catalog.publish_generic_workflow
            else:

                async def save(value, _catalog=catalog):
                    await _catalog.put_workflow(value)

                publish = catalog.publish_workflow
                await save(
                    models.WorkflowDefinition(
                        id=workflow_id, name="Publish check", status="published"
                    )
                )

            before = await catalog.workflow(workflow_id)
            unchanged = await publish(workflow_id)
            assert unchanged.version == before.version
            assert unchanged.revision == before.revision

            await save(unchanged)
            unchanged = await catalog.workflow(workflow_id)
            assert unchanged.revision == before.revision

            unchanged.description = "edited script configuration"
            await save(unchanged)
            changed = await catalog.workflow(workflow_id)
            assert catalog_mod.workflow_needs_publish(changed)

            published = await publish(workflow_id)
            assert published.version == before.version + 1
            assert published.published_revision == published.revision

            for _ in range(3):
                await save(published)
                repeated = await publish(workflow_id)
                assert repeated.version == published.version
                assert repeated.revision == published.revision

            published.description = "another edit"
            published.published_revision = published.revision + 1
            await save(published)
            again = await catalog.workflow(workflow_id)
            assert catalog_mod.workflow_needs_publish(again)
        finally:
            await st.close()


async def test_update_generic_workflow_guards_stale_writes_and_keeps_history():
    st = await _store_with_generic_templates()
    try:
        catalog = st.catalog
        before = await catalog.generic_workflow_by_id(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        )
        first = models.WorkflowDefinition.from_wire(before.to_wire())
        first.description = "admin A"
        saved = await catalog.update_generic_workflow(first)
        assert saved.revision == before.revision + 1

        stale = models.WorkflowDefinition.from_wire(before.to_wire())
        stale.description = "admin B"
        with pytest.raises(ValueError, match="revision conflict"):
            await catalog.update_generic_workflow(stale)

        current = await catalog.generic_workflow_by_id(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        )
        assert current.description == "admin A"
        revisions = await catalog.revisions(
            "workflow", catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        )
        assert revisions
    finally:
        await st.close()


async def test_generic_template_writes_reject_invalid_published_dag():
    st = await _store_with_generic_templates()
    try:
        catalog = st.catalog
        before = await catalog.generic_template_by_workflow(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        )
        invalid = models.WorkflowDefinition.from_wire(before.workflow.to_wire())
        invalid.status = "published"
        node_id = invalid.nodes[0].id
        invalid.edges = [models.WorkflowEdge(source=node_id, target=node_id)]

        with pytest.raises(DomainError, match="workflow must be a DAG"):
            await catalog.update_generic_workflow(invalid)
        with pytest.raises(DomainError, match="workflow must be a DAG"):
            await catalog.put_generic_template(
                catalog_mod.GenericTemplate(workflow=invalid)
            )

        saved = await catalog.generic_workflow_by_id(before.workflow.id)
        assert saved.revision == before.workflow.revision
        assert catalog_mod.workflow_content(saved) == catalog_mod.workflow_content(
            before.workflow
        )
        assert not await catalog.revisions("workflow", saved.id)
    finally:
        await st.close()


async def test_update_generic_agent_stays_in_template_and_ignores_project_catalog():
    st = await _store_with_generic_templates()
    try:
        catalog = st.catalog
        await st.projects.put_project(
            models.Project(id="skillhub", key="SH", name="SkillHub")
        )
        hijack = models.AgentDefinition(
            id=catalog_mod.GENERIC_AGENT_REVIEW,
            name="SkillHub 评审",
            project_id="skillhub",
            version=9,
            prompt="project copy",
        )
        await catalog.put_agent(hijack)

        template = await catalog.generic_template_by_workflow(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        )
        review = next(
            (agent for agent in template.agents if agent.id == catalog_mod.GENERIC_AGENT_REVIEW),
            None,
        )
        assert review is not None
        review.prompt = "platform review instructions"
        saved = await catalog.update_generic_agent(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID, review
        )
        assert saved.project_id == ""
        assert saved.prompt == "platform review instructions"

        got = await catalog.generic_agent_by_id(catalog_mod.GENERIC_AGENT_REVIEW)
        assert got.prompt == "platform review instructions"

        project_copy = await catalog.agent(catalog_mod.GENERIC_AGENT_REVIEW)
        assert project_copy.prompt == "project copy"
        assert project_copy.project_id == "skillhub"

        with pytest.raises(ValueError):
            await catalog.update_generic_agent(
                catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID,
                models.AgentDefinition(id="skillhub-reviewer"),
            )
    finally:
        await st.close()


async def test_update_generic_agent_rejects_stale_write():
    st = await _store_with_generic_templates()
    try:
        catalog = st.catalog
        base = await catalog.generic_agent_by_id(catalog_mod.GENERIC_AGENT_REVIEW)
        first = models.AgentDefinition.from_wire(base.to_wire())
        second = models.AgentDefinition.from_wire(base.to_wire())
        first.description = "先保存的人写的"
        first.version = base.version
        saved = await catalog.update_generic_agent(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID, first
        )
        assert saved.version == base.version + 1

        second.description = "后保存的人写的"
        second.version = base.version
        with pytest.raises(ValueError):
            await catalog.update_generic_agent(
                catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID, second
            )

        got = await catalog.generic_agent_by_id(catalog_mod.GENERIC_AGENT_REVIEW)
        assert got.description == "先保存的人写的"
    finally:
        await st.close()


async def test_update_generic_agent_accepts_unversioned_write():
    st = await _store_with_generic_templates()
    try:
        catalog = st.catalog
        base = await catalog.generic_agent_by_id(catalog_mod.GENERIC_AGENT_REVIEW)
        patch = models.AgentDefinition.from_wire(base.to_wire())
        patch.version = 0
        patch.description = "脚本改的"
        saved = await catalog.update_generic_agent(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID, patch
        )
        assert saved.version == base.version + 1
    finally:
        await st.close()


async def test_publish_generic_workflow():
    st = await _store_with_generic_templates()
    try:
        catalog = st.catalog
        before = await catalog.generic_workflow_by_id(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        )
        before.description += " updated"
        await catalog.update_generic_workflow(before)
        published = await catalog.publish_generic_workflow(
            catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
        )
        assert published.status == "published"
        assert published.version == before.version + 1
    finally:
        await st.close()