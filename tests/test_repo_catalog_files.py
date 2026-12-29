"""Skill files and MCP file repository tests."""

from __future__ import annotations

import pytest

from hhcortex import repo
from hhcortex.domain import models


async def test_skill_files_round_trip_and_manifest():
    st = await repo.open_test()
    try:
        await st.catalog.create_skill(
            models.SkillDefinition(id="skill-files", name="Skill files", content="hello")
        )
        skill = await st.catalog.skill("skill-files")
        assert skill is not None
        assert skill.content == ""
        assert len(skill.file_refs) == 1
        assert skill.file_refs[0].path == "SKILL.md"
        assert skill.file_refs[0].size == 5
        assert skill.file_refs[0].mode != 0

        content = await st.catalog.skill_file_content("skill-files", "SKILL.md")
        assert content == b"hello"
        assert await st.catalog.skill_file_total_bytes("skill-files") == 5
        contents = await st.catalog.skill_file_contents("skill-files")
        assert contents == {"SKILL.md": b"hello"}

        await st.catalog.put_skill_files(
            "skill-files",
            [
                repo.SkillFileInput(path="a/one.txt", content=b"one", mode=0o644),
                repo.SkillFileInput(path="b/two.txt", content=b"two", mode=0o755),
            ],
        )
        refs = await st.catalog.skill_file_refs("skill-files")
        assert refs is not None
        assert [ref.path for ref in refs] == ["a/one.txt", "b/two.txt"]
        assert refs[1].mode == 0o755
        assert await st.catalog.skill_file_total_bytes("skill-files") == 6

        await st.catalog.delete_skill_file("skill-files", "a/one.txt")
        refs = await st.catalog.skill_file_refs("skill-files")
        assert refs is not None
        assert [ref.path for ref in refs] == ["b/two.txt"]

        with pytest.raises(ValueError, match="skill id is required"):
            await st.catalog.put_skill_files("", [repo.SkillFileInput(path="x")])
        with pytest.raises(ValueError, match="no skill files to store"):
            await st.catalog.put_skill_files("skill-files", [])
        with pytest.raises(ValueError, match="skill id and path are required"):
            await st.catalog.delete_skill_file("skill-files", "")
        with pytest.raises(ValueError, match="not found"):
            await st.catalog.put_skill_files(
                "missing-skill", [repo.SkillFileInput(path="x", content=b"x")]
            )
    finally:
        await st.close()


async def test_skill_snapshot_requires_matching_revision_and_create_rejects_duplicates():
    st = await repo.open_test()
    try:
        with pytest.raises(ValueError, match="skill id and name are required"):
            await st.catalog.put_skill_snapshot(
                models.SkillDefinition(id="", name="x"),
                [repo.SkillFileInput(path="SKILL.md", content=b"x")],
                create=True,
            )

        value = models.SkillDefinition(id="snapshot-skill", name="Snapshot")
        await st.catalog.put_skill_snapshot(
            value, [repo.SkillFileInput(path="SKILL.md", content=b"one")], create=True
        )
        with pytest.raises(repo.SkillExistsError):
            await st.catalog.put_skill_snapshot(
                models.SkillDefinition(id="snapshot-skill", name="Snapshot"),
                [repo.SkillFileInput(path="SKILL.md", content=b"dup")],
                create=True,
            )

        current = await st.catalog.skill("snapshot-skill")
        assert current is not None

        stale = models.SkillDefinition(
            id="snapshot-skill", name="Snapshot", updated_at=None
        )
        with pytest.raises(repo.SkillChangedError):
            await st.catalog.put_skill_snapshot(
                stale,
                [repo.SkillFileInput(path="SKILL.md", content=b"stale")],
                create=False,
            )

        current.name = "Snapshot renamed"
        current.file_refs = []
        await st.catalog.put_skill_snapshot(
            current,
            [repo.SkillFileInput(path="README.md", content=b"two")],
            create=False,
        )
        stored = await st.catalog.skill("snapshot-skill")
        assert stored is not None
        assert stored.name == "Snapshot renamed"
        assert [ref.path for ref in stored.file_refs] == ["README.md"]

        await st.catalog.delete_skill_files("snapshot-skill")
        assert await st.catalog.skill_file_refs("snapshot-skill") == []
    finally:
        await st.close()


async def test_mcp_files_round_trip():
    st = await repo.open_test()
    try:
        await st.catalog.put_mcp_server(
            models.MCPServerDefinition(
                id="mcp-files", name="MCP files", transport="stdio", command="python3"
            )
        )
        await st.catalog.put_mcp_files(
            "mcp-files",
            [repo.SkillFileInput(path="server.py", content=b"print('ok')\n", mode=0o755)],
        )
        server = await st.catalog.mcp_server("mcp-files")
        assert server is not None
        assert len(server.file_refs) == 1
        assert server.file_refs[0].path == "server.py"
        assert server.file_refs[0].mode == 0o755

        assert (
            await st.catalog.mcp_file_content("mcp-files", "server.py")
            == b"print('ok')\n"
        )
        assert await st.catalog.mcp_file_contents("mcp-files") == {
            "server.py": b"print('ok')\n"
        }

        await st.catalog.delete_mcp_file("mcp-files", "server.py")
        refs = await st.catalog.mcp_file_refs("mcp-files")
        assert refs == []
        stored = await st.catalog.mcp_server("mcp-files")
        assert stored is not None
        assert stored.file_refs == []

        with pytest.raises(ValueError, match="MCP id is required"):
            await st.catalog.put_mcp_files("", [repo.SkillFileInput(path="x")])
        with pytest.raises(ValueError, match="no MCP files to store"):
            await st.catalog.put_mcp_files("mcp-files", [])
        with pytest.raises(ValueError, match="not found"):
            await st.catalog.put_mcp_files(
                "missing-mcp", [repo.SkillFileInput(path="x", content=b"x")]
            )
        with pytest.raises(ValueError, match="MCP id and path are required"):
            await st.catalog.delete_mcp_file("mcp-files", "")
    finally:
        await st.close()