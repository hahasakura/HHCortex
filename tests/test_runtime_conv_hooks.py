"""Tests for hooks, command binding, conversation approval, and pure conversation helpers."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex.domain.constants import ExecutionScopeRepositories
from hhcortex.domain.models import AgentHook, RepositoryContext
from hhcortex.runtime.command_binding import (
    bind_telemetry_environment,
    codex_user_provider_argv,
    upsert_env,
    workspace_git_hosts,
    workspace_git_identity,
)
from hhcortex.runtime.conversation_approval import (
    CONVERSATION_APPROVAL_HOOK_WATCHDOG,
    CONVERSATION_APPROVAL_PYTHON,
    conversation_replace_flag,
    install_conversation_approval,
)
from hhcortex.runtime.conversation_docker_process import (
    docker_conversation_process_argv,
    docker_conversation_stop_argv,
)
from hhcortex.runtime.conversation_journal import conversation_child_activity
from hhcortex.runtime.conversation_network import match_conversation_network
from hhcortex.runtime.conversation_sandbox import docker_cli_setup, script_cli_installer
from hhcortex.runtime.hooks import (
    codex_hook_config_args,
    hook_execution_environment,
    hook_settings,
    hook_wrapper_python,
    materialize_agent_hooks,
    merge_agent_hook_definitions,
    merge_hook_settings,
    normalize_hook_execution_scope,
)


def test_conversation_network_matches_daemon_interface() -> None:
    data = """{"unrelated":{"IPAddress":"172.17.0.2"}}
{"compose-app":{"IPAddress":"172.20.0.5"},"bridge":{"IPAddress":"172.17.0.3"}}"""
    addresses = {"172.20.0.5": True}
    assert match_conversation_network(data, addresses, "") == ("172.20.0.5", "compose-app")
    assert match_conversation_network(data, addresses, "unrelated") == ("", "")


def test_merge_agent_hooks_uses_system_then_role_and_rejects_conflicts() -> None:
    system_hook = AgentHook(id="system-audit", event="Stop", language="shell", script="true")
    role_hook = AgentHook(id="role-audit", event="Stop", language="shell", script="true")
    merged = merge_agent_hook_definitions([system_hook], [role_hook])
    assert [hook.id for hook in merged] == ["system-audit", "role-audit"]
    with pytest.raises(ValueError, match="conflicts between system and role hooks"):
        merge_agent_hook_definitions([system_hook], [AgentHook(id=system_hook.id)])
    empty_system = merge_agent_hook_definitions([], [role_hook])
    assert [hook.id for hook in empty_system] == ["role-audit"]


def test_normalize_hook_scope_and_environment() -> None:
    assert normalize_hook_execution_scope(" Repositories ") == ExecutionScopeRepositories
    assert normalize_hook_execution_scope("anything") == "run"
    repositories = [
        RepositoryContext(repository_id="frontend-id", name="Frontend", workspace_dir="frontend"),
        RepositoryContext(repository_id="backend-id", name="Backend", workspace_dir="backend"),
    ]
    env = hook_execution_environment(repositories)
    parsed = json.loads(env["AGENTFLOW_REPOSITORIES_JSON"])
    assert parsed == [
        {"id": "frontend-id", "name": "Frontend", "dir": "frontend"},
        {"id": "backend-id", "name": "Backend", "dir": "backend"},
    ]


def test_hook_wrapper_and_settings_shapes(tmp_path: Path) -> None:
    hook = AgentHook(
        id="audit",
        name="Audit",
        event="PreToolUse",
        matcher="Bash",
        language="python",
        script="import json, sys\nprint(json.load(sys.stdin)['hook_event_name'])",
        timeout_sec=7,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_root = workspace / ".agentflow" / "config" / "reviewer"
    config_root.mkdir(parents=True)
    compiled = materialize_agent_hooks(
        str(workspace), str(config_root), ".agentflow/reviewer", "claude-code", [hook]
    )
    assert len(compiled) == 1
    assert compiled[0].command == "python3 '.agentflow/config/reviewer/hooks/audit-agentflow.py'"
    assert (config_root / "hooks" / "audit.py").read_text(encoding="utf-8").endswith("hook_event_name'])\n")
    wrapper = (config_root / "hooks" / "audit-agentflow.py").read_text(encoding="utf-8")
    assert "_agentflow_hook_id" in wrapper
    assert hook_wrapper_python("audit.py", "python3", "codex", hook).startswith("#!/usr/bin/env python3\n")

    settings = hook_settings(compiled)
    groups = settings["hooks"]["PreToolUse"]
    assert groups[0]["matcher"] == "Bash"
    assert groups[0]["hooks"][0]["timeout"] == 7
    args = codex_hook_config_args(compiled)
    assert args[0] == "-c"
    assert "hooks.PreToolUse=" in args[1]
    assert "audit-agentflow.py" in args[1]

    settings_path = workspace / ".agentflow" / "config" / "reviewer" / "settings.json"
    settings_path.write_text('{"existing":true,"hooks":{"PreToolUse":[]}}', encoding="utf-8")
    merge_hook_settings(str(workspace), str(settings_path), compiled)
    merged = json.loads(settings_path.read_text(encoding="utf-8"))
    assert merged["existing"] is True
    assert len(merged["hooks"]["PreToolUse"]) == 1


def test_command_binding_telemetry_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from hhcortex.runtime.command_binding import bind_command

    monkeypatch.setenv("AGENTFLOW_OTEL_TRACES_ENDPOINT", "http://collector.test/v1/traces")
    env: dict[str, str] = {"KEEP": "1"}
    bind_telemetry_environment(env, None, "codebuddy")
    assert env == {"KEEP": "1"}
    env = {}
    bind_telemetry_environment(
        env, SimpleNamespace(run_id="run-1", node_id="node-a"), "claude-code"
    )
    want = {
        "AGENTFLOW_RUN_ID": "run-1",
        "AGENTFLOW_NODE_ID": "node-a",
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://collector.test/v1/traces",
        "OTEL_LOG_TOOL_DETAILS": "1",
        "OTEL_RESOURCE_ATTRIBUTES": (
            "agentflow.run_id=run-1,agentflow.node_id=node-a,"
            "agentflow.executor_kind=claude-code,service.name=agentflow-claude-code"
        ),
    }
    assert env == want
    command = SimpleNamespace(
        argv=["true"], provider="", credential_bindings=[], environment={}, extra_credential_env={}, agent_cli=None,
        bindings_prepared=False, credential_env_keys=[], project_credential_env={},
        telemetry=SimpleNamespace(run_id="run-2", node_id="node-b"),
    )
    bound = None
    import asyncio

    bound = asyncio.run(bind_command(None, SimpleNamespace(driver=lambda: "local", workspace=str(Path.cwd())), str(Path.cwd()), command, SimpleNamespace()))
    assert bound.environment["AGENTFLOW_RUN_ID"] == "run-2"


def test_command_binding_pure_helpers() -> None:
    assert upsert_env(["A=1", "B=2"], "A", "3") == ["A=3", "B=2"]
    assert upsert_env(["C=1"], "A", "3") == ["C=1", "A=3"]
    assert workspace_git_hosts({"bad host": "other", "ghe.example.org": "github", "git.example.org": "gitlab"}) == (
        "ghe.example.org=github,git.example.org=gitlab"
    )
    assert workspace_git_identity("", "") == ""
    identity = workspace_git_identity('a"b\\c\n[core]', "x@y")
    assert identity.count("\n") == 3
    assert "\n[core]" not in identity
    assert 'email = "x@y"' in identity
    argv = codex_user_provider_argv(["codex", "--model", "m", "prompt"], "https://example.test/v1")
    assert argv[-1] == "prompt"
    assert 'model_providers.agentflow_user.base_url="https://example.test/v1"' in argv
    assert 'model_providers.agentflow_user.env_key="CODEX_API_KEY"' in argv


def test_conversation_approval_scripts_and_mutation(tmp_path: Path) -> None:
    assert CONVERSATION_APPROVAL_HOOK_WATCHDOG == 2147483
    assert "agentflow/nativeApproval" in CONVERSATION_APPROVAL_PYTHON
    assert conversation_replace_flag(["codex", "--settings", "old", "prompt"], "--settings", "new") == [
        "codex",
        "--settings",
        "new",
        "prompt",
    ]
    root = tmp_path / "root"
    root.mkdir()
    command = SimpleNamespace(
        argv=["codex", "exec", "prompt"],
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )
    result = install_conversation_approval(str(root), "codex", command)
    assert (root / "native-approval.py").read_bytes() == CONVERSATION_APPROVAL_PYTHON.encode("utf-8")
    assert "features.hooks=true" in result.argv
    assert any("hooks.PreToolUse=" in item for item in result.argv)
    opencode = SimpleNamespace(
        argv=["opencode", "prompt"],
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )
    installed = install_conversation_approval(str(root), "opencode", opencode)
    assert installed.environment["AGENTFLOW_OPENCODE_APPROVAL_VERSION"] == "1"
    assert installed.environment["AGENTFLOW_OPENCODE_WORKSPACE_EVENTS"] == "1"
    assert (root / "home" / ".config" / "opencode" / "plugins" / "hhcortex-approval.js").exists()
    with pytest.raises(ValueError, match="缺少原生审批适配"):
        install_conversation_approval(str(root), "unknown", command)


def test_conversation_approval_installs_every_registered_cli(tmp_path: Path) -> None:
    from hhcortex.runtime.agent_cli import AGENT_CLI_KINDS

    for kind in ("codebuddy", "codex", "claude-code", *AGENT_CLI_KINDS):
        root = tmp_path / kind
        root.mkdir()
        command = SimpleNamespace(
            argv=[kind, "--prompt", "task"],
            provider=kind,
            agent_cli=SimpleNamespace(read_only=False, approval_command=""),
            environment={},
        )
        installed = install_conversation_approval(str(root), kind, command)
        assert installed is not None
        assert (root / "native-approval.py").exists()


def _opencode_approval_command() -> SimpleNamespace:
    return SimpleNamespace(
        argv=["opencode", "prompt"],
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )


def test_open_code_approval_seeds_and_preserves_plugin_dependencies(tmp_path: Path) -> None:
    root = tmp_path / "fresh"
    root.mkdir()
    install_conversation_approval(str(root), "opencode", _opencode_approval_command())
    config = root / "home" / ".config" / "opencode"
    assert (config / "node_modules").is_dir()
    manifest = json.loads((config / "package.json").read_text(encoding="utf-8"))
    assert manifest["dependencies"]["@opencode-ai/plugin"] != ""
    lock = json.loads((config / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["packages"][""]["dependencies"]["@opencode-ai/plugin"] != ""

    original = '{"dependencies":{"@opencode-ai/plugin":"1.19.6","fixture":"1.0.0"}}'
    lock_text = '{"lockfileVersion":3,"packages":{"":{"dependencies":{"@opencode-ai/plugin":"1.19.6","fixture":"1.0.0"}}}}'
    variants: dict[str, dict[str, str]] = {
        "manifests without node_modules": {"package.json": original, "package-lock.json": lock_text},
        "manifest only": {"package.json": original},
        "node_modules only": {"node_modules/": ""},
    }
    for name, existing in variants.items():
        kept = tmp_path / name.replace(" ", "-")
        kept.mkdir()
        kept_config = kept / "home" / ".config" / "opencode"
        kept_config.mkdir(parents=True)
        for rel, data in existing.items():
            if rel.endswith("/"):
                (kept_config / rel).mkdir()
            else:
                (kept_config / rel).write_text(data, encoding="utf-8")
        install_conversation_approval(str(kept), "opencode", _opencode_approval_command())
        for rel in ("node_modules/", "package.json", "package-lock.json"):
            path = kept_config / rel
            want = existing.get(rel)
            if rel.endswith("/"):
                assert path.is_dir() is (want is not None)
            elif want is None:
                assert not path.exists()
            else:
                assert path.read_text(encoding="utf-8") == want


def test_zcode_approval_preserves_mcp_and_provider_available(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    config_path = root / "home" / ".zcode" / "cli" / "config.json"
    config_path.parent.mkdir(parents=True)
    original = {
        "mcp": {"agentflow_session": {"type": "http", "url": "http://127.0.0.1/mcp"}},
        "provider": {"model": "test-model"},
    }
    config_path.write_text(json.dumps(original), encoding="utf-8")
    command = SimpleNamespace(
        argv=["zcode"],
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )
    install_conversation_approval(str(root), "zcode", command)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["mcp"] == original["mcp"]
    assert config["provider"] == original["provider"]
    hooks = config["hooks"]
    assert hooks["enabled"] is True
    events = hooks["events"]
    assert "SessionStart" not in events
    guard = events["PreToolUse"][0]["hooks"][0]
    assert guard["timeout"] == CONVERSATION_APPROVAL_HOOK_WATCHDOG
    assert guard["onError"] == "deny"
    assert (root / "zcode-resume-model.py").exists()


def test_conversation_approval_provider_specific_configuration(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    kimi_command = SimpleNamespace(
        argv=["kimi"],
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )
    installed = install_conversation_approval(str(root), "kimi", kimi_command)
    approval = installed.agent_cli.approval_command
    assert approval.endswith(" kimi || exit 2")
    assert "native-approval.py" in approval

    cursor_command = SimpleNamespace(
        argv=["cursor-agent"],
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )
    install_conversation_approval(str(root), "cursor", cursor_command)
    cursor = root / "home" / ".cursor" / "hooks.json"
    assert cursor.exists()
    hooks = json.loads(cursor.read_text(encoding="utf-8"))
    entry = hooks["hooks"]["preToolUse"][0]
    assert entry["timeout"] == CONVERSATION_APPROVAL_HOOK_WATCHDOG
    assert entry["failClosed"] is True
    assert entry["command"].endswith(" cursor")

    agy_command = SimpleNamespace(
        argv=["agy"],
        agent_cli=SimpleNamespace(read_only=False, approval_command=""),
        environment={},
    )
    install_conversation_approval(str(root), "agy", agy_command)
    agy = root / "home" / ".gemini" / "config" / "hooks.json"
    assert agy.exists()
    hook = json.loads(agy.read_text(encoding="utf-8"))["hhcortex-approval"]["PreToolUse"]
    assert hook[0]["matcher"] == ".*"
    assert hook[0]["hooks"][0]["command"].endswith(" agy")


def test_conversation_sandbox_setup_helpers() -> None:
    zcode = docker_cli_setup("zcode", "zcode")
    assert "npm install" not in zcode
    assert "预装官方 ZCode CLI" in zcode
    assert "install" in zcode
    installer = script_cli_installer("https://example.test/install.sh")
    assert "https://example.test/install.sh" in installer
    assert "download_installer" in installer
    assert installer.count("download_installer") >= 3
    with pytest.raises(ValueError, match="不支持的会话CLI"):
        docker_cli_setup("unknown", "unknown")


def test_docker_process_argv_and_child_activity() -> None:
    argv = docker_conversation_process_argv("abc", ["codex", "--prompt"])
    assert argv[:2] == ["sh", "-c"]
    assert argv[2].startswith("if [ -n")
    assert argv[3] == "python3"
    assert "codex" in argv and "abc" in argv
    stop = docker_conversation_stop_argv("abc")
    assert stop[:2] == ["sh", "-c"]
    assert "abc" in stop
    assert conversation_child_activity("") == ""