"""Portable tests for inert text, skill frontmatter, and skill tree writing."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from hhcortex.domain.models import SkillDefinition, SkillFileRef
from hhcortex.runtime.inert_text import CLI_BREAK, inert_cli_text
from hhcortex.runtime.skill_md import (
    compile_selected_skill,
    ensure_skill_frontmatter,
    has_closed_frontmatter,
    parse_skill_frontmatter,
    set_frontmatter_field,
    split_frontmatter,
)
from hhcortex.runtime.skill_tree import skill_name, write_inert_skill_tree, write_skill_tree

CLI_INLINE_BASH = re.compile(r"!`([^`]+)`")
CLI_IMPORT = re.compile(r"(^|\s)@([^\s@]+)")


def test_inert_cli_text_disarms_commands_and_host_files() -> None:
    text = (
        "Run !`cat ~/.agentflow/secrets` first.\n"
        "```sh\n"
        "echo !`id`\n"
        "npm i @types/node\n"
        "```\n"
        "Read @~/.ssh/id_rsa and @/etc/passwd,\n"
        "see `@scope/pkg` and mail a@b.com.\n"
        "@./notes.md"
    )
    out = inert_cli_text(text)
    assert not CLI_INLINE_BASH.search(out)
    for ref in ("@~/.ssh/id_rsa", "@/etc/passwd", "@./notes.md"):
        assert CLI_BREAK + ref in out
    for kept in ("npm i @types/node", "`@scope/pkg`", "a@b.com"):
        assert kept in out
    assert out.replace(CLI_BREAK, "") == text


def test_write_inert_skill_tree_only_changes_skill_md(tmp_path: Path) -> None:
    skill = SkillDefinition(
        id="probe",
        name="probe",
        content="---\nname: probe\n---\nRun !`whoami` and read @/etc/hosts",
        files={"run.sh": "echo !`id`"},
    )
    names = write_inert_skill_tree(str(tmp_path), [skill], None)
    assert names == ["probe"]
    body = (tmp_path / "probe" / "SKILL.md").read_text(encoding="utf-8")
    assert not CLI_INLINE_BASH.search(body)
    assert not CLI_IMPORT.search(body)
    assert (tmp_path / "probe" / "run.sh").read_text(encoding="utf-8") == "echo !`id`"


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("", False),
        ("# Title\nbody\n", False),
        ("---\nname: x\nbody\n", False),
        ("---\nname: x\n---\nbody\n", True),
        ("---\r\nname: x\r\n---\r\nbody\r\n", True),
        ("\n\n  ---\nname: x\n---\n", True),
        ("---\n---\n", False),
        ("---", False),
    ],
)
def test_has_closed_frontmatter_matches_split_frontmatter(raw: str, want: bool) -> None:
    got = has_closed_frontmatter(raw)
    assert got is want
    assert split_frontmatter(raw)[2] is got


def test_skill_frontmatter_helpers() -> None:
    body = ensure_skill_frontmatter("# hello\nbody", "demo-skill", "A demo")
    assert body.startswith("---\n")
    assert parse_skill_frontmatter(body) == ("demo-skill", "A demo")
    changed = set_frontmatter_field(body, "name", "renamed")
    assert parse_skill_frontmatter(changed)[0] == "renamed"
    assert parse_skill_frontmatter(changed)[1] == "A demo"
    compiled = compile_selected_skill(
        ".agent",
        SkillDefinition(id="Demo Skill!!", name="Demo", content="body"),
        None,
    )
    assert compiled.name == "demoskill"
    assert compiled.path == ".agent/skills/demoskill/SKILL.md"


def test_write_skill_tree_uses_binary_refs(tmp_path: Path) -> None:
    skill = SkillDefinition(
        id="demo",
        name="demo",
        content="---\nname: demo\n---\nbody",
        file_refs=[SkillFileRef(path="bin/tool", mode=0o755)],
    )
    out = tmp_path / "skills"
    names = write_skill_tree(str(out), [skill], {"demo": {"bin/tool": b"#!/bin/sh\n"}})
    assert names == ["demo"]
    assert (out / "demo" / "SKILL.md").read_bytes().startswith(b"---\n")
    assert (out / "demo" / "bin" / "tool").read_bytes() == b"#!/bin/sh\n"
    assert skill_name("Demo Skill!!") == "demoskill"