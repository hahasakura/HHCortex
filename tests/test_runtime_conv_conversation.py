"""Tests for conversation assets, process helpers, login models, and MCP provisioning."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex.domain.models import CLIModel, MCPFileRef, MCPServerDefinition
from hhcortex.runtime.conversation_assets import (
    CONVERSATION_PROMPT_INPUT_DIR,
    ConversationStateError,
    agent_cli_conversation_role_directory,
    conversation_agent_cli_role_asset,
    conversation_asset,
    conversation_asset_directory,
    conversation_prompt_input_asset,
    conversation_skill_links,
    conversation_text_chunk_len,
    remove_conversation_skill_links,
    validate_conversation_root,
)
from hhcortex.runtime.conversation_journal import conversation_child_activity, read_conversation_journal
from hhcortex.runtime.conversation_login_models import (
    antigravity_login_models,
    claude_login_models_from_messages,
    codex_login_models_from_messages,
    discover_runner_login_models,
)
from hhcortex.runtime.conversation_process import (
    ConversationFile,
    ConversationProcessPool,
    ConversationProcessRequest,
    conversation_asset_path,
    conversation_process_id_expiry,
    conversation_remap,
    conversation_stdin_path,
    conversation_stdout_terminal,
    new_conversation_process_id,
    remap_conversation_stdin,
    replace_conversation_gateway,
)
from hhcortex.runtime.conversation_runner_login import (
    ConversationLoginSpec,
    prepare_conversation_runner_login,
    runner_login_spec,
)
from hhcortex.runtime.conversation_zcode import conversation_zcode_resume_argv, conversation_zcode_resume_script
from hhcortex.runtime.mcp_call import (
    match_mcp_call_server,
    mcp_call_aliases,
    mcp_call_config_servers,
    resolve_map,
    resolve_secret_string,
)
from hhcortex.runtime.mcp_provision import (
    managed_mcp_process_runtime,
    mcp_provision_hash,
    mcp_runtime_environment,
    mcp_runtime_path_dirs,
    mcp_runtime_working_directory,
    prepare_mcp_servers_for_driver,
    without_unprovisionable_mcp,
)


def test_conversation_asset_predicates() -> None:
    assert conversation_asset("attachments/a.txt") == (True, False)
    assert conversation_asset(CONVERSATION_PROMPT_INPUT_DIR + "/a.txt") == (True, True)
    assert conversation_asset("home/.claude/skills/demo/SKILL.md") == (True, False)
    assert conversation_asset("home/.dsh/hhcortex-roles/patch.json") == (True, False)
    assert conversation_asset("current-mcp.json") == (True, True)
    assert conversation_asset("foo-system.md") == (True, True)
    assert conversation_asset("home/.claude/settings.json") == (False, False)
    assert conversation_asset_directory("home/.claude/skills")
    assert not conversation_asset_directory("home/.claude/settings.json")
    assert conversation_prompt_input_asset("prompt-input/a.txt")
    assert agent_cli_conversation_role_directory("cursor") == "home/.cursor/hhcortex-roles/agents"
    assert agent_cli_conversation_role_directory("unknown") == ""
    assert conversation_agent_cli_role_asset("home/.cursor/hhcortex-roles/agents/demo.md")
    assert not conversation_agent_cli_role_asset("home/.cursor/other.md")


def test_conversation_root_validation_ignores_native_cache_links(tmp_path: Path) -> None:
    debug = tmp_path / "home" / ".codebuddy" / "debug"
    debug.mkdir(parents=True)
    (debug / "turn.log").write_text("native journal", encoding="utf-8")
    (debug / "latest").symlink_to("turn.log")
    (tmp_path / "home" / "cache").symlink_to("/unavailable/native/cache")
    validate_conversation_root(str(tmp_path))
    assert conversation_skill_links(str(tmp_path)) == []


def test_conversation_root_validation_rejects_asset_symlinks(tmp_path: Path) -> None:
    skills = tmp_path / "home" / ".claude" / "skills" / "demo"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("body", encoding="utf-8")
    (tmp_path / "home" / ".claude" / "skills" / "link").symlink_to("demo", target_is_directory=True)
    assert conversation_skill_links(str(tmp_path)) == ["home/.claude/skills/link"]
    removed = remove_conversation_skill_links(str(tmp_path))
    assert removed == ["home/.claude/skills/link"]
    with pytest.raises(ConversationStateError, match="不支持符号链接"):
        (tmp_path / "attachments").mkdir()
        (tmp_path / "attachments" / "evil").symlink_to(tmp_path / "outside")
        validate_conversation_root(str(tmp_path))


async def test_conversation_prepare_removes_skill_links_and_preserves_protected_checks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    skill = root / "home" / ".agents" / "skills" / "@publisher" / "design" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("installed skill", encoding="utf-8")
    outside.mkdir()
    (outside / "content").write_text("outside data", encoding="utf-8")
    links = {
        "home/.agents/skills/design": "@publisher/design",
        "home/.agents/skills/dangling": "missing-skill",
        "home/.agents/skills/external": str(outside),
        "home/.claude/skills": str(outside),
    }
    for rel, target in links.items():
        link_path = root / rel
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(target, target_is_directory=not target.startswith("@"))
    pool = ConversationProcessPool()
    result = await pool.handle(None, str(root), req=ConversationProcessRequest(operation="prepare"))
    assert result.removed_skill_links == sorted(links)
    validate_conversation_root(str(root))
    assert skill.read_text(encoding="utf-8") == "installed skill"
    assert (outside / "content").read_text(encoding="utf-8") == "outside data"
    again = await pool.handle(None, str(root), req=ConversationProcessRequest(operation="prepare"))
    assert again.removed_skill_links == []

    protected = tmp_path / "protected"
    target = tmp_path / "target"
    target.mkdir()
    guard = protected / "home" / ".codex" / "auth.json"
    guard.parent.mkdir(parents=True)
    skill_link = protected / "home" / ".agents" / "skills" / "alias"
    skill_link.parent.mkdir(parents=True)
    guard.symlink_to(target)
    skill_link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ConversationStateError) as excinfo:
        remove_conversation_skill_links(str(protected))
    message = str(excinfo.value)
    assert "home/.codex/auth.json" in message
    assert "不支持符号链接" in message
    assert str(protected) not in message
    with pytest.raises(ConversationStateError):
        validate_conversation_root(str(protected))
    assert guard.is_symlink()
    assert skill_link.is_symlink()


def test_conversation_text_chunk_len_respects_utf8_and_prefers_path_boundary() -> None:
    assert conversation_text_chunk_len(b"hello", 10) == 5
    text = "你好世界".encode()
    cut = conversation_text_chunk_len(text, 7)
    assert cut in (3, 6)
    assert cut <= 7
    assert text[:cut].decode("utf-8")
    prefix = b"abcdefghij/xyz"
    assert conversation_text_chunk_len(prefix, 12, "/xyz") == 10
    assert conversation_text_chunk_len("你好abc", 4) == 1


def test_conversation_process_pure_helpers(tmp_path: Path) -> None:
    assert conversation_stdout_terminal('{"type":"result"}')
    assert not conversation_stdout_terminal('{"type":"assistant"}')
    assert conversation_stdin_path("/a/b c", "codex") == "/a/b c"
    assert conversation_stdin_path('/a\\b"c', "codex") == "/a\\\\b\\\"c"
    assert conversation_remap("x/y", "x", "q") == "q/y"
    assert (
        remap_conversation_stdin('{"cwd":"/source/root"}', "/source/root", "/target/root", "", "codex")
        == '{"cwd":"/target/root"}'
    )
    pid = new_conversation_process_id()
    assert len(pid) == 48
    assert conversation_process_id_expiry(pid) > 0
    with pytest.raises(ValueError, match="invalid conversation process ID"):
        conversation_process_id_expiry("bad")
    with pytest.raises(ValueError, match="conversation asset outside root"):
        conversation_asset_path(str(tmp_path), str(tmp_path.parent / "elsewhere"))
    asset = tmp_path / "current-mcp.json"
    asset.write_text('{"gateway":"/old/gateway"}', encoding="utf-8")
    replace_conversation_gateway(str(tmp_path), "/old/gateway", "/new/gateway")
    assert asset.read_text(encoding="utf-8") == '{"gateway":"/new/gateway"}'


async def test_conversation_pool_prepare_sync_and_errors(tmp_path: Path) -> None:
    pool = ConversationProcessPool()
    root = tmp_path / "conv"
    root.mkdir()
    request = ConversationProcessRequest(
        operation="sync",
        files=[ConversationFile(path="attachments/a.txt", data=b"hello", mode=0o600)],
    )
    result = await pool.handle(None, str(root), req=request)
    assert result.root == str(root)
    assert (root / "attachments" / "a.txt").read_bytes() == b"hello"
    bad = ConversationProcessRequest(
        operation="sync", files=[ConversationFile(path="home/.claude/settings.json", data=b"{}")]
    )
    with pytest.raises(ValueError, match="invalid conversation asset"):
        await pool.handle(None, str(root), req=bad)
    with pytest.raises(ValueError, match="only transient conversations can be discarded"):
        await pool.handle(None, str(root), req=ConversationProcessRequest(operation="discard"))
    with pytest.raises(ValueError, match="原生对话进程已断开"):
        await pool.handle(
            None,
            str(root),
            req=ConversationProcessRequest(operation="poll", id="0" * 48),
        )
    pid = new_conversation_process_id()
    stopped = await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(operation="stop", id=pid),
    )
    assert stopped.done is True


def test_conversation_journal_reader(tmp_path: Path) -> None:
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash"}]}}\n',
        encoding="utf-8",
    )
    chunks: list[bytes] = []
    offset = read_conversation_journal(str(tmp_path), "journal.jsonl", 0, chunks.append)
    assert offset == journal.stat().st_size
    assert b"tool_use" in b"".join(chunks)
    assert conversation_child_activity("") == ""
    assert conversation_child_activity('{"type":"result"}') == (
        '{"event":"hhcortex_subagent_activity","frame":{"type":"result"}}'
    )


def test_conversation_login_model_parsers() -> None:
    out = "model-a\tModel A\nbad id\tBad\nmodel-a\tDuplicate\n\nmodel-b\t Model B \n"
    models = antigravity_login_models(out)
    assert [(m.id, m.name) for m in models] == [("model-a", "Model A"), ("model-b", "Model B")]

    codex_messages = [
        {"id": 1, "result": {}},
        {"id": 2, "result": {"account": {"email": "a@example.com"}}},
        {
            "id": 3,
            "result": {
                "data": [
                    {
                        "model": " gpt-5 ",
                        "displayName": "GPT-5",
                        "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}],
                    },
                    {"model": ""},
                ]
            },
        },
    ]
    parsed = codex_login_models_from_messages(codex_messages)
    assert parsed is not None
    assert parsed[0].id == "gpt-5"
    assert parsed[0].discovered_reasoning_efforts == ["low", "high"]
    assert [m.id for m in parsed] == ["gpt-5"]
    assert codex_login_models_from_messages([{"id": 1, "result": None}]) is None

    claude_message = {
        "type": "control_response",
        "response": {
            "request_id": "hhcortex-models",
            "subtype": "success",
            "response": {
                "models": [
                    {
                        "value": "claude-x",
                        "displayName": "Claude X",
                        "supportedEffortLevels": ["low", "medium"],
                    },
                    {"value": "claude-y", "displayName": "Claude Y", "supportsEffort": False},
                ]
            },
        },
    }
    claude = claude_login_models_from_messages([claude_message])
    assert claude is not None
    assert [m.id for m in claude] == ["claude-x", "claude-y"]
    assert claude[0].discovered_reasoning_efforts == ["low", "medium"]
    assert claude[1].discovered_reasoning_efforts == []
    failure = {"type": "control_response", "response": {"request_id": "hhcortex-models", "subtype": "error"}}
    assert claude_login_models_from_messages([failure]) is None


def _write_fake_login_cli(directory: Path, name: str, script: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    script_path = directory / f"{name}.py"
    script_path.write_text(script, encoding="utf-8")
    if os.name == "nt":
        launcher = directory / f"{name}.cmd"
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script_path}" %*\r\n',
            encoding="ascii",
        )
        return launcher
    launcher = directory / name
    launcher.write_text(
        f"#!/bin/sh\nexec {subprocess.list2cmdline([sys.executable, str(script_path)])} \"$@\"\n",
        encoding="utf-8",
    )
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return launcher


async def test_discover_runner_login_models_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    cases = [
        {
            "provider": "codex",
            "config_env": "CODEX_HOME",
            "login_file": "auth.json",
            "script": """
import json
import os
import pathlib
import sys

assert sys.argv[1:] == ["app-server"], sys.argv
assert "OPENAI_API_KEY" not in os.environ
assert "CODEX_API_KEY" not in os.environ
home = pathlib.Path(os.environ["HOME"])
assert home.name == "home" and home.parent.parent == pathlib.Path({isolated!r}), home
assert (pathlib.Path(os.environ["CODEX_HOME"]) / "auth.json").is_file()
request = json.loads(sys.stdin.readline())
assert request["method"] == "initialize", request
print('{{"id":1,"result":{{}}}}', flush=True)
request = json.loads(sys.stdin.readline())
assert request["method"] == "initialized", request
request = json.loads(sys.stdin.readline())
assert request["method"] == "account/read", request
print('{{"id":2,"result":{{"account":{{"email":"fixture@example.test"}}}}}}', flush=True)
request = json.loads(sys.stdin.readline())
assert request["method"] == "model/list", request
print(
    '{{"id":3,"result":{{"data":['
    '{{"id":"display-alias","model":"fixture-model","displayName":"Fixture Model",'
    '"supportedReasoningEfforts":[{{"reasoningEffort":"high"}},{{"reasoningEffort":"xhigh"}}]}},'
    '{{"model":"legacy"}},'
    '{{"model":"no-effort","supportedReasoningEfforts":[]}}'
    ']}}}}',
    flush=True,
)
""",
        },
        {
            "provider": "claude-code",
            "config_env": "CLAUDE_CONFIG_DIR",
            "login_file": ".credentials.json",
            "script": """
import json
import os
import pathlib
import sys

assert "ANTHROPIC_API_KEY" not in os.environ
assert not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
home = pathlib.Path(os.environ["HOME"])
assert home.name == "home" and home.parent.parent == pathlib.Path({isolated!r}), home
assert (pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".credentials.json").is_file()
if len(sys.argv) >= 3 and sys.argv[1:3] == ["auth", "status"]:
    print('{{"loggedIn":true,"email":"fixture@example.test"}}', flush=True)
    raise SystemExit(0)
assert sys.argv[1:] == [
    "-p", "--input-format", "stream-json", "--output-format", "stream-json",
    "--verbose", "--setting-sources", "",
], sys.argv
request = json.loads(sys.stdin.readline())
assert request["type"] == "control_request" and request["request"]["subtype"] == "initialize", request
print(
    '{{"type":"control_response","response":{{"subtype":"success","request_id":"hhcortex-models",'
    '"response":{{"models":['
    '{{"value":"fixture-model","displayName":"Fixture Model","supportsEffort":true,'
    '"supportedEffortLevels":["high","xhigh"]}},'
    '{{"value":"legacy"}},'
    '{{"value":"no-effort","supportsEffort":false}}'
    ']}}}}}}',
    flush=True,
)
""",
        },
    ]
    for case in cases:
        provider = case["provider"]
        isolated = tmp_path / f"isolated-{provider}"
        isolated.mkdir()
        for key in ("TMPDIR", "TEMP", "TMP"):
            monkeypatch.setenv(key, str(isolated))
        monkeypatch.setattr(tempfile, "tempdir", None)
        host = tmp_path / f"host-{provider}"
        host.mkdir()
        monkeypatch.setenv(case["config_env"], str(host))
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
        monkeypatch.setenv("OPENAI_API_KEY", "must-stay-on-host")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "must-stay-on-host")
        (host / case["login_file"]).write_text('{"test":true}', encoding="utf-8")
        script = case["script"].format(isolated=str(isolated))
        binary = _write_fake_login_cli(host, "cli", script)

        models = await discover_runner_login_models(None, provider, str(binary))
        assert [model.id for model in models] == ["fixture-model", "legacy", "no-effort"]
        assert (models[0].name, models[0].discovered_reasoning_efforts) == (
            "Fixture Model",
            ["high", "xhigh"],
        )
        assert models[1].discovered_reasoning_efforts is None
        assert models[2].discovered_reasoning_efforts == []
        assert list(isolated.iterdir()) == []

        (host / case["login_file"]).unlink()
        with pytest.raises(ValueError, match="登录态不可用"):
            await discover_runner_login_models(None, provider, str(binary))


async def test_discover_runner_login_models_rejects_unknown_provider() -> None:
    with pytest.raises(ValueError, match="该 CLI 暂不支持获取账号模型"):
        await discover_runner_login_models(None, "unknown", "binary")


def test_runner_login_spec_and_disabled_preparation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert runner_login_spec("codex") is not None
    assert runner_login_spec("claude-code") is not None
    assert runner_login_spec("agy") is not None
    assert runner_login_spec("unknown") is None
    spec = ConversationLoginSpec("Codex", ".codex", "auth.json", "CODEX_HOME", "codex")
    monkeypatch.setenv("HOME", str(tmp_path / "host"))
    cleanup, env = prepare_conversation_runner_login(str(tmp_path), spec, False)
    assert cleanup is None
    assert env is None

    claude = runner_login_spec("claude-code")
    assert claude is not None
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", " oauth-token ")
    claude_cleanup, claude_env = prepare_conversation_runner_login(str(tmp_path), claude, True)
    assert claude_cleanup is None
    assert claude_env == {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-token"}
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    host = tmp_path / "host" / ".codex"
    host.mkdir(parents=True)
    (host / "auth.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(host))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    cleanup, _env = prepare_conversation_runner_login(str(tmp_path), spec, True)
    staged = tmp_path / "home" / ".codex" / "auth.json"
    assert staged.exists()
    assert cleanup is not None
    cleanup()
    assert not staged.exists()


def test_zcode_resume_helpers(tmp_path: Path) -> None:
    script = conversation_zcode_resume_script()
    assert isinstance(script, bytes) and script.strip() != b""
    native = ["zcode", "--resume", "sess-1", "--disallowed-tools", "Bash Edit"]
    bound = ["zcode", "app-server"]
    argv = conversation_zcode_resume_argv(str(tmp_path), native, bound)
    assert argv[:4] == ["python3", str(tmp_path / "zcode-resume-model.py"), "zcode", "sess-1"]
    assert json.loads(argv[4]) == ["Bash", "Edit"]
    assert argv[5:] == bound
    assert conversation_zcode_resume_argv(str(tmp_path), ["zcode"], bound) is bound


def test_mcp_runtime_helpers_and_hash(tmp_path: Path) -> None:
    server = MCPServerDefinition(
        id="mcp-demo",
        name="Demo",
        command="/bin/demo",
        args=["--x"],
        working_directory="tools/../srv",
        install_script="npm install",
        path_entries=["node_modules/.bin", "/abs/ignored"],
        file_refs=[MCPFileRef(path="bin/demo", sha256="abc")],
    )
    assert mcp_runtime_working_directory(server) == ".agentflow/mcp/mcp-demo/srv"
    assert managed_mcp_process_runtime(server, "seatbelt")
    assert not managed_mcp_process_runtime(server, "docker")
    env = mcp_runtime_environment("/prefix")
    assert env["PREFIX"] == "/prefix"
    assert env["NPM_CONFIG_PREFIX"] == "/prefix"
    dirs = mcp_runtime_path_dirs(str(tmp_path), "/prefix", server)
    assert any(d.replace("\\", "/").endswith("node_modules/.bin") for d in dirs)
    assert any(d.replace("\\", "/").endswith("prefix/node_modules/.bin") for d in dirs)
    h1 = mcp_provision_hash(server, {"bin/demo": b"one"})
    h2 = mcp_provision_hash(server, {"bin/demo": b"two"})
    assert len(h1) == 16
    assert h1 != h2
    prepared = prepare_mcp_servers_for_driver([server], "seatbelt")
    assert prepared[0].command == ".agentflow/mcp-runtime/mcp-demo/launch"
    assert prepared[0].args == []
    assert server.command == "/bin/demo"


def test_without_unprovisionable_mcp_local_only(tmp_path: Path) -> None:
    from hhcortex.domain.models import AgentAssetBundle

    install = MCPServerDefinition(id="one", name="One", command="x", install_script="setup")
    plain = MCPServerDefinition(id="two", name="Two", command="y")
    assets = AgentAssetBundle(mcp_servers=[install, plain])
    kept, skipped = without_unprovisionable_mcp(SimpleNamespace(driver=lambda: "local"), assets)
    assert skipped == ["One"]
    assert [s.id for s in kept.mcp_servers] == ["two"]
    remote_assets = AgentAssetBundle(mcp_servers=[install, plain])
    kept2, skipped2 = without_unprovisionable_mcp(SimpleNamespace(driver=lambda: "docker"), remote_assets)
    assert skipped2 == []
    assert len(kept2.mcp_servers) == 2


def test_mcp_call_resolution_and_matching(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONV_TEST_TOKEN", "secret-value")
    monkeypatch.delenv("CONV_TEST_MISSING", raising=False)
    assert resolve_secret_string("Bearer ${secret:CONV_TEST_TOKEN}") == ("Bearer secret-value", True)
    assert resolve_secret_string("x ${secret:CONV_TEST_MISSING}") == ("", False)
    assert resolve_map(
        {"A": "plain", "B": "${secret:CONV_TEST_TOKEN}", "C": "${secret:CONV_TEST_MISSING}"}
    ) == {"A": "plain", "B": "secret-value"}
    servers = mcp_call_config_servers(
        [
            MCPServerDefinition(
                id="mcp-github-1",
                name="GitHub",
                market_id="market-github",
                url="https://api.githubcopilot.com/mcp/some-tool",
                transport="http",
            ),
            MCPServerDefinition(id="other", name="GitHub", command="/bin/x"),
        ]
    )
    assert servers
    gh = servers[0]
    assert "github" in [a.lower() for a in mcp_call_aliases(
        MCPServerDefinition(id="mcp-github-1", name="GitHub", market_id="market-github")
    )]
    assert match_mcp_call_server(servers, "market-github") is gh
    with pytest.raises(ValueError, match="匹配到多个"):
        match_mcp_call_server(servers, "GitHub")
    with pytest.raises(ValueError, match="请指定要调用的 MCP"):
        match_mcp_call_server(servers, " ")
    with pytest.raises(ValueError, match="当前任务没有 MCP"):
        match_mcp_call_server(servers, "missing")
    assert gh.url.startswith("https://")
    # Ensure dataclass CLIModel is constructed correctly where imported.
    assert CLIModel(id="x").id == "x"