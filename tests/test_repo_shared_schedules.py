"""Shared schedule and asset tests."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time

import pytest
import sqlalchemy.ext.asyncio as sa_asyncio
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.domain import preview_build as preview_build_domain
from hhcortex.domain.shared_schedule import shared_schedule_version_has_asset
from hhcortex.repo import catalog as catalog_mod
from hhcortex.repo._db import json_text
from hhcortex.repo.catalog_files import SkillFileInput
from hhcortex.repo.opentest import TEST_NATIVE_SANDBOX_ID, seed_test_generic_templates

_WRITE_SQL_RE = re.compile(
    r"^(?:INSERT(?:\s+OR\s+IGNORE|\s+IGNORE)?\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)"
    r"\s+[`\"]?(\w+)[`\"]?",
    re.IGNORECASE,
)


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


class _InjectedWriteFailure(RuntimeError):
    """Simulates a database write error inside a publish transaction."""


@contextlib.contextmanager
def _fail_writes_to(table: str):
    """Make every write statement targeting ``table`` fail before it runs."""
    state = {"table": table, "hits": 0}
    original = sa_asyncio.AsyncConnection.execute

    async def execute(conn, statement, *args, **kwargs):
        normalized = " ".join(str(statement).split())
        match = _WRITE_SQL_RE.match(normalized)
        if match is not None and match.group(1) == state["table"]:
            state["hits"] += 1
            raise _InjectedWriteFailure("injected publish write failure")
        return await original(conn, statement, *args, **kwargs)

    sa_asyncio.AsyncConnection.execute = execute
    try:
        yield state
    finally:
        sa_asyncio.AsyncConnection.execute = original


def _has_cause(err: BaseException | None, kind: type[BaseException]) -> bool:
    seen: set[int] = set()
    while err is not None and id(err) not in seen:
        if isinstance(err, kind):
            return True
        seen.add(id(err))
        err = err.__cause__ or err.__context__
    return False


async def _update_workflow_payload(st: repo.MysqlStore, workflow: models.WorkflowDefinition) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(
            text("UPDATE workflows SET payload = :payload WHERE id = :id"),
            {"payload": json_text(workflow), "id": workflow.id},
        )


@pytest.fixture
async def store() -> repo.MysqlStore:
    st = await repo.open_test()
    try:
        yield st
    finally:
        await st.close()


async def _cleanup_shared(st: repo.MysqlStore, prefix: str, shared_id: str) -> None:
    if not st.is_mysql():
        return
    async with st.engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM shared_schedule_versions WHERE shared_task_id = :id"),
            {"id": shared_id},
        )
        await conn.execute(
            text("DELETE FROM schedule_jobs WHERE id = :id"), {"id": prefix}
        )


@pytest.mark.parametrize("backend", ["sqlite", "mysql"])
async def test_shared_schedule_immutable_versions(backend: str) -> None:
    peer: repo.MysqlStore | None = None
    if backend == "sqlite":
        st = await repo.open_test()
        peer = st
    else:
        dsn = _dsn()
        st = await repo.open_store(dsn)
        peer = await repo.open_store(dsn)
        if not st.is_mysql():
            raise AssertionError("MySQL acceptance requires the real MySQL dialect")
    prefix = f"shared-test-{time.time_ns()}"
    shared_id = "shared-" + hashlib.sha256(
        (prefix + "\x00" + prefix).encode("utf-8")
    ).hexdigest()[:32]
    try:
        job = models.ScheduleJob(
            id=prefix,
            project_id=prefix,
            name="Source",
            skip_dispatch=True,
            assistant_prompt="Source prompt",
        )
        await st.catalog.put_schedule_job(job)
        value = models.SharedScheduleVersion(
            name="Shared", prompt="Original", source_project_name="Payments"
        )
        first = await st.catalog.publish_shared_schedule(
            job.id, job.project_id, value, 0
        )
        try:
            assert first.version == 1
            assert first.source_job_id == job.id
            assert first.created_at is not None
            assert first.id == shared_id

            async def publish(index: int) -> models.SharedScheduleVersion:
                writer = st if index % 2 == 0 else peer
                return await writer.catalog.publish_shared_schedule(
                    job.id, job.project_id, value, 1
                )

            results = await asyncio.gather(
                *(publish(i) for i in range(6)), return_exceptions=True
            )
            count = 0
            for result in results:
                if isinstance(result, repo.SharedScheduleVersionConflictError):
                    continue
                assert not isinstance(result, BaseException), (
                    f"unexpected publication error: {result!r}"
                )
                count += 1
            assert count == 1, f"concurrent publications={count}"

            value.prompt = "Latest"
            for base in range(2, 23):
                await st.catalog.publish_shared_schedule(
                    job.id, job.project_id, value, base
                )
            versions = await st.catalog.shared_schedule_versions(first.id)
            assert len(versions) == 23
            original = await st.catalog.shared_schedule_version(first.id, 1)
            assert original.prompt == "Original"
            latest = await st.catalog.shared_schedule_tasks()
            found = [item for item in latest if item.id == first.id]
            assert found, "publication missing from catalog"
            assert found[0].version == 23
            assert found[0].prompt == "Latest"

            job.shared_task_id = first.id
            await st.catalog.put_schedule_job(job)
            with pytest.raises(ValueError):
                await st.catalog.publish_shared_schedule(
                    job.id, job.project_id, value, 23
                )
            await st.catalog.delete_schedule_job(job.id)
            kept = await st.catalog.shared_schedule_version(first.id, 1)
            assert kept.prompt == "Original"
        finally:
            await _cleanup_shared(st, prefix, shared_id)
    finally:
        if peer is not None and peer is not st:
            await peer.close()
        await st.close()


async def test_shared_schedule_pins_only_direct_references(store: repo.MysqlStore) -> None:
    catalog = store.catalog
    role = models.AgentDefinition(
        id="source-role",
        name="Role",
        project_id="source",
        shared=True,
        rules=["source-rule"],
        skills=["source-skill"],
    )
    skill = models.SkillDefinition(id="source-skill", name="Skill", project_id="source")
    external = models.SkillDefinition(
        id="external", name="Library", project_id="library", shared=True
    )
    await catalog.put_rule(
        models.RuleDefinition(id="source-rule", name="Rule", project_id="source")
    )
    await catalog.put_skill(skill)
    await catalog.put_skill(external)
    await catalog.put_agent(role)
    before_role = await catalog.agent(role.id)
    job = models.ScheduleJob(
        id="source-job",
        name="Job",
        project_id="source",
        skip_dispatch=True,
        assistant_prompt="inspect",
        references=[
            models.AssistantReference(type="agent", id=role.id),
            models.AssistantReference(type="skill", id=external.id),
        ],
    )
    await catalog.put_schedule_job(job)
    v = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(
            name="Published",
            prompt="inspect",
            references=[models.AssistantReference(type="skill", id="forged")],
        ),
        0,
    )
    assert len(v.references) == 2
    assert v.references[0].id == role.id
    assert shared_schedule_version_has_asset(v, "agent", role.id)
    assert shared_schedule_version_has_asset(v, "skill", external.id)
    assert not shared_schedule_version_has_asset(v, "rule", "source-rule")
    assert not shared_schedule_version_has_asset(v, "skill", skill.id)
    await catalog.validate_shared_schedule_assets(v)
    saved_role = await catalog.agent(role.id)
    saved_skill = await catalog.skill(skill.id)
    assert before_role == saved_role
    assert len(await catalog.revisions("agent", role.id)) == 0
    assert not saved_skill.shared

    # Permission is checked again after publication, rather than inferred
    # from the subscriber's membership of the publishing project.
    external.shared = False
    await catalog.put_skill(external)
    with pytest.raises(repo.SharedScheduleReferencesError):
        await catalog.validate_shared_schedule_assets(v)
    external.shared = True
    await catalog.put_skill(external)
    await catalog.validate_shared_schedule_assets(v)
    await catalog.put_skill(
        models.SkillDefinition(id="later", name="Later", project_id="source")
    )
    role.skills.append("later")
    await catalog.put_agent(role)
    await catalog.validate_shared_schedule_assets(v)
    v2 = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Updated", prompt="inspect"),
        1,
    )
    await catalog.validate_shared_schedule_assets(v2)
    assert shared_schedule_version_has_asset(v2, "agent", role.id)
    assert not shared_schedule_version_has_asset(v2, "skill", "later")


@pytest.mark.parametrize("typ", ["issue", "repository", "run", "unknown"])
async def test_shared_schedule_rejects_entire_publication_for_unshareable_references(
    store: repo.MysqlStore, typ: str
) -> None:
    catalog = store.catalog
    job = models.ScheduleJob(
        id="blocked-" + typ,
        name="Job",
        project_id="source",
        skip_dispatch=True,
        assistant_prompt="inspect",
        references=[models.AssistantReference(type=typ, id="private")],
    )
    await catalog.put_schedule_job(job)
    with pytest.raises(repo.SharedScheduleReferencesError):
        await catalog.publish_shared_schedule(
            job.id,
            job.project_id,
            models.SharedScheduleVersion(name="Blocked", prompt="inspect"),
            0,
        )
    saved = await catalog.schedule_job(job.id)
    assert saved is not None and len(saved.references) == 1
    assert await catalog.shared_schedule_tasks() == []


async def test_shared_schedule_shares_private_skill_and_preserves_stored_files(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    skill = models.SkillDefinition(
        id="private-skill",
        name="Private",
        project_id="source",
        content="# Skill",
        files={"scripts/check.sh": "echo check"},
        source=models.SkillSource(
            provider=constants.SkillSourceSkillHub,
            namespace="owner",
            slug="skill",
            version="1.0",
        ),
    )
    await catalog.put_skill(skill)
    await catalog.put_skill_files(
        skill.id,
        [
            SkillFileInput(
                path="assets/data.bin", content=b"\x00\x01\xff", mode=0o644
            )
        ],
    )
    before = await catalog.skill(skill.id)
    files = await catalog.skill_file_contents(skill.id)
    job = models.ScheduleJob(
        id="private-direct",
        name="Private",
        project_id="source",
        skip_dispatch=True,
        assistant_prompt="inspect",
        references=[models.AssistantReference(type="skill", id=skill.id)],
    )
    await catalog.put_schedule_job(job)
    v = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Published", prompt="inspect"),
        0,
    )
    assert len(v.assets) == 1
    assert shared_schedule_version_has_asset(v, "skill", skill.id)
    saved = await catalog.skill(skill.id)
    before.shared = True
    before.updated_at = saved.updated_at
    assert before == saved
    assert files == await catalog.skill_file_contents(skill.id)
    await catalog.validate_shared_schedule_assets(v)
    saved.shared = False
    await catalog.put_skill(saved)
    with pytest.raises(repo.SharedScheduleReferencesError):
        await catalog.validate_shared_schedule_assets(v)
    current = await catalog.skill(skill.id)
    assert not current.shared


async def test_shared_schedule_canonical_references_and_ownership(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    skill = models.SkillDefinition(
        id="canonical-skill", name="Actual skill", project_id="source", shared=True
    )
    await catalog.put_skill(skill)
    job = models.ScheduleJob(
        id="canonical-job",
        name="Job",
        project_id="source",
        skip_dispatch=True,
        assistant_prompt="inspect",
        references=[
            models.AssistantReference(
                type=" skill ",
                id=" canonical-skill ",
                name="forged",
                project_id="forged",
                project_name="forged",
                element=models.AssistantPageElement(),
            ),
            models.AssistantReference(type="skill", id=skill.id),
        ],
    )
    await catalog.put_schedule_job(job)
    v = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Shared", prompt="inspect"),
        0,
    )
    want = models.AssistantReference(
        type="skill", id=skill.id, name=skill.name, project_id=skill.project_id
    )
    assert len(v.references) == 1
    assert v.references[0] == want
    assert len(v.assets) == 1
    await catalog.validate_shared_schedule_assets(v)
    skill.project_id = "other"
    await catalog.put_skill(skill)
    with pytest.raises(repo.SharedScheduleReferencesError):
        await catalog.validate_shared_schedule_assets(v)


async def test_shared_schedule_does_not_pin_sop_dependencies(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    await catalog.put_sandbox(
        models.SandboxProfile(
            id="sandbox",
            name="Sandbox",
            project_id="source",
            driver="docker",
            dockerfile=models.SandboxDockerfile(content="FROM scratch"),
        )
    )
    await catalog.put_sandbox(
        models.SandboxProfile(
            id="native",
            name="Native",
            project_id="source",
            driver="native",
            environment={"MODE": "test"},
        )
    )
    await catalog.put_workflow(
        models.WorkflowDefinition(
            id="child",
            name="Child",
            project_id="source",
            sandbox_profile_id="native",
            nodes=[models.WorkflowNode(id="approve", type="approval", name="Approve")],
        )
    )
    await catalog.put_workflow(
        models.WorkflowDefinition(
            id="parent",
            name="Parent",
            project_id="source",
            shared=True,
            sandbox_profile_id="sandbox",
            nodes=[
                models.WorkflowNode(
                    id="child", type="sop", sop_workflow_id="child", name="Child"
                )
            ],
        )
    )
    job = models.ScheduleJob(
        id="sop-task",
        name="LOOP task",
        project_id="source",
        skip_dispatch=True,
        assistant_prompt="start",
        references=[models.AssistantReference(type="sop", id="parent")],
    )
    await catalog.put_schedule_job(job)
    v = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="LOOP task", prompt="start"),
        0,
    )
    assert shared_schedule_version_has_asset(v, "sop", "parent")
    assert not shared_schedule_version_has_asset(v, "sop", "child")
    assert not shared_schedule_version_has_asset(v, "sandbox", "sandbox")
    assert not shared_schedule_version_has_asset(v, "sandbox", "native")
    profile = await catalog.sandbox("sandbox")
    profile.project_id = "foreign"
    profile.shared = False
    await catalog.put_sandbox(profile)
    await catalog.validate_shared_schedule_assets(v)
    await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Updated", prompt="start"),
        1,
    )
    versions = await catalog.shared_schedule_versions(v.id)
    assert len(versions) == 2


async def test_shared_schedule_sop_preserves_template_fallbacks_and_built_in_preview(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    await seed_test_generic_templates(store)
    await catalog.put_agent(
        models.AgentDefinition(
            id=catalog_mod.GENERIC_AGENT_REQUIREMENT,
            name="Project override",
            project_id="source",
            skills=["not-in-template"],
        )
    )
    await catalog.put_rule(
        models.RuleDefinition(
            id=catalog_mod.GENERIC_RULE_CORE, name="Foreign override", project_id="other"
        )
    )
    job = models.ScheduleJob(
        id="template-task",
        name="Template",
        project_id="source",
        skip_dispatch=True,
        assistant_prompt="start",
        references=[
            models.AssistantReference(
                type="sop", id=catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
            )
        ],
    )
    await catalog.put_schedule_job(job)
    v = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Template", prompt="start"),
        0,
    )
    await catalog.validate_shared_schedule_assets(v)
    assert shared_schedule_version_has_asset(
        v, "sop", catalog_mod.GENERIC_BACKEND_DELIVERY_WORKFLOW_ID
    )
    assert not shared_schedule_version_has_asset(v, "rule", catalog_mod.GENERIC_RULE_CORE)
    assert not shared_schedule_version_has_asset(v, "skill", "not-in-template")

    # The preview builder is an engine-generated role, not a catalog asset.
    wf = models.WorkflowDefinition(
        id="preview-sop",
        name="Preview",
        project_id="source",
        shared=True,
        sandbox_profile_id=TEST_NATIVE_SANDBOX_ID,
        preview=models.PreviewContract(enabled=True),
        nodes=[models.WorkflowNode(id="approve", type="approval", name="Approve")],
    )
    wf = preview_build_domain.attach_preview_build(wf)
    await catalog.put_workflow(wf)
    job.id = "preview-task"
    job.references = [models.AssistantReference(type="sop", id=wf.id)]
    await catalog.put_schedule_job(job)
    preview = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Preview", prompt="start"),
        0,
    )
    await catalog.validate_shared_schedule_assets(preview)
    assert not shared_schedule_version_has_asset(
        preview, "agent", constants.PreviewBuildAgentID
    )


async def test_shared_schedule_shares_private_agent_through_catalog_boundary(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    await catalog.put_rule(
        models.RuleDefinition(id="owned-rule", name="Rule", project_id="source")
    )
    await catalog.put_skill(
        models.SkillDefinition(id="owned-skill", name="Skill", project_id="source")
    )
    role = models.AgentDefinition(
        id="private-role",
        name="Role",
        project_id="source",
        rules=["owned-rule"],
        skills=["owned-skill"],
    )
    await catalog.put_agent(role)
    job = models.ScheduleJob(
        id="agent-task",
        name="Task",
        project_id="source",
        skip_dispatch=True,
        assistant_prompt="inspect",
        references=[models.AssistantReference(type="agent", id=role.id)],
    )
    await catalog.put_schedule_job(job)
    v = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Shared", prompt="inspect"),
        0,
    )
    agent = await catalog.agent(role.id)
    rule = await catalog.rule("owned-rule")
    skill = await catalog.skill("owned-skill")
    assert agent.shared and rule.shared and skill.shared
    assert len(v.assets) == 1
    assert shared_schedule_version_has_asset(v, "agent", role.id)
    assert len(await catalog.revisions("agent", role.id)) == 1


async def test_shared_schedule_reuses_external_shared_agent_without_cascading(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    await catalog.put_skill(
        models.SkillDefinition(id="library-skill", name="Skill", project_id="library")
    )
    await catalog.put_agent(
        models.AgentDefinition(
            id="library-role",
            name="Role",
            project_id="library",
            shared=True,
            skills=["library-skill"],
        )
    )
    before_role = await catalog.agent("library-role")
    before_skill = await catalog.skill("library-skill")
    job = models.ScheduleJob(
        id="library-task",
        name="Task",
        project_id="source",
        skip_dispatch=True,
        references=[models.AssistantReference(type="agent", id="library-role")],
    )
    await catalog.put_schedule_job(job)
    v = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Shared", prompt="inspect"),
        0,
    )
    after_role = await catalog.agent("library-role")
    after_skill = await catalog.skill("library-skill")
    assert before_role == after_role
    assert before_skill == after_skill
    assert len(await catalog.revisions("agent", before_role.id)) == 0
    assert len(v.assets) == 1
    assert v.assets[0].project_id == "library"


async def test_shared_schedule_only_owner_can_repair_legacy_sop_role_sharing(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    role = models.AgentDefinition(id="source-role", name="Role", project_id="source")
    await catalog.put_agent(role)
    wf = models.WorkflowDefinition(
        id="legacy-sop",
        name="Legacy LOOP",
        project_id="source",
        nodes=[models.WorkflowNode(id="work", type="agent", agent_id=role.id)],
    )
    await catalog.put_workflow(wf)
    wf = await catalog.workflow(wf.id)
    # Older publications could leave a shared LOOP pointing at a private role.
    wf.shared = True
    await _update_workflow_payload(store, wf)
    for project in ("subscriber", "source"):
        job = models.ScheduleJob(
            id=project + "-job",
            name="Job",
            project_id=project,
            skip_dispatch=True,
            references=[models.AssistantReference(type="sop", id=wf.id)],
        )
        await catalog.put_schedule_job(job)
        await catalog.publish_shared_schedule(
            job.id,
            project,
            models.SharedScheduleVersion(name="Shared", prompt="inspect"),
            0,
        )
        saved = await catalog.agent(role.id)
        assert saved.shared == (project == "source"), (
            f"publishing from {project} left source role shared={saved.shared}"
        )
    stored = await catalog.workflow(wf.id)
    assert stored.revision == wf.revision


async def test_shared_workflow_rejected_save_rolls_back_role_sharing(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    rule = models.RuleDefinition(
        id="rollback-wf-rule", name="Rule", project_id="source", content="check"
    )
    skill = models.SkillDefinition(
        id="rollback-wf-skill", name="Skill", project_id="source", content="# Skill"
    )
    role = models.AgentDefinition(
        id="rollback-reviewer",
        name="Reviewer",
        project_id="source",
        rules=[rule.id],
        skills=[skill.id],
    )
    await catalog.put_rule(rule)
    await catalog.put_skill(skill)
    await catalog.put_agent(role)
    wf = models.WorkflowDefinition(
        id="review",
        name="Review",
        project_id="source",
        shared=True,
        nodes=[models.WorkflowNode(id="review", type="agent", agent_id=role.id)],
        notifications=[
            models.NotificationBinding(
                bot_id="local-bot", scope="run", events=["succeeded"]
            )
        ],
    )
    with pytest.raises(ValueError, match="通知绑定"):
        await catalog.put_workflow(wf)
    saved_role = await catalog.agent(role.id)
    saved_rule = await catalog.rule(rule.id)
    saved_skill = await catalog.skill(skill.id)
    assert not saved_role.shared
    assert not saved_rule.shared
    assert not saved_skill.shared
    assert len(await catalog.revisions("agent", role.id)) == 0
    assert await catalog.workflow(wf.id) is None

    wf.notifications = []
    await catalog.put_workflow(wf)
    saved_role = await catalog.agent(role.id)
    saved_rule = await catalog.rule(rule.id)
    saved_skill = await catalog.skill(skill.id)
    assert saved_role.shared and saved_rule.shared and saved_skill.shared


@pytest.mark.parametrize(
    ("case", "private_sandbox", "notifications", "missing_agent", "want_error"),
    [
        ("shared sandbox", False, False, False, ""),
        ("private sandbox", True, False, False, "共享 LOOP 只能使用已共享的沙箱"),
        (
            "project notifications",
            False,
            True,
            False,
            "通知绑定只能保存在本项目流程中",
        ),
        ("missing bound agent", False, False, True, "不存在"),
    ],
)
async def test_shared_schedule_private_sop_uses_existing_sharing_checks(
    case: str,
    private_sandbox: bool,
    notifications: bool,
    missing_agent: bool,
    want_error: str,
) -> None:
    st = await repo.open_test()
    try:
        catalog = st.catalog
        await catalog.put_skill(
            models.SkillDefinition(id="first-skill", name="Skill", project_id="source")
        )
        profile = models.SandboxProfile(
            id="sop-sandbox",
            name="Sandbox",
            project_id="source",
            driver="native",
            shared=not private_sandbox,
        )
        await catalog.put_sandbox(profile)
        wf = models.WorkflowDefinition(
            id="private-sop",
            name="LOOP",
            project_id="source",
            sandbox_profile_id=profile.id,
            status="draft",
            version=4,
            nodes=[models.WorkflowNode(id="approve", name="Approve", type="approval")],
        )
        if missing_agent:
            wf.nodes = [
                models.WorkflowNode(
                    id="agent", name="Missing", type="agent", agent_id="missing"
                )
            ]
        await catalog.put_workflow(wf)
        if notifications:
            # Seed an existing project binding without depending on external
            # Bot installation; sharing must reject it before querying a Bot.
            wf = await catalog.workflow(wf.id)
            wf.notifications = [
                models.NotificationBinding(
                    bot_id="project-bot", scope="run", events=["succeeded"]
                )
            ]
            await _update_workflow_payload(st, wf)
        before = await catalog.workflow(wf.id)
        before_skill = await catalog.skill("first-skill")
        job = models.ScheduleJob(
            id="sop-job",
            name="Task",
            project_id="source",
            skip_dispatch=True,
            references=[
                models.AssistantReference(type="skill", id="first-skill"),
                models.AssistantReference(type="sop", id=wf.id),
            ],
        )
        await catalog.put_schedule_job(job)
        err: Exception | None = None
        v: models.SharedScheduleVersion | None = None
        try:
            v = await catalog.publish_shared_schedule(
                job.id,
                job.project_id,
                models.SharedScheduleVersion(name="Shared", prompt="inspect"),
                0,
            )
        except Exception as exc:
            err = exc
        after = await catalog.workflow(wf.id)
        after_skill = await catalog.skill("first-skill")
        if want_error:
            assert isinstance(err, repo.SharedScheduleReferencesError), case
            assert want_error in str(err), case
            assert before == after, case
            assert before_skill == after_skill, case
            assert len(await catalog.revisions("workflow", wf.id)) == 0, case
            assert await catalog.shared_schedule_tasks() == [], case
            return
        assert err is None, f"{case}: {err!r}"
        assert after.shared and after_skill.shared
        assert after.status == before.status
        assert after.version == before.version
        assert after.revision == before.revision + 1
        assert after.published_revision == before.published_revision
        current_profile = await catalog.sandbox(profile.id)
        assert current_profile.shared == profile.shared
        assert len(v.assets) == 2
        assert not shared_schedule_version_has_asset(v, "sandbox", profile.id)
    finally:
        await st.close()


@pytest.mark.parametrize("table", ["agents", "shared_schedule_versions"])
async def test_shared_schedule_publishing_write_failure_rolls_back_assets_and_revisions(
    table: str,
) -> None:
    st = await repo.open_test()
    try:
        catalog = st.catalog
        await catalog.put_rule(
            models.RuleDefinition(id="rollback-rule", name="Rule", project_id="source")
        )
        await catalog.put_skill(
            models.SkillDefinition(id="rollback-skill", name="Skill", project_id="source")
        )
        await catalog.put_agent(
            models.AgentDefinition(
                id="rollback-agent",
                name="Agent",
                project_id="source",
                rules=["rollback-rule"],
                skills=["rollback-skill"],
            )
        )
        before_role = await catalog.agent("rollback-agent")
        before_rule = await catalog.rule("rollback-rule")
        before_skill = await catalog.skill("rollback-skill")
        job = models.ScheduleJob(
            id="rollback-job",
            name="Task",
            project_id="source",
            skip_dispatch=True,
            references=[
                models.AssistantReference(type="agent", id="rollback-agent")
            ],
        )
        await catalog.put_schedule_job(job)
        caught: BaseException | None = None
        with _fail_writes_to(table) as state:
            try:
                await catalog.publish_shared_schedule(
                    job.id,
                    job.project_id,
                    models.SharedScheduleVersion(name="Shared", prompt="inspect"),
                    0,
                )
            except BaseException as exc:
                caught = exc
        assert state["hits"] > 0
        assert caught is not None
        assert _has_cause(caught, _InjectedWriteFailure)
        after_role = await catalog.agent("rollback-agent")
        after_rule = await catalog.rule("rollback-rule")
        after_skill = await catalog.skill("rollback-skill")
        assert before_role == after_role
        assert before_rule == after_rule
        assert before_skill == after_skill
        assert len(await catalog.revisions("agent", before_role.id)) == 0
        assert await catalog.shared_schedule_tasks() == []
    finally:
        await st.close()


async def test_shared_schedule_version_conflict_does_not_share_new_reference(
    store: repo.MysqlStore,
) -> None:
    catalog = store.catalog
    job = models.ScheduleJob(
        id="version-job", name="Task", project_id="source", skip_dispatch=True
    )
    await catalog.put_schedule_job(job)
    v = await catalog.publish_shared_schedule(
        job.id,
        job.project_id,
        models.SharedScheduleVersion(name="Shared", prompt="inspect"),
        0,
    )
    await catalog.put_skill(
        models.SkillDefinition(id="new-skill", name="Skill", project_id="source")
    )
    before = await catalog.skill("new-skill")
    job.references = [models.AssistantReference(type="skill", id="new-skill")]
    await catalog.put_schedule_job(job)
    with pytest.raises(repo.SharedScheduleVersionConflictError):
        await catalog.publish_shared_schedule(
            job.id,
            job.project_id,
            models.SharedScheduleVersion(name="Stale", prompt="inspect"),
            0,
        )
    after = await catalog.skill("new-skill")
    versions = await catalog.shared_schedule_versions(v.id)
    assert len(versions) == 1
    assert before == after
