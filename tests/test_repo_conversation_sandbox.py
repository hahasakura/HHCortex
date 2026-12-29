"""Conversation workspace sandbox rule tests."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.repo._db import json_text
from hhcortex.repo.catalog import GENERIC_DOCKER_SANDBOX_ID
from hhcortex.repo.conversation_sandbox import validate_conversation_sandbox
from hhcortex.repo.opentest import TEST_NATIVE_SANDBOX_ID


def test_validate_conversation_sandbox_messages() -> None:
    empty = models.SandboxProfile()
    assert validate_conversation_sandbox("p", empty) == "请选择本项目或共享的沙箱配置"
    assert validate_conversation_sandbox("", empty) == "请选择共享的沙箱配置"

    foreign = models.SandboxProfile(
        id="foreign", project_id="q", driver="native"
    )
    assert (
        validate_conversation_sandbox("p", foreign)
        == "请选择本项目或共享的沙箱配置"
    )
    assert validate_conversation_sandbox("", foreign) == "请选择共享的沙箱配置"

    docker_without_file = models.SandboxProfile(
        id="docker-empty", project_id="p", driver="docker"
    )
    assert validate_conversation_sandbox("p", docker_without_file) == (
        "Docker 沙箱 docker-empty 没有 Dockerfile，请联系项目 Owner 更新沙箱配置"
    )
    docker_blank = models.SandboxProfile(
        id="docker-blank",
        project_id="p",
        driver="docker",
        dockerfile=models.SandboxDockerfile(content="   "),
    )
    assert "没有 Dockerfile" in (validate_conversation_sandbox("p", docker_blank) or "")
    docker_ok = models.SandboxProfile(
        id="docker-ok",
        project_id="p",
        driver="docker",
        dockerfile=models.SandboxDockerfile(content="FROM scratch"),
    )
    assert validate_conversation_sandbox("p", docker_ok) is None

    for driver in ("native", "seatbelt", "bwrap"):
        profile = models.SandboxProfile(id="ok", project_id="p", driver=driver)
        assert validate_conversation_sandbox("p", profile) is None

    local = models.SandboxProfile(id="local-ok", project_id="p", driver="local")
    assert validate_conversation_sandbox("p", local) == "对话工作区只支持 Docker 或 native 沙箱"

    shared = models.SandboxProfile(id="shared", driver="native", shared=True)
    assert validate_conversation_sandbox("", shared) is None
    assert validate_conversation_sandbox("p", shared) is None


async def test_seeded_generic_docker_sandbox_is_shared_for_conversations() -> None:
    st = await repo.open_test()
    try:
        seeded = (
            '{"id":"generic-docker","name":"Docker 隔离沙箱","driver":"docker",'
            '"dockerfile":{"content":"FROM debian"},"readOnlyRootFS":false}'
        )
        async with st.engine.begin() as conn:
            await conn.execute(
                text("UPDATE sandboxes SET payload = :payload WHERE id = :id"),
                {"payload": seeded, "id": GENERIC_DOCKER_SANDBOX_ID},
            )
        catalog = st.catalog
        profile = await catalog.sandbox(GENERIC_DOCKER_SANDBOX_ID)
        assert profile is not None and profile.shared
        got = await catalog.resolve_conversation_sandbox("any-project", "")
        assert got.id == GENERIC_DOCKER_SANDBOX_ID
        listed = [item.id for item in await catalog.conversation_sandboxes("any-project")]
        assert GENERIC_DOCKER_SANDBOX_ID in listed
    finally:
        await st.close()


async def test_conversation_sandbox_accepts_docker_native_and_bound_local() -> None:
    st = await repo.open_test()
    try:
        catalog = st.catalog
        for profile in (
            models.SandboxProfile(id="cs-native", name="Native", project_id="p", driver="native"),
            models.SandboxProfile(id="cs-bwrap", name="Bwrap", project_id="p", driver="bwrap"),
            models.SandboxProfile(id="cs-other", name="Other", project_id="q", driver="native"),
            models.SandboxProfile(
                id="cs-docker",
                name="Docker",
                project_id="p",
                driver="docker",
                dockerfile=models.SandboxDockerfile(content="FROM scratch"),
            ),
        ):
            await catalog.put_sandbox(profile)
        legacy = models.SandboxProfile(
            id="cs-legacy", name="Legacy", project_id="p", driver="local"
        )
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO sandboxes (id, name, payload) "
                    "VALUES (:id, :name, :payload)"
                ),
                {
                    "id": legacy.id,
                    "name": legacy.name,
                    "payload": json_text(
                        {
                            **legacy.to_wire(),
                            "runnerId": "runner-1",
                        }
                    ),
                },
            )
        for sandbox_id, ok in {
            "cs-native": True,
            "cs-bwrap": True,
            "cs-docker": True,
            GENERIC_DOCKER_SANDBOX_ID: True,
            "cs-legacy": True,
            "cs-other": False,
        }.items():
            error: Exception | None = None
            try:
                await catalog.conversation_sandbox("p", sandbox_id)
            except ValueError as exc:
                error = exc
            assert (error is None) == ok, f"ConversationSandbox({sandbox_id}) err={error!r}"
        listed = {item.id for item in await catalog.conversation_sandboxes("p")}
        assert "cs-native" in listed
        assert "cs-legacy" in listed
        assert "cs-other" not in listed
        loaded = await catalog.sandbox("cs-legacy")
        assert loaded is not None and loaded.driver == "native"

        # Unknown ids fail with the explicit-choice message instead of
        # substituting the platform default.
        with pytest.raises(ValueError, match="请选择本项目或共享的沙箱配置"):
            await catalog.conversation_sandbox("p", "missing")
        with pytest.raises(ValueError, match="请选择共享的沙箱配置"):
            await catalog.conversation_sandbox("", "missing")
        with pytest.raises(ValueError, match="请选择本项目或共享的沙箱配置"):
            await catalog.resolve_conversation_sandbox("p", "missing")
        resolved = await catalog.resolve_conversation_sandbox(
            "p", " " + TEST_NATIVE_SANDBOX_ID + " "
        )
        assert resolved.id == TEST_NATIVE_SANDBOX_ID
    finally:
        await st.close()
