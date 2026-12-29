"""Sandbox defaults, revisions and catalog repository tests."""

from __future__ import annotations

import pytest

from hhcortex import repo
from hhcortex.domain import models


async def test_seeded_catalog_contains_the_test_defaults():
    st = await repo.open_test()
    try:
        catalog = st.catalog
        agents = {agent.id for agent in await catalog.agents()}
        assert agents == {"developer", "reviewer", repo.baseline_align_resolver_agent().id}

        rules = await catalog.rules()
        assert [rule.id for rule in rules] == ["engineering", "review", "security"]
        assert {skill.id for skill in await catalog.skills()} == {
            "code-review",
            "repository-navigation",
            "test-driven-change",
        }
        servers = await catalog.mcp_servers()
        assert [server.id for server in servers] == ["github"]
        assert servers[0].scope == "project"

        executors = {executor.id: executor for executor in await catalog.executors()}
        assert "mock" in executors
        assert {item.id for item in repo.built_in_executors()} <= set(executors)

        sandboxes = {profile.id for profile in await catalog.sandboxes()}
        assert {"test-native", "skillhub-native", "generic-docker"} == sandboxes

        cfg = await catalog.sync_config()
        assert cfg.gongfeng_project_id == "example/team-project"
        assert cfg.auto_sync_interval_sec == 300
    finally:
        await st.close()


async def test_put_agent_normalizes_references_and_snapshots_the_previous_version():
    st = await repo.open_test()
    try:
        catalog = st.catalog
        await catalog.put_agent(
            models.AgentDefinition(
                id="rev-agent",
                name="Rev Agent",
                prompt="v1",
                executor_id="mock",
                rules=["rules/engineering.md"],
                skills=["skills/code-review"],
            )
        )
        stored = await catalog.agent("rev-agent")
        assert stored is not None
        assert stored.rules == ["engineering"]
        assert stored.skills == ["code-review"]
        assert stored.project_id == ""

        stored.prompt = "v2"
        stored.version = 2
        await catalog.put_agent(stored)

        revisions = await catalog.revisions("agent", "rev-agent")
        assert len(revisions) == 1
        assert revisions[0].kind == "agent"
        assert revisions[0].version == 0  # the first write carried version 0
        assert revisions[0].payload["prompt"] == "v1"

        restored = await catalog.restore_agent_revision(revisions[0].id)
        assert restored.prompt == "v1"
        assert restored.version == 3
        current = await catalog.agent("rev-agent")
        assert current is not None and current.prompt == "v1"

        with pytest.raises(ValueError, match="revision not found"):
            await catalog.restore_agent_revision("missing")
    finally:
        await st.close()


async def test_put_agent_validation_copy():
    st = await repo.open_test()
    try:
        catalog = st.catalog
        with pytest.raises(ValueError, match="agent id and name are required"):
            await catalog.put_agent(models.AgentDefinition(id="", name="x"))
        with pytest.raises(ValueError, match="agent loop maxIterations"):
            await catalog.put_agent(
                models.AgentDefinition(
                    id="loop",
                    name="Loop",
                    loop=models.AgentLoopPolicy(enabled=True, max_iterations=13),
                )
            )
        with pytest.raises(ValueError, match="invalid agent artifact contract"):
            await catalog.put_agent(
                models.AgentDefinition(
                    id="artifact",
                    name="Artifact",
                    artifact_outputs=[models.ArtifactContract(name="", path="../escape.md")],
                )
            )
        with pytest.raises(ValueError, match="agent hook"):
            await catalog.put_agent(
                models.AgentDefinition(
                    id="hook",
                    name="Hook",
                    hooks=[
                        models.AgentHook(
                            id="bad id", name="Hook", event="Stop", language="shell", script="echo"
                        )
                    ],
                )
            )

        # Loop defaults and hook timeouts are filled in when writing.
        await catalog.put_agent(
            models.AgentDefinition(
                id="hook-ok",
                name="Hook OK",
                loop=models.AgentLoopPolicy(enabled=True, max_iterations=3),
                hooks=[
                    models.AgentHook(
                        id="stop.sh",
                        name="Stop hook",
                        event="Stop",
                        language="SHELL",
                        script="echo done",
                    )
                ],
            )
        )
        stored = await catalog.agent("hook-ok")
        assert stored is not None
        assert stored.loop.exit_condition == "all_gates_pass"
        assert stored.hooks[0].timeout_sec == 10
        assert stored.hooks[0].language == "shell"
    finally:
        await st.close()


async def test_default_sandbox_without_seed_does_not_write_rows():
    st = await repo.open_test()
    try:
        from sqlalchemy import text

        async with st.engine.begin() as conn:
            await conn.execute(text("DELETE FROM sandboxes"))

        profile = await st.catalog.sandbox(repo.catalog.DEFAULT_SANDBOX_PROFILE_ID)
        assert profile is not None
        assert profile.id == "generic-docker"
        assert profile.driver == "docker"
        assert profile.shared

        profiles = await st.catalog.sandboxes()
        assert len(profiles) == 1
        assert profiles[0] == profile

        async with st.engine.connect() as conn:
            count = (await conn.execute(text("SELECT COUNT(*) FROM sandboxes"))).scalar()
        assert count == 0

        assert await st.catalog.sandbox("not-configured") is None
    finally:
        await st.close()


async def test_stored_default_sandbox_wins_without_duplicates_and_cannot_be_deleted():
    st = await repo.open_test()
    try:
        catalog = st.catalog
        configured = models.SandboxProfile(
            id="generic-docker",
            name="Operator configured",
            project_id="platform",
            shared=True,
            driver="native",
            environment={"PRESERVE": "yes"},
        )
        await catalog.put_sandbox(configured)

        profile = await catalog.sandbox(configured.id)
        assert profile == configured

        listed = [item for item in await catalog.sandboxes() if item.id == configured.id]
        assert listed == [configured]

        with pytest.raises(ValueError, match="不能删除"):
            await catalog.delete_sandbox(configured.id)
        assert await catalog.sandbox(configured.id) == configured
    finally:
        await st.close()


async def test_corrupt_default_sandbox_does_not_mask_configuration():
    st = await repo.open_test()
    try:
        from sqlalchemy import text

        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE sandboxes SET payload = :payload WHERE id = :id"),
                {"payload": '"invalid profile"', "id": "generic-docker"},
            )
        assert await st.catalog.sandbox("generic-docker") is None
    finally:
        await st.close()


async def test_project_sandbox_cannot_claim_the_platform_default():
    st = await repo.open_test()
    try:
        with pytest.raises(ValueError, match="保留给平台默认沙箱"):
            await st.catalog.put_sandbox(
                models.SandboxProfile(
                    id="GENERIC-DOCKER", name="Project sandbox", project_id="other", driver="native"
                )
            )
    finally:
        await st.close()


async def test_legacy_local_sandbox_reads_as_native_but_is_not_storable():
    st = await repo.open_test()
    try:
        from sqlalchemy import text

        with pytest.raises(ValueError, match="local 沙箱已移除"):
            await st.catalog.put_sandbox(
                models.SandboxProfile(id="legacy-local", name="Legacy", driver="local")
            )

        async with st.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO sandboxes (id, name, payload) VALUES (:id, :name, :payload)"),
                {
                    "id": "stored-local",
                    "name": "Stored local",
                    "payload": (
                        '{"id":"stored-local","name":"Stored local","projectId":"p",'
                        '"driver":"local","environment":{"CUSTOM":"1"}}'
                    ),
                },
            )
        stored = await st.catalog.sandbox("stored-local")
        assert stored is not None
        assert stored.driver == "native"
        assert stored.environment["CUSTOM"] == "1"
    finally:
        await st.close()


async def test_workflow_sandbox_falls_back_from_legacy_local_only_when_row_is_missing():
    st = await repo.open_test()
    try:
        catalog = st.catalog
        assert await catalog.sandbox("local") is None
        for legacy_id in ("local", "LOCAL", " local "):
            profile = await catalog.workflow_sandbox(legacy_id)
            assert profile is not None and profile.id == "generic-docker"
        assert await catalog.workflow_sandbox("missing-sandbox") is None
        for blank in ("", "  "):
            assert await catalog.workflow_sandbox(blank) is None

        profile = await catalog.sandbox(" test-native ")
        assert profile is not None and profile.id == "test-native"

        from sqlalchemy import text

        async with st.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO sandboxes (id, name, payload) VALUES (:id, :name, :payload)"),
                {
                    "id": "local",
                    "name": "Custom local",
                    "payload": (
                        '{"id":"local","name":"Custom local","projectId":"p","driver":"local",'
                        '"environment":{"CUSTOM":"1"}}'
                    ),
                },
            )
        stored = await catalog.workflow_sandbox("local")
        assert stored is not None
        assert stored.id == "local"
        assert stored.driver == "native"
        assert stored.environment["CUSTOM"] == "1"

        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE sandboxes SET payload = '\"corrupt\"' WHERE id = 'local'")
            )
        assert await catalog.workflow_sandbox("local") is None
    finally:
        await st.close()


async def test_put_sync_config_preserves_the_playbook_seed_revision():
    st = await repo.open_test()
    try:
        from sqlalchemy import text

        catalog = st.catalog
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE sync_config SET payload = :payload WHERE id = :id"),
                {
                    "payload": (
                        '{"playbookSeedRev":7,"gongfengProjectId":"example/team-project",'
                        '"autoSyncIntervalSec":300}'
                    ),
                    "id": "default",
                },
            )

        cfg = await catalog.sync_config()
        assert cfg.playbook_seed_rev == 7
        cfg.gongfeng_project_id = "example/other"
        cfg.playbook_seed_rev = 99
        await catalog.put_sync_config(cfg)

        stored = await catalog.sync_config()
        assert stored.gongfeng_project_id == "example/other"
        assert stored.playbook_seed_rev == 7
    finally:
        await st.close()