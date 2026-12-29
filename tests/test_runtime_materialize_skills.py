"""Skill markdown, materialization bindings, and skill file materialization tests.

Overlaps kept alongside existing tests:

- ``ensure_skill_frontmatter`` and ``compile_selected_skill`` overlap ``test_runtime_conv_skills.py::test_skill_frontmatter_helpers`` and ``test_write_skill_tree_uses_binary_refs``; this file keeps byte-preservation, description-fill and catalog-id alignment cases.
- ``materialize_agent_rules``/``materialize_mcp_definitions`` overlap ``test_runtime_workspace_misc.py::test_materialize_agent_rules_and_mcp_definitions``; these binding tests add explicit symlink target assertions and exact error strings.
- Full provider asset materialization overlaps ``test_runtime_core_cases.py::test_materialize_provider_assets``; these cases focus on skill files, uploaded SKILL.md precedence, invocation listing, and traversal rejection.

Platform/implementation adaptations:

- Python ``materialize`` is async and its default driver is ``local``; tests
  await it directly and assert the same workspace paths.
- On win32 ``os.chmod`` does not preserve POSIX executable bits; the
  ``scripts/check.sh`` mode assertion only runs on non-Windows and the test
  still verifies the script bytes. Tests that require symlink creation skip
  when the host rejects symlinks.
- Python materialize falls back to ``_fallback_write_skill_files`` because
  ``skill_md.py`` has no ``write_skill_files`` export; behavior is verified
  through public ``materialize`` rather than that helper.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentDefinition,
    ExecutorDefinition,
    MCPServerDefinition,
    RuleDefinition,
    SkillDefinition,
    SkillFileRef,
)
from hhcortex.runtime.materialize import (
    ensure_control_directory,
    materialize,
    materialize_agent_rules,
    materialize_mcp_definitions,
    reset_control_directory,
)
from hhcortex.runtime.skill_md import (
    compile_selected_skill,
    ensure_skill_frontmatter,
    parse_skill_frontmatter,
)


def _require_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "_symlink_target"
    link = tmp_path / "_symlink_probe"
    target.write_text("probe", encoding="utf-8")
    try:
        link.symlink_to(target.name)
    except OSError:
        pytest.skip("symlinks are not available on this host")
    finally:
        if link.is_symlink():
            link.unlink()
        if target.exists():
            target.unlink()


def _workspace(tmp_path: Path) -> str:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return str(workspace)


def _prepare_binding_root(tmp_path: Path, workspace: str) -> str:
    _require_symlinks(tmp_path)
    for directory in ("rules", "mcp", "bindings"):
        ensure_control_directory(workspace, directory)
    binding_root = reset_control_directory(workspace, "bindings", "fixer")
    for kind in ("rules", "mcp"):
        os.mkdir(os.path.join(binding_root, kind), 0o700)
    return binding_root


def test_ensure_skill_frontmatter_preserves_matching_name() -> None:
    raw = b"---\nname: mixed\ndescription: payload\ncompatibility: php\n---\n\n# from upload\n"
    got = ensure_skill_frontmatter(raw, "mixed", "payload")
    assert got == raw.decode("utf-8")


def test_ensure_skill_frontmatter_fills_missing_description() -> None:
    raw = b"---\nname: mixed\n---\n\n# body\n"
    got = ensure_skill_frontmatter(raw, "mixed", "catalog desc")
    assert "name: mixed\n" in got
    assert ('description: "catalog desc"' in got) or (
        "description: catalog desc" in got
    )


def test_ensure_skill_frontmatter_adds_name_and_description() -> None:
    got = ensure_skill_frontmatter(
        "# DemoDNS Issue 修复\n".encode(),
        "demodns-issue-fix",
        "openclaw-universal SMALL",
    )
    assert got.startswith("---\nname: demodns-issue-fix\n")
    assert ('description: "openclaw-universal SMALL"' in got) or (
        "description: openclaw-universal SMALL" in got
    )
    assert "# DemoDNS Issue 修复" in got


def test_ensure_skill_frontmatter_aligns_mismatched_name() -> None:
    raw = "---\nname: unit-test\ndescription: 单测治理总线\ncompatibility: php\n---\n\n# Unit Test\n".encode()
    got = ensure_skill_frontmatter(raw, "unit-test-gen", "ignored catalog desc")
    assert "name: unit-test-gen\n" in got
    assert "name: unit-test\n" not in got
    assert "description: 单测治理总线" in got
    assert "compatibility: php" in got
    assert "# Unit Test" in got


def test_parse_skill_frontmatter_prefers_uploaded_name() -> None:
    name, desc = parse_skill_frontmatter(
        '---\nname: unit-test\ndescription: "单测治理总线"\n---\n\n# Unit Test\n'.encode()
    )
    assert (name, desc) == ("unit-test", "单测治理总线")


def test_compile_selected_skill_aligns_name_to_catalog_id() -> None:
    item = compile_selected_skill(
        ".agentflow/tester",
        SkillDefinition(
            id="unit-test-gen", description="单元测试生成", content="ignored"
        ),
        {
            "SKILL.md": "---\nname: unit-test\ndescription: 单测治理总线\n---\n\n# Unit Test\n".encode()
        },
    )
    assert item.name == "unit-test-gen"
    assert item.id == "unit-test-gen"
    assert item.desc == "单测治理总线"
    assert "name: unit-test-gen\n" in item.body.decode("utf-8")
    assert "name: unit-test\n" not in item.body.decode("utf-8")
    assert item.root == ".agentflow/tester/skills/unit-test-gen"
    assert item.path == ".agentflow/tester/skills/unit-test-gen/SKILL.md"


def test_materialize_agent_rules_sorts_writes_and_links(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    binding_root = _prepare_binding_root(tmp_path, workspace)
    rules = [
        RuleDefinition(id="low", name="Low", content="low body", priority=1),
        RuleDefinition(id="high", name="High", content="high body", priority=9),
    ]
    lines = materialize_agent_rules(workspace, binding_root, rules)
    assert lines == ["", "### High", "high body", "", "### Low", "low body"]
    assert rules[0].id == "high"
    for rule in rules:
        path = Path(binding_root) / "rules" / (rule.id + ".md")
        assert path.read_text(encoding="utf-8") == rule.content
        target = os.readlink(path)
        assert target == os.path.join("..", "..", "..", "rules", rule.id + ".md")


def test_materialize_agent_rules_requires_id(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    binding_root = _prepare_binding_root(tmp_path, workspace)
    with pytest.raises(RuntimeError, match="rule id is required") as exc:
        materialize_agent_rules(
            workspace, binding_root, [RuleDefinition(id="", name="Nameless")]
        )
    assert str(exc.value) == "rule id is required"


def test_materialize_agent_rules_empty(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    binding_root = _prepare_binding_root(tmp_path, workspace)
    lines = materialize_agent_rules(workspace, binding_root, [])
    assert lines == []


def test_materialize_mcp_definitions_writes_and_links(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    binding_root = _prepare_binding_root(tmp_path, workspace)
    servers = [MCPServerDefinition(id="docs", name="Docs")]
    materialize_mcp_definitions(workspace, binding_root, servers)
    link = Path(binding_root) / "mcp" / "docs.json"
    target = os.readlink(link)
    assert target == os.path.join("..", "..", "..", "mcp", "docs.json")
    assert '"docs"' in link.read_text(encoding="utf-8")


def test_materialize_mcp_definitions_requires_id(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    binding_root = _prepare_binding_root(tmp_path, workspace)
    with pytest.raises(RuntimeError, match="MCP server id is required") as exc:
        materialize_mcp_definitions(
            workspace, binding_root, [MCPServerDefinition(id="  ")]
        )
    assert str(exc.value) == "MCP server id is required"


async def test_materialize_skill_binary_files(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    png = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A])
    assets = AgentAssetBundle(
        skills=[
            SkillDefinition(
                id="bin",
                name="Binary",
                description="bin",
                content="# Binary",
                file_refs=[
                    SkillFileRef(path="assets/logo.png", size=len(png), mode=0o644),
                    SkillFileRef(path="scripts/check.sh", size=12, mode=0o755),
                ],
            )
        ],
        skill_files={
            "bin": {
                "assets/logo.png": png,
                "scripts/check.sh": b"#!/bin/sh\n",
            }
        },
    )
    agent = AgentDefinition(id="fixer", name="Fixer")
    await materialize(
        workspace,
        "invoke-bin",
        ExecutorDefinition(kind="codex"),
        agent,
        assets,
    )
    base = Path(workspace) / ".agentflow" / "skills" / "bin"
    assert (base / "assets" / "logo.png").read_bytes() == png
    script = base / "scripts" / "check.sh"
    assert script.read_bytes() == b"#!/bin/sh\n"
    if os.name != "nt":
        assert stat.S_IMODE(script.stat().st_mode) == 0o755
    raw = (
        Path(workspace) / ".agentflow" / "runtime" / "invoke-bin" / "run-context.json"
    ).read_text(encoding="utf-8")
    assert "iVBORw0" not in raw
    assert '"skillFiles"' not in raw


async def test_materialize_uploaded_skill_md_overrides_payload_content(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    assets = AgentAssetBundle(
        skills=[
            SkillDefinition(
                id="mixed",
                name="Mixed",
                description="payload",
                content="this should NOT be used",
                file_refs=[SkillFileRef(path="SKILL.md", size=12, mode=0o644)],
            )
        ],
        skill_files={
            "mixed": {
                "SKILL.md": b"---\nname: custom\n---\n\n# from upload\n",
            }
        },
    )
    agent = AgentDefinition(id="fixer", name="Fixer")
    await materialize(
        workspace,
        "invoke-md",
        ExecutorDefinition(kind="codex"),
        agent,
        assets,
    )
    text = (
        Path(workspace) / ".agentflow" / "skills" / "mixed" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "# from upload" in text
    assert "name: mixed\n" in text
    assert "name: custom\n" not in text


async def test_materialize_uploaded_skill_md_gets_frontmatter_when_missing(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    assets = AgentAssetBundle(
        skills=[
            SkillDefinition(
                id="sop",
                name="LOOP",
                description="Issue 修复 LOOP",
                content="payload should not win",
                file_refs=[SkillFileRef(path="SKILL.md", size=12, mode=0o644)],
            )
        ],
        skill_files={"sop": {"SKILL.md": "# DemoDNS Issue 修复\n".encode()}},
    )
    agent = AgentDefinition(id="tester", name="Tester")
    await materialize(
        workspace,
        "invoke-sop",
        ExecutorDefinition(kind="codex"),
        agent,
        assets,
    )
    text = (
        Path(workspace) / ".agentflow" / "skills" / "sop" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert text.strip().startswith("---")
    assert "name: sop" in text
    assert "# DemoDNS Issue 修复" in text


async def test_materialize_selected_skills_lists_invocation_name_and_root(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    assets = AgentAssetBundle(
        skills=[
            SkillDefinition(
                id="unit-test-gen",
                name="单元测试生成",
                description="单元测试生成",
                content="unused",
            ),
            SkillDefinition(
                id="demodns-issue-fix",
                name="Issue 修复",
                description="LOOP overview",
                content="# LOOP\n",
            ),
        ],
        skill_files={
            "unit-test-gen": {
                "SKILL.md": "---\nname: unit-test\ndescription: 单测治理总线（迁移增强版）\n---\n\n# Unit Test\n".encode()
            }
        },
    )
    agent = AgentDefinition(
        id="demodns-unit-test-engineer",
        name="DemoDNS 单元测试工程师",
        prompt="写增量单测。",
    )
    await materialize(
        workspace,
        "invoke-skills",
        ExecutorDefinition(kind="codebuddy"),
        agent,
        assets,
    )
    text = (
        Path(workspace)
        / ".agentflow"
        / "demodns-unit-test-engineer"
        / "agent-system.md"
    ).read_text(encoding="utf-8")
    for needle in (
        "If this CLI exposes a native Skill tool or slash command",
        "Otherwise read SKILL.md, then follow it using the skill root",
        "name: `unit-test-gen` (id: unit-test-gen)",
        "description: 单测治理总线（迁移增强版）",
        "root: `.agentflow/demodns-unit-test-engineer/skills/unit-test-gen`",
        "name: `demodns-issue-fix` (id: demodns-issue-fix)",
        "root: `.agentflow/demodns-unit-test-engineer/skills/demodns-issue-fix`",
    ):
        assert needle in text, needle
    assert "name: `unit-test`" not in text
    assert "Read the referenced SKILL.md before applying one" not in text
    skill_md = (
        Path(workspace) / ".agentflow" / "skills" / "unit-test-gen" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "name: unit-test-gen\n" in skill_md
    assert "name: unit-test\n" not in skill_md


async def test_materialize_skill_binary_path_traversal_rejected(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    assets = AgentAssetBundle(
        skills=[
            SkillDefinition(
                id="evil",
                name="Evil",
                description="evil",
                content="# evil",
                file_refs=[SkillFileRef(path="../escape.txt", size=5, mode=0o644)],
            )
        ],
        skill_files={"evil": {"../escape.txt": b"evil"}},
    )
    agent = AgentDefinition(id="probe", name="Probe")
    with pytest.raises(RuntimeError, match="invalid skill file path"):
        await materialize(
            workspace,
            "invoke-evil",
            ExecutorDefinition(kind="codex"),
            agent,
            assets,
        )