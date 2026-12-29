"""Agent CLI command, credential, MCP, and private-home security tests.

Three cases are
already covered by existing runtime tests and are recorded as overlaps in the
migration gap notes: Kimi per-turn thinking configuration
(``test_runtime_agentcli_core.py``), Pi nested tool translation and DeepSeek
truncated-text final replacement (``test_runtime_agentcli_stream.py``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.domain.constants import GeminiAPIBaseURL
from hhcortex.domain.models import AgentCLICredential, CLIModel, User
from hhcortex.domain.user import ErrInvalidAntigravityGeminiBaseURL
from hhcortex.runtime.agent_cli import (
    AGENT_CLI_KEY_ENV,
    AGENT_CLI_PROTOCOL_CHAT,
    AgentCLIHome,
    AgentCLIMCPOptions,
    AgentCLIOptions,
    agent_cli_user_credentials,
    apply_agent_cli_credential,
    host_agent_cli_home,
    open_agent_cli_home,
    workspace_agent_cli_home,
    write_agent_cli_file,
    write_agent_cli_mcp_config,
)
from hhcortex.runtime.command_binding import (
    bind_agent_cli_command,
    bind_command,
)
from hhcortex.runtime.core import ProviderCredential, RunCredentials
from hhcortex.runtime.provider_agentcli import (
    AgentCLICommandOptions,
    agent_cli_command,
    agent_cli_private_home_key,
    agy_model_efforts,
    write_kimi_chat_agent,
)


def _chat_command(kind: str, **options: Any) -> Any:
    values: dict[str, Any] = {
        "chat": True,
        "prompt": "hello",
        "system_prompt": "SYSTEM",
    }
    values.update(options)
    if not values.get("model"):
        values["model"] = "m1"
    return agent_cli_command(kind, AgentCLICommandOptions(**values))


def test_agent_cli_command_chat_restrictions() -> None:
    cases = [
        ("cursor", {}, ["--force", "--approve-mcps", "--model", "m1"]),
        (
            "pi",
            {"system_prompt_file": "/s.md"},
            [
                "--exclude-tools",
                "bash,edit,write",
                "--tools",
                "read,codemode",
                "--append-system-prompt",
                "/s.md",
            ],
        ),
        ("dsh", {}, ["--permission-mode", "read-only"]),
        ("kimi", {"agent_file": "/a.md"}, ["--agent-file", "/a.md"]),
        ("opencode", {"resume": "ses_1"}, ["-s", "ses_1", "-m", "agentflow/m1"]),
    ]
    for kind, options, wanted in cases:
        command = _chat_command(kind, **options)
        assert command.provider == kind
        assert command.agent_cli.read_only
        for arg in wanted:
            assert arg in command.argv, (kind, arg, command.argv)

    cursor = _chat_command("cursor")
    assert "SYSTEM" in cursor.argv[-1]
    cursor_resumed = _chat_command("cursor", resume="c1")
    assert cursor_resumed.argv[-1] == "hello"
    for kind in ("kimi", "pi", "opencode"):
        command = _chat_command(kind)
        assert command.argv[-1] == "hello", (kind, command.argv)

    kimi_resumed = _chat_command("kimi", agent_file="/a.md", resume="session_1")
    assert "--agent-file" not in kimi_resumed.argv
    assert "session_1" in kimi_resumed.argv

    dsh_loop = agent_cli_command(
        "dsh", AgentCLICommandOptions(prompt="x")
    )
    assert "danger-full-access" in dsh_loop.argv

    for resume in ("", "native-session"):
        command = _chat_command("pi", workspace=True, resume=resume)
        assert not command.agent_cli.read_only
        assert "read,bash,edit,write,codemode" in command.argv
        assert "--exclude-tools" not in command.argv


def test_agent_cli_command_agy_effort_suffix() -> None:
    cases = [
        ("gemini-3.8-flash-medium", "low", "gemini-3.8-flash-low", False),
        ("gemini-3.8-flash-medium", "", "gemini-3.8-flash-medium", False),
        ("gemini-3.8-flash", "low", "gemini-3.8-flash", False),
        ("gemini-4-argon-xhigh", "max", "gemini-4-argon-max", False),
        ("gateway-model", "low", "gateway-model", False),
        ("claude-opus-5-5-medium", "high", "claude-opus-5-5-high", True),
        ("claude-sonnet-5-5-medium", "low", "claude-sonnet-5-5-low", True),
        ("claude-sonnet-5-5-medium", "", "claude-sonnet-5-5-medium", True),
        ("claude-opus-5-5-high", "", "claude-opus-5-5-high", True),
        ("claude-opus-5-5-medium", "high", "claude-opus-5-5-medium", False),
    ]
    for model, effort, wanted, runner_login in cases:
        argv = agent_cli_command(
            "agy",
            AgentCLICommandOptions(
                model=model,
                effort=effort,
                prompt="p",
                runner_login=runner_login,
            ),
        ).argv
        index = argv.index("--model")
        assert argv[index + 1] == wanted, (model, effort, argv)
        want_effort = effort != "" and agy_model_efforts(model) is not None
        assert ("--effort" in argv) is want_effort, (model, effort, argv)


def test_apply_agent_cli_credential(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    home_root.mkdir()
    home = host_agent_cli_home(str(home_root))
    with pytest.raises(ValueError, match="API Key"):
        apply_agent_cli_credential(
            "opencode",
            ProviderCredential(),
            AgentCLIOptions(model="m"),
            home,
            str(home_root),
            [],
        )
    with pytest.raises(ValueError, match="Base URL"):
        apply_agent_cli_credential(
            "pi",
            ProviderCredential(api_key="k"),
            AgentCLIOptions(model="m"),
            home,
            str(home_root),
            [],
        )
    with pytest.raises(ValueError, match="模型"):
        apply_agent_cli_credential(
            "kimi",
            ProviderCredential(api_key="k"),
            AgentCLIOptions(),
            home,
            str(home_root),
            [],
        )

    _, env = apply_agent_cli_credential(
        "opencode",
        ProviderCredential(
            api_key="secret-key",
            base_url="https://gw.example/",
            protocol="messages",
        ),
        AgentCLIOptions(model="m"),
        home,
        str(home_root),
        ["opencode", "run", "x"],
    )
    assert env[AGENT_CLI_KEY_ENV] == "secret-key"
    assert "secret-key" not in env["OPENCODE_CONFIG_CONTENT"]
    assert '"baseURL":"https://gw.example/v1"' in env["OPENCODE_CONFIG_CONTENT"]
    assert "@ai-sdk/anthropic" in env["OPENCODE_CONFIG_CONTENT"]
    assert env["OPENCODE_DISABLE_AUTOUPDATE"] == "1"

    _, env = apply_agent_cli_credential(
        "kimi",
        ProviderCredential(
            api_key="secret-key",
            base_url="https://api.example/v1",
            protocol="responses",
        ),
        AgentCLIOptions(model="m"),
        home,
        "/w/home",
        None,
    )
    toml = (home_root / ".kimi-code" / "config.toml").read_text(encoding="utf-8")
    assert env["KIMI_CODE_HOME"] == "/w/home/.kimi-code"
    assert 'type = "openai_responses"' in toml
    assert "secret-key" not in toml
    assert env["KIMI_CODE_NO_AUTO_UPDATE"] == "1"

    argv = ["agy", "--output-format", "stream-json", "-p", "hi"]
    argv, env = apply_agent_cli_credential(
        "agy",
        ProviderCredential(api_key="g"),
        AgentCLIOptions(read_only=True),
        home,
        str(home_root),
        argv,
    )
    index = argv.index("--settings")
    assert argv[index + 2] == "-p"
    assert env["GEMINI_API_KEY"] == "g"
    settings = json.loads(argv[index + 1])
    assert settings["modelProvider"] == "gemini"
    assert "command(*)" in settings["permissions"]["deny"]
    argv2, _ = apply_agent_cli_credential(
        "agy",
        ProviderCredential(api_key="g"),
        AgentCLIOptions(),
        home,
        str(home_root),
        ["agy", "-p", "hi"],
    )
    assert "--settings" not in argv2

    argv, _ = apply_agent_cli_credential(
        "dsh",
        ProviderCredential(api_key="d"),
        AgentCLIOptions(model="deepseek-v4-flash"),
        host_agent_cli_home(str(tmp_path / "dsh-home")),
        "/h",
        ["dsh", "--profile", "headless", "--json", "x"],
    )
    assert argv[:5] == [
        "dsh",
        "--profile",
        "headless",
        "--patch",
        "/h/.dsh/agentflow-model.json",
    ]


def test_antigravity_gemini_runtime_base_url(tmp_path: Path) -> None:
    cases = [
        ("default endpoint", "", "", False),
        ("saved Gemini version", GeminiAPIBaseURL + "/v1beta/", GeminiAPIBaseURL, False),
        (
            "proxy prefix",
            "https://gw.example/custom%20prefix/v1beta",
            "https://gw.example/custom%20prefix",
            False,
        ),
        ("hostname is a version", "https://v1beta/", "https://v1beta", False),
        (
            "Gemini endpoint",
            "https://gw.example/v1beta/interactions",
            "",
            True,
        ),
        ("official v1 path", GeminiAPIBaseURL + "/v1", "", True),
    ]
    for index, (name, base_url, wanted, invalid) in enumerate(cases):
        del name
        home_root = tmp_path / f"case-{index}"
        home_root.mkdir()
        cred = ProviderCredential(api_key="fixture-key", base_url=base_url)
        if invalid:
            with pytest.raises(ErrInvalidAntigravityGeminiBaseURL):
                apply_agent_cli_credential(
                    "agy",
                    cred,
                    AgentCLIOptions(model="gemini-fixture"),
                    host_agent_cli_home(str(home_root)),
                    str(home_root),
                    [],
                )
            continue
        _, env = apply_agent_cli_credential(
            "agy",
            cred,
            AgentCLIOptions(model="gemini-fixture"),
            host_agent_cli_home(str(home_root)),
            str(home_root),
            [],
        )
        for key in ("GOOGLE_GEMINI_BASE_URL", "GEMINI_BASE_URL"):
            assert env.get(key, "") == wanted, (base_url, key, env)
            assert (key in env) is (wanted != ""), (base_url, key, env)

    home_root = tmp_path / "gateway"
    home_root.mkdir()
    cred = ProviderCredential(
        api_key="fixture-key",
        base_url="https://gw.example/v1",
        protocol=AGENT_CLI_PROTOCOL_CHAT,
    )
    _, env = apply_agent_cli_credential(
        "agy",
        cred,
        AgentCLIOptions(model="gateway-fixture"),
        host_agent_cli_home(str(home_root)),
        str(home_root),
        [],
    )
    assert env["AGY_LLM_GATEWAY_URL"] == cred.base_url


def test_deep_seek_shell_tools_follow_conversation_mode(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    home_root.mkdir()
    cases = [
        ("platform", AgentCLICommandOptions(chat=True), True),
        (
            "workspace",
            AgentCLICommandOptions(chat=True, workspace=True, resume="session-1"),
            False,
        ),
        (
            "return to platform",
            AgentCLICommandOptions(chat=True, resume="session-1"),
            True,
        ),
        ("loop role", AgentCLICommandOptions(), False),
    ]
    for _name, options, want_disabled in cases:
        command = agent_cli_command("dsh", options)
        apply_agent_cli_credential(
            "dsh",
            ProviderCredential(api_key="fixture"),
            command.agent_cli,
            host_agent_cli_home(str(home_root)),
            str(home_root),
            command.argv,
        )
        patch = json.loads(
            (home_root / ".dsh" / "agentflow-model.json").read_text(
                encoding="utf-8"
            )
        )
        disabled = {
            str(item.get("id", "")): bool(item.get("disabled", False))
            for item in patch
        }
        for tool_id in ("tool-bash", "tool-pwsh"):
            assert disabled.get(tool_id, False) is want_disabled, (
                _name,
                tool_id,
                disabled,
            )


def test_open_code_zhipu_flash_output_limit(tmp_path: Path) -> None:
    cases = [
        (
            "Zhipu Flash",
            "https://open.bigmodel.cn/api/paas/v4/",
            "glm-4-flash-250414",
            AGENT_CLI_PROTOCOL_CHAT,
            16384,
        ),
        (
            "Zhipu 4.5 Flash",
            "https://open.bigmodel.cn/api/paas/v4",
            "glm-4.5-flash",
            AGENT_CLI_PROTOCOL_CHAT,
            98304,
        ),
        (
            "Zhipu 4.5 Flash typed in mixed case",
            "https://open.bigmodel.cn/api/paas/v4",
            "GLM-4.5-Flash",
            AGENT_CLI_PROTOCOL_CHAT,
            98304,
        ),
        (
            "Zhipu Z1 Flash",
            "https://open.bigmodel.cn/api/paas/v4",
            "glm-z1-flash",
            AGENT_CLI_PROTOCOL_CHAT,
            32768,
        ),
        (
            "4.5 via custom gateway",
            "https://example.com/v1",
            "glm-4.5-flash",
            AGENT_CLI_PROTOCOL_CHAT,
            0,
        ),
        (
            "4.5 via messages protocol",
            "https://open.bigmodel.cn/api/anthropic",
            "glm-4.5-flash",
            "messages",
            0,
        ),
        (
            "another model",
            "https://open.bigmodel.cn/api/paas/v4",
            "glm-4.7-flash",
            AGENT_CLI_PROTOCOL_CHAT,
            0,
        ),
        (
            "custom gateway",
            "https://open.bigmodel.cn.example.com/v1",
            "glm-4-flash-250414",
            AGENT_CLI_PROTOCOL_CHAT,
            0,
        ),
        (
            "different protocol",
            "https://open.bigmodel.cn/api/anthropic",
            "glm-4-flash-250414",
            "messages",
            0,
        ),
    ]
    for index, (_name, base_url, model, protocol, wanted_output) in enumerate(
        cases
    ):
        home_root = tmp_path / f"case-{index}"
        home_root.mkdir()
        _, env = apply_agent_cli_credential(
            "opencode",
            ProviderCredential(
                api_key="fixture", base_url=base_url, protocol=protocol
            ),
            AgentCLIOptions(model=model),
            host_agent_cli_home(str(home_root)),
            str(home_root),
            ["opencode", "run", "fixture"],
        )
        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        models = config["provider"]["agentflow"]["models"]
        limit = models[model].get("limit", {})
        assert limit.get("output", 0) == wanted_output, (
            model,
            base_url,
            protocol,
            limit,
        )
        if wanted_output != 0:
            assert limit.get("context") == 131072


def test_write_agent_cli_mcp_config_chat(tmp_path: Path) -> None:
    entries = {
        "gw": {
            "type": "http",
            "url": "http://127.0.0.1:1/mcp",
            "headers": {"Authorization": "Bearer t"},
        }
    }

    def read(home_root: Path, rel: str) -> dict[str, Any]:
        return json.loads((home_root / rel).read_text(encoding="utf-8"))

    home_root = tmp_path / "home"
    home_root.mkdir()
    home = host_agent_cli_home(str(home_root))
    write_agent_cli_mcp_config(
        "cursor", home, entries, AgentCLIMCPOptions(read_only=True)
    )
    deny = read(home_root, ".cursor/cli-config.json")["permissions"]["deny"]
    assert "Shell(**)" in deny
    server = read(home_root, ".cursor/mcp.json")["mcpServers"]["gw"]
    assert server["url"] == "http://127.0.0.1:1/mcp"

    write_agent_cli_mcp_config("cursor", home, entries, AgentCLIMCPOptions())
    deny = read(home_root, ".cursor/cli-config.json")["permissions"]["deny"]
    assert deny == []

    write_agent_cli_mcp_config(
        "opencode", home, entries, AgentCLIMCPOptions(read_only=True)
    )
    doc = read(home_root, ".config/opencode/opencode.json")
    permission = doc["permission"]
    assert permission["bash"] == "deny"
    assert permission["edit"] == "deny"
    assert doc["mcp"]["gw"]["type"] == "remote"

    write_agent_cli_mcp_config("agy", home, entries, AgentCLIMCPOptions())
    server = read(home_root, ".gemini/config/mcp_config.json")["mcpServers"]["gw"]
    assert server.get("serverUrl") is not None


def test_write_kimi_chat_agent(tmp_path: Path) -> None:
    path = tmp_path / "agent.md"
    write_kimi_chat_agent(str(path), "Be terse.")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\nname: agentflow-chat\n")
    assert "disallowedTools: [Bash, Edit, Write" in text
    assert 'subagents: ["*"]' in text
    assert text.endswith("---\nBe terse.\n")


def test_agent_cli_user_credentials() -> None:
    models = [CLIModel(id="widget", efforts={"low": "widget-low"})]
    user = User(
        agent_cli_credentials={
            "kimi": AgentCLICredential(
                api_key="k",
                base_url="u",
                protocol="messages",
                models=models,
            )
        }
    )
    creds = agent_cli_user_credentials(user)
    assert creds is not None
    assert creds["kimi"] == ProviderCredential(
        api_key="k", base_url="u", protocol="messages", models=models
    )
    assert agent_cli_user_credentials(User()) is None


def test_write_agent_cli_file_security(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    home_root.mkdir()
    home = host_agent_cli_home(str(home_root))
    data = b'{"test":true}'
    write_agent_cli_file(home, ".cursor/cli-config.json", data)
    assert (home_root / ".cursor" / "cli-config.json").read_bytes() == data

    invalid_paths = [
        "../escape.json",
        "../../escape.json",
        "sub/../../escape.json",
        "/etc/passwd",
        str(Path("..") / "foo.json"),
    ]
    for invalid in invalid_paths:
        with pytest.raises(ValueError):
            write_agent_cli_file(home, invalid, data)


def test_write_agent_cli_file_rejects_symlinked_home(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    home_path = tmp_path / "parent" / "home"
    home_path.parent.mkdir()
    os.symlink(str(outside), str(home_path), target_is_directory=True)
    with pytest.raises(OSError):
        write_agent_cli_file(
            host_agent_cli_home(str(home_path)), ".kimi-code/config.toml", b"x"
        )
    assert list(outside.iterdir()) == []


async def test_bind_command_rejects_symlinked_parents_before_writing_credentials(
    tmp_path: Path,
) -> None:
    for kind in ("kimi", "zcode"):
        for component in (".agentflow", "private-home", "tmp", "home"):
            workspace = tmp_path / f"{kind}-{component}-workspace"
            outside = tmp_path / f"{kind}-{component}-outside"
            workspace.mkdir()
            outside.mkdir()
            command = agent_cli_command(
                kind, AgentCLICommandOptions(model="m", prompt="p")
            )
            command.private_home = True
            command.private_home_key = kind + "-agent-1"
            command.credential_bindings = ["agent-cli"]
            link = workspace / ".agentflow"
            if component != ".agentflow":
                link = link / component
                if component == "home":
                    link = (
                        workspace
                        / ".agentflow"
                        / "private-home"
                        / command.private_home_key
                    )
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(outside), str(link), target_is_directory=True)
            sandbox = SimpleNamespace(workspace=str(workspace), environment={})
            credentials = RunCredentials(
                agent_cli={
                    kind: ProviderCredential(
                        api_key="fake-test-key", base_url="https://example.test"
                    )
                }
            )
            with pytest.raises((RuntimeError, OSError, ValueError)):
                await bind_command(
                    None, sandbox, str(workspace), command, credentials
                )
            assert list(outside.iterdir()) == []


async def test_bind_agent_cli_command_rejects_symlinked_private_home(
    tmp_path: Path,
) -> None:
    for kind in ("kimi", "zcode"):
        workspace = tmp_path / f"{kind}-workspace"
        outside = tmp_path / f"{kind}-outside"
        workspace.mkdir()
        outside.mkdir()
        command = agent_cli_command(
            kind, AgentCLICommandOptions(model="m", prompt="p")
        )
        command.private_home = True
        command.private_home_key = kind + "-agent-1"
        parent = workspace / ".agentflow" / "private-home"
        parent.mkdir(parents=True)
        os.symlink(
            str(outside),
            str(parent / command.private_home_key),
            target_is_directory=True,
        )
        sandbox = SimpleNamespace(workspace=str(workspace), environment={})
        with pytest.raises((RuntimeError, OSError, ValueError)):
            bind_agent_cli_command(
                sandbox,
                str(workspace),
                command,
                ProviderCredential(
                    api_key="secret-key", base_url="https://example.test"
                ),
                command.argv,
            )
        with pytest.raises((RuntimeError, OSError, ValueError)):
            await bind_command(
                None, sandbox, str(workspace), command, RunCredentials()
            )
        assert list(outside.iterdir()) == []


def test_write_agent_cli_mcp_config_rejects_symlinked_ancestors(
    tmp_path: Path,
) -> None:
    entries = {
        "gw": {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    }
    for kind in ("kimi", "zcode", "cursor"):
        for component in (".agentflow", "private-home", "home"):
            workspace = tmp_path / f"{kind}-{component}-workspace"
            outside = tmp_path / f"{kind}-{component}-outside"
            workspace.mkdir()
            outside.mkdir()
            name = agent_cli_private_home_key(kind, "agent-1")
            link = {
                ".agentflow": workspace / ".agentflow",
                "private-home": workspace / ".agentflow" / "private-home",
                "home": workspace / ".agentflow" / "private-home" / name,
            }[component]
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(outside), str(link), target_is_directory=True)
            with pytest.raises((RuntimeError, OSError, ValueError)):
                write_agent_cli_mcp_config(
                    kind,
                    workspace_agent_cli_home(str(workspace), name),
                    entries,
                    AgentCLIMCPOptions(),
                )
            try:
                apply_agent_cli_credential(
                    kind,
                    ProviderCredential(
                        api_key="fake-test-key",
                        base_url="https://example.test",
                    ),
                    AgentCLIOptions(model="m"),
                    workspace_agent_cli_home(str(workspace), name),
                    "/h",
                    [kind],
                )
            except (RuntimeError, OSError, ValueError):
                pass
            else:
                assert kind == "cursor"
            assert list(outside.iterdir()) == []


def test_bind_agent_cli_command_rejects_symlinked_private_home_parent(
    tmp_path: Path,
) -> None:
    for kind in ("kimi", "zcode"):
        workspace = tmp_path / f"{kind}-workspace"
        outside = tmp_path / f"{kind}-outside"
        workspace.mkdir()
        outside.mkdir()
        command = agent_cli_command(
            kind, AgentCLICommandOptions(model="m", prompt="p")
        )
        command.private_home = True
        command.private_home_key = kind + "-agent-1"
        (workspace / ".agentflow").mkdir(parents=True)
        os.symlink(
            str(outside),
            str(workspace / ".agentflow" / "private-home"),
            target_is_directory=True,
        )
        sandbox = SimpleNamespace(workspace=str(workspace), environment={})
        with pytest.raises((RuntimeError, OSError, ValueError)):
            bind_agent_cli_command(
                sandbox,
                str(workspace),
                command,
                ProviderCredential(
                    api_key="fake-test-key", base_url="https://example.test"
                ),
                command.argv,
            )
        assert list(outside.iterdir()) == []


def test_open_agent_cli_home_trusts_base(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    links = tmp_path / "links"
    links.mkdir()
    base = links / "base"
    os.symlink(str(real), str(base), target_is_directory=True)
    write_agent_cli_file(
        AgentCLIHome(base=str(base), rel="a/home"),
        ".kimi-code/config.toml",
        b"x",
    )
    assert (
        real / "a" / "home" / ".kimi-code" / "config.toml"
    ).read_bytes() == b"x"
    for rel in ("", ".", "..", "../x", "/abs"):
        with pytest.raises((ValueError, OSError)):
            open_agent_cli_home(AgentCLIHome(base=str(base), rel=rel))
