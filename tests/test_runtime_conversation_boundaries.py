"""Conversation asset boundaries, Docker access, setup output, and command wire.

Overlaps kept alongside existing tests:

- ``test_runtime_conv_conversation.py`` covers partial asset predicates; this file keeps the full ancestor/native/prefix directory list and file rewrite scenarios.
- ``conversation_command_for`` is also exercised in ``test_runtime_agent_cli_deepseek.py`` and ``test_runtime_run_credentials_extra.py``; this file keeps the wire-carry assertions (argv/provider/agent-cli model/interactive).

Implementation adaptations:

- ``conversation_docker_access`` is async and is awaited here.
- Environment is set with ``monkeypatch.setenv`` and isolation so the non-Docker branch can resolve the default host deterministically.
"""

from __future__ import annotations

import pytest

from hhcortex.runtime.conversation_assets import (
    conversation_asset,
    conversation_asset_directory,
)
from hhcortex.runtime.conversation_network import conversation_docker_access
from hhcortex.runtime.conversation_process import conversation_command_for
from hhcortex.runtime.conversation_sandbox import conversation_setup_output
from hhcortex.runtime.core import AgentCLIOptions, CommandSpec, RunCredentials


def test_conversation_asset_directory_only_walks_asset_ancestors() -> None:
    for rel in (
        ".",
        "home",
        "home/.claude",
        "home/.claude/skills",
        "home/.claude/skills/review",
        "home/.claude/skills/review/projects",
        "home/.agents/skills/sessions/tmp",
        "attachments",
        "attachments/a",
        # Ancestors of generated config files are walked so the file is reached.
        "home/.cursor",
        "home/.zcode/cli",
        "home/.gemini/config",
    ):
        assert conversation_asset_directory(rel), rel
    for rel in (
        "home/.claude/projects",
        "home/.codex/sessions",
        "home/.cache",
        "tmp",
        "home/.claude/skillset",
        "attachmentsx",
        "home/.zcode/cli/logs",
        "home/.cursor/chats",
        # A name prefix of a generated file is not its ancestor.
        "current",
        "home/.cursor/mc",
    ):
        assert not conversation_asset_directory(rel), rel


def test_conversation_asset_files_and_rewrites() -> None:
    cases = (
        ("home/.claude/skills/review/SKILL.md", True, False),
        ("attachments/a/source.pdf", True, False),
        ("current-mcp.json", True, True),
        ("home/.zcode/cli/config.json", True, True),
        ("codebuddy-system.md", True, True),
        ("nested/codebuddy-system.md", False, False),
        ("home/.claude/skills", False, False),
        ("home/.claude/projects/journal.jsonl", False, False),
        ("home/.zcode/cli/credentials.json", False, False),
        ("attachments", False, False),
    )
    for rel, allowed, rewrite in cases:
        assert conversation_asset(rel) == (allowed, rewrite), rel


async def test_conversation_docker_access_rejects_unsafe_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for host, network in (
        ("evil/host", "net"),
        ("evil\\host", "net"),
        ("host\nx", "net"),
        ("host", "ne\rt"),
    ):
        monkeypatch.setenv("AGENTFLOW_CONVERSATION_RELAY_HOST", host)
        monkeypatch.setenv("AGENTFLOW_CONVERSATION_DOCKER_NETWORK", network)
        _, _, err = await conversation_docker_access()
        assert err is not None, (host, network)
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_RELAY_HOST", " relay.internal ")
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_DOCKER_NETWORK", " hhcortex ")
    host, network, err = await conversation_docker_access()
    assert (host, network, err) == ("relay.internal", "hhcortex", None)


def test_conversation_setup_output_keeps_tail() -> None:
    assert conversation_setup_output(b"  short failure \n") == "short failure"
    long_output = "a" * 5000 + "b" * 2990 + " tail-error"
    got = conversation_setup_output(long_output.encode("utf-8"))
    assert len(got) == 3000
    assert got.endswith("tail-error")
    assert got.startswith("bbb")


def test_conversation_command_for_carries_command_spec() -> None:
    command = CommandSpec(
        argv=["cli", "--model", "m"],
        provider="codebuddy",
        agent_cli=AgentCLIOptions(model="m"),
    )
    credentials = RunCredentials()
    wire = conversation_command_for(command, credentials)
    assert " ".join(wire.argv) == "cli --model m"
    assert wire.provider == "codebuddy"
    assert wire.agent_cli.model == "m"
    assert wire.interactive is False
    command.stdin = "prompt"
    assert conversation_command_for(command, credentials).interactive is True