"""Tests for agent_cli, zcode, opencode, subagent, and cursor model behavior."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex.domain import user as domain_user
from hhcortex.domain.models import CLIModel
from hhcortex.runtime.agent_cli import (
    AGENT_CLI_KEY_ENV,
    KIMI_THINKING_EFFORT_ENV,
    AgentCLIHome,
    AgentCLIMCPOptions,
    AgentCLIOptions,
    agent_cli_binary,
    agent_cli_label,
    agent_cli_protocols,
    agent_cli_user_credentials,
    apply_agent_cli_credential,
    dsh_gateway_model_efforts,
    is_agent_cli,
    write_agent_cli_mcp_config,
    zhipu_flash_output_limit,
)
from hhcortex.runtime.agent_cli_antigravity_subagents import AntigravitySubagentObserver
from hhcortex.runtime.agent_cli_cursor_subagents import CursorSubagentObserver, cursor_subagent_frame
from hhcortex.runtime.agent_cli_opencode import (
    OPEN_CODE_APPROVAL_VERSION_ENV,
    prepare_open_code_command,
)
from hhcortex.runtime.agent_cli_stream import new_agent_cli_translator
from hhcortex.runtime.agent_cli_zcode import (
    ZCODE_CONFIG_PATH,
    ZCODE_DEFAULT_MODEL,
    ZCODE_PERSONAL_FILE_ENV,
)
from hhcortex.runtime.agy_models import (
    agy_account_model_efforts,
    agy_model_efforts,
    fold_agy_account_models,
    split_agy_model_effort,
)
from hhcortex.runtime.cli_version import cli_version_from_output
from hhcortex.runtime.core import CommandSpec
from hhcortex.runtime.cursor_models import (
    cursor_family_row,
    cursor_model_efforts,
    cursor_model_family,
    cursor_model_id,
    cursor_models,
    fold_cursor_cli_models,
    merge_plain_cursor_families,
    scan_cursor_cli_models,
    strip_cursor_effort_name,
)


def _cred(**kwargs: object) -> SimpleNamespace:
    defaults = {"api_key": "", "base_url": "", "protocol": "", "models": []}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_agent_cli_basics() -> None:
    assert is_agent_cli("opencode") and is_agent_cli("zcode")
    assert not is_agent_cli("unknown")
    assert agent_cli_binary("cursor") == "cursor-agent"
    assert agent_cli_binary("opencode") == "opencode"
    assert agent_cli_label("cursor") == "Cursor CLI"
    assert agent_cli_label("dsh") == "DeepSeek Harness"
    assert agent_cli_protocols("opencode")
    assert dsh_gateway_model_efforts("https://open.bigmodel.cn/api/paas/v4", "glm-5.3-flash") == [
        "low",
        "high",
        "max",
    ]
    assert dsh_gateway_model_efforts("https://other.example/api/paas/v4", "glm-5.3-flash") is None
    assert zhipu_flash_output_limit("https://open.bigmodel.cn/api/paas/v4", "chat", "glm-4-flash-250414") == (
        16384,
        True,
    )
    assert zhipu_flash_output_limit("https://open.bigmodel.cn", "messages", "glm-4-flash-250414") == (0, False)


def test_agent_cli_user_credentials() -> None:
    cred = SimpleNamespace(api_key="k", base_url="u", protocol="chat", models=[])
    user = SimpleNamespace(agent_cli_credentials={"opencode": cred})
    out = agent_cli_user_credentials(user)
    assert out is not None and out["opencode"].api_key == "k"
    assert agent_cli_user_credentials(SimpleNamespace(agent_cli_credentials={})) is None


def test_write_agent_cli_mcp_config_zcode(tmp_path: Path) -> None:
    home = AgentCLIHome(base=str(tmp_path), rel="home")
    entries = {
        "web": {"type": "http", "url": "https://m.example/mcp", "headers": {"Authorization": "Bearer t"}},
        "bare": {"type": "http", "url": "https://m.example/bare", "headers": None},
        "local": {"command": "node", "args": None, "cwd": "", "env": {}},
        "full": {"command": "npx", "args": ["-y", "x"], "cwd": "/w", "env": {"A": "1"}},
    }
    write_agent_cli_mcp_config("zcode", home, entries, AgentCLIMCPOptions(read_only=True))
    doc = json.loads((tmp_path / "home" / ZCODE_CONFIG_PATH).read_text(encoding="utf-8"))
    servers = doc["mcp"]["servers"]
    assert doc["features"]["mcp"] is True and len(servers) == 4
    assert sorted(servers["web"]) == ["headers", "type", "url"]
    assert sorted(servers["bare"]) == ["type", "url"]
    assert sorted(servers["local"]) == ["command", "enabled", "timeoutMs", "type"]
    assert sorted(servers["full"]) == ["args", "command", "cwd", "enabled", "env", "timeoutMs", "type"]
    assert servers["full"]["type"] == "stdio"
    assert servers["full"]["timeoutMs"] == 600000
    assert servers["full"]["enabled"] is True


def test_apply_agent_cli_credential_opencode_kimi_agy(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    home_root.mkdir()
    home = AgentCLIHome(base=str(tmp_path), rel="home")
    with pytest.raises(ValueError, match="API Key"):
        apply_agent_cli_credential("opencode", _cred(), AgentCLIOptions(model="m"), home, str(home_root), [])
    with pytest.raises(ValueError, match="Base URL"):
        apply_agent_cli_credential(
            "pi", _cred(api_key="k"), AgentCLIOptions(model="m"), home, str(home_root), []
        )
    with pytest.raises(ValueError, match="模型"):
        apply_agent_cli_credential("kimi", _cred(api_key="k"), AgentCLIOptions(), home, str(home_root), [])

    _, env = apply_agent_cli_credential(
        "opencode",
        _cred(api_key="secret-key", base_url="https://gw.example/", protocol="messages"),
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
        _cred(api_key="secret-key", base_url="https://api.example/v1", protocol="responses"),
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
        "agy", _cred(api_key="g"), AgentCLIOptions(read_only=True), home, str(home_root), argv
    )
    index = argv.index("--settings")
    assert argv[index + 2] == "-p"
    assert env["GEMINI_API_KEY"] == "g"
    settings = json.loads(argv[index + 1])
    assert settings["modelProvider"] == "gemini"
    assert "command(*)" in settings["permissions"]["deny"]
    argv2, _ = apply_agent_cli_credential(
        "agy", _cred(api_key="g"), AgentCLIOptions(), home, str(home_root), ["agy", "-p", "hi"]
    )
    assert "--settings" not in argv2


def test_kimi_thinking_uses_per_turn_env(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    home_root.mkdir()
    home = AgentCLIHome(base=str(tmp_path), rel="home")
    for effort, thinking in (("none", "off"), ("thinking", "on"), ("max", "max"), ("", None)):
        options = AgentCLIOptions(model="fixture-model", effort=effort)
        _, env = apply_agent_cli_credential(
            "kimi", _cred(api_key="fixture-key"), options, home, str(home_root), ["kimi", "session", "test"]
        )
        if thinking is None:
            assert KIMI_THINKING_EFFORT_ENV not in env
        else:
            assert env[KIMI_THINKING_EFFORT_ENV] == thinking
        config = (home_root / ".kimi-code" / "config.toml").read_text(encoding="utf-8")
        assert "[thinking]" not in config


def test_apply_zcode_credential_and_protocols(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    home_root.mkdir()
    home = AgentCLIHome(base=str(tmp_path), rel="home")
    write_agent_cli_mcp_config(
        "zcode",
        home,
        {"gw": {"type": "http", "url": "http://127.0.0.1:1/mcp"}},
        AgentCLIMCPOptions(),
    )
    argv = ["zcode", "--prompt", "it's \"quoted\" $HOME"]
    bound, env = apply_agent_cli_credential(
        "zcode",
        _cred(api_key=" secret-key "),
        AgentCLIOptions(model="glm-5.3", effort="max"),
        home,
        "/w/home",
        argv,
    )
    assert bound[:4] == ["sh", "-c", bound[2], "zcode"]
    assert bound[4:] == argv
    key_files = list((home_root / ".zcode" / "v2").glob("provider_config.*.json"))
    assert len(key_files) == 1
    assert env[ZCODE_PERSONAL_FILE_ENV] == "/w/home/.zcode/v2/" + key_files[0].name
    assert env["ZCODE_DATA_BASE_DIR"] == "/w/home"
    assert env["USERPROFILE"] == "/w/home"
    rules = json.loads(key_files[0].read_text(encoding="utf-8"))["config"]
    provider = rules["providerConfigRules"]["providerRules"][0]
    config = provider["config"]
    assert provider["providerId"] == "agentflow"
    assert config["access"]["apiKey"] == "secret-key"
    assert config["access"]["type"] == "api-key"
    assert config["api"]["type"] == "anthropic-messages"
    assert config["api"]["baseUrl"] == "https://open.bigmodel.cn/api/anthropic"
    assert config["personalModelIds"][0] == "glm-5.3"
    assert rules["defaultModelSelection"]["modelId"] == "glm-5.3"
    selection = rules["defaultModelSelection"]
    assert selection.get("options") is None
    model_rule = rules["modelConfigRules"]["providerModelRules"][0]
    assert model_rule["modelId"] == "glm-5.3"
    assert (
        model_rule["config"]["optionSpecs"]["reasoningLevel"]["map"]
        == '{"output_config":{"effort":"max"},"thinking":{"type":"enabled"}}'
    )
    cli_config = json.loads((home_root / ZCODE_CONFIG_PATH).read_text(encoding="utf-8"))
    assert "secret-key" not in json.dumps(cli_config)
    assert cli_config["features"]["mcp"] is True
    assert "gw" in cli_config["mcp"]["servers"]

    existing = (
        '{"hooks":{"events":{"SessionStart":[{"hooks":[{"type":"command","command":"echo hi"}]}],'
        '"Stop":[{"hooks":[]}]}},"other":1}'
    )
    (home_root / ZCODE_CONFIG_PATH).write_text(existing, encoding="utf-8")
    _, env2 = apply_agent_cli_credential(
        "zcode", _cred(api_key="k"), AgentCLIOptions(model="glm-5.3"), home, "/w/home", argv
    )
    assert env2[ZCODE_PERSONAL_FILE_ENV] != env[ZCODE_PERSONAL_FILE_ENV]
    assert len(list((home_root / ".zcode" / "v2").glob("provider_config.*.json"))) == 2
    cli_config = json.loads((home_root / ZCODE_CONFIG_PATH).read_text(encoding="utf-8"))
    assert len(cli_config["hooks"]["events"]["SessionStart"]) == 1
    assert "Stop" in cli_config["hooks"]["events"]
    assert cli_config["other"] == 1

    for base_url, protocol, want_url, want_type in (
        ("", "chat", "https://open.bigmodel.cn/api/anthropic", "anthropic-messages"),
        ("https://gw.example/v1/", "chat", "https://gw.example/v1", "openai-chat-completions"),
        ("https://gw.example/v1", "responses", "https://gw.example/v1", "openai-responses"),
        ("https://gw.example", "messages", "https://gw.example", "anthropic-messages"),
        ("https://gw.example", "", "https://gw.example", "anthropic-messages"),
    ):
        case_root = tmp_path / f"case-{len(want_url)}-{protocol}-{base_url.count('/')}"
        case_root.mkdir()
        case_home = AgentCLIHome(base=str(case_root), rel="home")
        apply_agent_cli_credential(
            "zcode",
            _cred(api_key="k", base_url=base_url, protocol=protocol),
            AgentCLIOptions(model="m"),
            case_home,
            str(case_root / "home"),
            ["zcode"],
        )
        files = list((case_root / "home" / ".zcode" / "v2").glob("provider_config.*.json"))
        api = json.loads(files[0].read_text(encoding="utf-8"))["config"]["providerConfigRules"][
            "providerRules"
        ][0]["config"]["api"]
        assert (api["baseUrl"], api["type"]) == (want_url, want_type)

    for model in ("", "default"):
        case_root = tmp_path / f"default-{model or 'empty'}"
        case_root.mkdir()
        case_home = AgentCLIHome(base=str(case_root), rel="home")
        apply_agent_cli_credential(
            "zcode", _cred(api_key="k"), AgentCLIOptions(model=model), case_home, str(case_root / "home"), ["zcode"]
        )
        files = list((case_root / "home" / ".zcode" / "v2").glob("provider_config.*.json"))
        selection = json.loads(files[0].read_text(encoding="utf-8"))["config"]["defaultModelSelection"]
        assert selection["modelId"] == ZCODE_DEFAULT_MODEL
    with pytest.raises(ValueError, match="模型"):
        apply_agent_cli_credential(
            "zcode",
            _cred(api_key="k", base_url="https://gw.example"),
            AgentCLIOptions(model="default"),
            home,
            "/h",
            ["zcode"],
        )
    with pytest.raises(ValueError, match="ZCode API Key"):
        apply_agent_cli_credential("zcode", _cred(), AgentCLIOptions(model="m"), home, "/h", ["zcode"])


def test_zcode_translator_routes_children_and_failures() -> None:
    translate = new_agent_cli_translator("zcode")
    toggle = translate('{"type":"turn.started","sessionId":"sess_main"}')
    assert isinstance(toggle, list)
    assert translate(
        '{"type":"model.streaming","sessionId":"sess_subagent_agent_1","payload":'
        '{"kind":"text_delta","assistantMessageId":"message","delta":"Child progress"}}'
    ) == []
    start = "\n".join(
        translate(
            '{"type":"session.updated","sessionId":"sess_main","payload":'
            '{"taskKind":"subagent","taskId":"agent_1","toolCallId":"dispatch-1",'
            '"childSessionId":"sess_subagent_agent_1","status":"running"}}'
        )
    )
    assert '"subtype":"task_started"' in start
    assert '"parent_tool_use_id":"dispatch-1"' in start
    assert "Child progress" in start
    translate(
        '{"type":"session.updated","sessionId":"sess_main","payload":'
        '{"taskKind":"subagent","taskId":"agent_2","toolCallId":"dispatch-2",'
        '"childSessionId":"sess_subagent_agent_2","status":"running"}}'
    )
    assert (
        translate(
            '{"type":"turn.failed","sessionId":"sess_subagent_agent_2",'
            '"payload":{"error":{"message":"child failure"}}}'
        )
        == []
    )
    translate(
        '{"type":"turn.completed","sessionId":"sess_subagent_agent_1","payload":{"response":"Full report"}}'
    )
    for task_id, status, report in (("1", "completed", "Full report"), ("2", "failed", "child failure")):
        line = (
            '{"type":"session.updated","sessionId":"sess_main","payload":'
            f'{{"taskKind":"subagent","taskId":"agent_{task_id}","toolCallId":"dispatch-{task_id}",'
            f'"childSessionId":"sess_subagent_agent_{task_id}","status":"{status}"}}}}'
        )
        done = "\n".join(translate(line))
        assert f'"tool_use_id":"dispatch-{task_id}"' in done
        assert f'"status":"{status}"' in done
        assert f'"summary":"{report}"' in done
    root = "\n".join(translate('{"type":"result","sessionId":"sess_main","response":"Main report"}'))
    assert '"result":"Main report"' in root
    assert "parent_tool_use_id" not in root

    translate = new_agent_cli_translator("zcode")
    lines = translate(
        '{"type":"turn.failed","sessionId":"sess_1","payload":'
        '{"error":{"message":"overloaded","attribution":{"statusCode":529}}}}'
    )
    assert '"result":"overloaded"' in lines[-1]
    assert '"is_error":true' in lines[-1]
    empty = new_agent_cli_translator("zcode")('{"type":"turn.failed","payload":{"error":{}}}')
    assert "ZCode 本轮执行失败" in empty[-1]
    assert translate("not json") == []


def test_open_code_variant_follows_binary_version() -> None:
    for version, effort, model, variant in (
        ("1.19.6", "high", "agentflow/fixture-model", True),
        ("opencode v2.4.4", "high", "agentflow/fixture-model#high", False),
        ("no version", "high", "agentflow/fixture-model", True),
        ("opencode v2.4.4", "", "agentflow/fixture-model", False),
    ):
        base = [
            "opencode",
            "run",
            "--format",
            "json",
            "--thinking",
            "-m",
            "agentflow/fixture-model",
            "-s",
            "ses_fixture",
        ]
        if effort != "":
            base += ["--variant", effort]
        base += ["--file", "file.png", "--", "--variant"]
        command = CommandSpec(
            argv=base,
            provider="opencode",
            agent_cli=AgentCLIOptions(model="fixture-model", effort=effort),
            environment={},
        )
        prepared = prepare_open_code_command(
            command, lambda version=version: cli_version_from_output("opencode", version)
        )
        want = [
            "opencode",
            "run",
            "--format",
            "json",
            "--thinking",
            "-m",
            model,
            "-s",
            "ses_fixture",
        ]
        if variant:
            want += ["--variant", effort]
        want += ["--file", "file.png", "--", "--variant"]
        assert prepared.argv == want


def test_open_code_v2_conversation_keeps_approval() -> None:
    for version in ("1.19.6", "2.4.4"):
        original = CommandSpec(
            argv=["opencode", "run", "--format", "json", "--thinking", "-m", "agentflow/fixture", "-s", "sed"],
            provider="opencode",
            agent_cli=AgentCLIOptions(model="fixture", effort=""),
            environment={OPEN_CODE_APPROVAL_VERSION_ENV: "1"},
        )
        prepared = prepare_open_code_command(original, lambda version=version: version)
        if version == "2.4.4":
            assert "--standalone" in prepared.argv
            assert prepared.environment[OPEN_CODE_APPROVAL_VERSION_ENV] == "2"
        else:
            assert prepared.argv == original.argv
            assert prepared.environment[OPEN_CODE_APPROVAL_VERSION_ENV] == "1"


def test_cursor_model_table_and_id() -> None:
    models = cursor_models()
    cursor_levels = domain_user.ExecutorEffortLevels["cursor"]
    ids: set[str] = set()
    raws: set[str] = set()
    for model in models:
        assert model.id not in ids and model.name != ""
        ids.add(model.id)
        for effort, raw in model.variants.items():
            assert effort == "" or effort in cursor_levels
            assert raw not in raws
            raws.add(raw)
        assert model.default in model.variants
    cases = [
        ("cursor-grok-4.6", "", "cursor-grok-4.6-high"),
        ("cursor-grok-4.6", "low", "cursor-grok-4.6-low"),
        ("gpt-5.5", "xhigh", "gpt-5.5-extra-high"),
        ("gpt-5.3-codex", "medium", "gpt-5.3-codex"),
        ("gpt-5.6-sol-fast", "none", "gpt-5.6-sol-none-fast"),
        ("claude-4.6-opus-thinking", "max", "claude-4.6-opus-max-thinking"),
        ("claude-opus-5-5", "", "claude-opus-5-5-medium"),
        ("kimi-k3", "medium", "kimi-k3-high"),
        ("glm-5.2", "none", "glm-5.2-high"),
        ("gemini-4-argon", "max", "gemini-4-argon-high"),
        ("composer-2.5", "high", "composer-2.5"),
        ("auto", "", "auto"),
        ("gemini-4-neon", "", "gemini-4-neon-medium"),
        ("gemini-4-neon", "xhigh", "gemini-4-neon-xhigh"),
        ("gemini-4-carbon", "", "gemini-4-carbon-medium"),
        ("gemini-4-carbon", "high", "gemini-4-carbon-high"),
        ("gemini-4-hydrogen", "xhigh", "gemini-4-hydrogen-xhigh"),
        ("gemini-4-hydrogen", "max", "gemini-4-hydrogen-xhigh"),
        ("claude-opus-5-high", "low", "claude-opus-5-high"),
        ("grok-5-code", "high", "grok-5-code"),
        ("some-new-model", "", "some-new-model"),
    ]
    for model_id, effort, want in cases:
        assert cursor_model_id(model_id, effort, None) == want
    assert cursor_model_efforts("kimi-k3", None) == ["low", "high", "max"]
    assert cursor_model_efforts("gemini-4-neon", None) == ["low", "medium", "high", "xhigh"]
    assert cursor_model_efforts("composer-2.5", None) is None
    assert cursor_model_efforts("grok-5-code", None) is None
    family, ok = cursor_model_family("gpt-5.6-terra-xhigh-fast")
    assert ok and family.id == "gpt-5.6-terra-fast"
    command = CommandSpec(
        argv=["cursor-agent", "-p", "p", "--model", "claude-opus-4-8-thinking-xhigh"],
        provider="cursor",
        agent_cli=AgentCLIOptions(model="claude-opus-4-8-thinking", effort="xhigh"),
    )
    assert command.argv[command.argv.index("--model") + 1] == "claude-opus-4-8-thinking-xhigh"


def test_fold_cursor_cli_models() -> None:
    got = fold_cursor_cli_models(
        [
            CLIModel(id="gemini-4-carbon-high", name="Gemini 4 Carbon High"),
            CLIModel(id="gemini-4-carbon-low", name="Gemini 4 Carbon Low"),
            CLIModel(id="gemini-4-carbon-medium", name="Gemini 4 Carbon Medium"),
            CLIModel(id="gemini-4-hydrogen-xhigh", name="Gemini 4 Hydrogen Extra High"),
            CLIModel(id="widget-extra-high", name="Widget Extra High"),
            CLIModel(id="widget-low", name="Widget Low"),
            CLIModel(id="widget", name="Widget"),
            CLIModel(id="widget-low-fast", name="Widget Low Fast"),
            CLIModel(id="widget-high-fast", name="Widget High Fast"),
            CLIModel(id="plain-model", name="Plain Model"),
            CLIModel(id="solo-ultra", name="Solo Ultra"),
            CLIModel(id="nova-medium", name="Nova Medium (NO ZDR)"),
            CLIModel(id="nova-high", name="Nova High (NO ZDR)"),
        ]
    )
    want = [
        CLIModel(id="gemini-4-carbon", name="Gemini 4 Carbon"),
        CLIModel(id="gemini-4-hydrogen", name="Gemini 4 Hydrogen"),
        CLIModel(
            id="widget",
            name="Widget",
            default_effort="medium",
            efforts={"low": "widget-low", "medium": "widget", "xhigh": "widget-extra-high"},
        ),
        CLIModel(
            id="widget-fast",
            name="Widget Fast",
            default_effort="high",
            efforts={"low": "widget-low-fast", "high": "widget-high-fast"},
        ),
        CLIModel(id="plain-model", name="Plain Model"),
        CLIModel(
            id="solo",
            name="Solo",
            default_effort="ultra",
            efforts={"ultra": "solo-ultra"},
        ),
        CLIModel(
            id="nova",
            name="Nova (NO ZDR)",
            default_effort="medium",
            efforts={"medium": "nova-medium", "high": "nova-high"},
        ),
    ]
    assert got == want
    for model_id, effort, want_id in (
        ("widget", "xhigh", "widget-extra-high"),
        ("widget", "", "widget"),
        ("widget-fast", "high", "widget-high-fast"),
        ("solo", "", "solo-ultra"),
        ("nova", "max", "nova-high"),
    ):
        assert cursor_model_id(model_id, effort, want) == want_id
        assert cursor_model_id(model_id, effort, None) == model_id
    assert cursor_model_efforts("widget", want) == ["low", "medium", "xhigh"]
    assert cursor_model_efforts("solo", want) == ["ultra"]
    other = [CLIModel(id="widget", efforts={"high": "widget-high"}, default_effort="high")]
    assert cursor_model_id("widget", "xhigh", other) == "widget-high"
    assert cursor_model_efforts("widget", None) is None


def test_strip_cursor_effort_name_and_internal_helpers() -> None:
    cases = {
        "Gemini 4 Carbon Medium": "Gemini 4 Carbon",
        "Medium Model Medium (NO ZDR)": "Medium Model (NO ZDR)",
        "Widget Extra High Fast": "Widget Fast",
        "Widget High Fast (NO ZDR)": "Widget Fast (NO ZDR)",
        "Claude Fable 5.1 Max (NO ZDR)": "Claude Fable 5.1 (NO ZDR)",
        "Nova Low (preview) (NO ZDR)": "Nova (preview) (NO ZDR)",
        "Plain (NO ZDR)": "Plain (NO ZDR)",
    }
    for name, want in cases.items():
        assert strip_cursor_effort_name(name) == want

    present, groups, tail = scan_cursor_cli_models(
        [
            CLIModel(id="gemini-4-carbon-high"),
            CLIModel(id=" "),
            CLIModel(id="widget-low", name="Widget Low"),
            CLIModel(id="widget-medium", name="Widget Medium"),
            CLIModel(id="widget-low", name="Widget Low Duplicate"),
            CLIModel(id="plain", name=" Plain "),
            CLIModel(id="plain", name="Plain Again"),
        ]
    )
    assert present == {"gemini-4-carbon": True} and len(present) == 1
    group = groups["widget"]
    assert groups.keys() == {"widget"}
    assert group.name == "Widget"
    assert group.variants == {"low": "widget-low", "medium": "widget-medium"}
    assert len(tail) == 2
    assert tail[0].family is True and tail[0].id == "widget"
    assert tail[1].id == "plain" and tail[1].plain.name == "Plain"

    groups = {
        "widget": SimpleNamespace(name="Widget Stripped", variants={"low": "widget-low"}),
        "gadget": SimpleNamespace(name="Gadget", variants={"medium": "gadget-medium"}),
    }
    tail = [
        SimpleNamespace(family=True, id="widget", plain=None),
        SimpleNamespace(family=False, id="widget", plain=CLIModel(id="widget", name="Widget")),
        SimpleNamespace(family=True, id="gadget", plain=None),
        SimpleNamespace(family=False, id="gadget", plain=CLIModel(id="gadget", name="Gadget Plain")),
        SimpleNamespace(family=False, id="other", plain=CLIModel(id="other")),
    ]
    got = merge_plain_cursor_families(tail, groups)
    assert got == [tail[0], tail[2], tail[4]]
    assert groups["widget"].name == "Widget" and groups["widget"].variants["medium"] == "widget"
    assert groups["gadget"].name == "Gadget" and groups["gadget"].variants["medium"] == "gadget-medium"
    row = cursor_family_row("solo", groups["widget"])
    assert row.efforts == {"low": "widget-low", "medium": "widget"}
    row.efforts["low"] = "changed"
    assert groups["widget"].variants["low"] == "widget-low"


def test_agy_models() -> None:
    assert split_agy_model_effort("gemini-3.8-flash-medium") == ("gemini-3.8-flash", "medium")
    assert agy_model_efforts("gemini-3.8-flash") == ["low", "medium", "high"]
    assert agy_model_efforts("gateway-model") is None
    assert agy_account_model_efforts("claude-opus-5-5") == ["low", "medium", "high", "max"]
    models = [
        CLIModel(id="gemini-3.8-flash-medium", name="Gemini 3.8 Flash (medium)"),
        CLIModel(id="gemini-3.8-flash-high", name="Gemini 3.8 Flash (high)"),
    ]
    folded = fold_agy_account_models(models)
    assert len(folded) == 1
    assert folded[0].id == "gemini-3.8-flash-medium"
    assert folded[0].name == "Gemini 3.8 Flash"
    assert folded[0].default_effort == "medium"
    assert folded[0].efforts["high"] == "gemini-3.8-flash-high"


def test_cursor_subagent_observer(tmp_path: Path) -> None:
    home = tmp_path
    parent = "10000000-0000-4000-8000-000000000001"
    child = "10000000-0000-4000-8000-000000000002"
    directory = home / ".cursor" / "projects" / "workspace" / "agent-transcripts" / parent / "subagents"
    directory.mkdir(parents=True)
    frames: list[str] = []
    observer = CursorSubagentObserver(home=str(home), publish=lambda line: frames.append(cursor_subagent_frame(line)))
    forwarded = []

    def native() -> None:
        forwarded.append(1)

    observer.forward(
        '{"type":"tool_call","subtype":"started","call_id":"task-1","session_id":"'
        + parent
        + '","tool_call":{"startedAtMs":"1","taskToolCall":{"args":'
        '{"prompt":"Inspect sample.txt","agentId":"requested-id"}}}}',
        native,
    )

    def append_rows(name: str, rows: str) -> None:
        with open(directory / (name + ".jsonl"), "a", encoding="utf-8") as handle:
            handle.write(rows)

    append_rows(
        "10000000-0000-4000-8000-000000000003",
        '{"role":"user","message":{"content":[{"type":"text","text":"<user_query>Another dispatch</user_query>"}]}}\n',
    )
    append_rows(
        child,
        '{"role":"user","message":{"content":[{"type":"text","text":'
        '"<timestamp>today</timestamp>\\n<user_query>\\nInspect sample.txt\\n</user_query>"}]}}\n'
        '{"role":"assistant","message":{"content":[{"type":"tool_use","name":"Read",'
        '"input":{"path":"sample.txt"}}]}}\n',
    )
    observer._collect_locked()
    assert forwarded == [1]
    assert len(frames) == 1
    assert '"parent_tool_use_id":"task-1"' in frames[0]
    assert '"name":"Read"' in frames[0]
    observer._collect_locked()
    assert len(frames) == 1
    append_rows(
        child,
        '{"role":"assistant","message":{"content":[{"type":"text","text":"Verified report"}]}}\n'
        '{"type":"turn_ended","status":"success"}\n',
    )
    observer._collect_locked()
    assert len(frames) == 4
    assert '"text":"Verified report"' in frames[2]
    assert f'"task_id":"{child}"' in frames[3]
    assert "parent_tool_use_id" not in frames[3]


def test_antigravity_subagent_observer_reads_each_child_outcome(tmp_path: Path) -> None:
    home = tmp_path
    parent = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    alpha = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    bravo = "cccccccc-cccc-cccc-cccc-cccccccccccc"

    def write(rel: str, contents: str) -> None:
        path = home / ".gemini" / "antigravity-cli" / "brain" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents + "\n", encoding="utf-8")

    def trace(child: str) -> str:
        return f"{child}/.system_generated/logs/transcript.jsonl"

    write(trace(alpha), '{"type":"PLANNER_RESPONSE","status":"DONE","tool_calls":[{"name":"read_file","args":{"path":"sample.txt"}}]}')
    write(trace(bravo), '{"type":"PLANNER_RESPONSE","status":"ACTIVE","content":"Working"}')
    observer = AntigravitySubagentObserver(home=str(home))
    observer.observe(
        '{"event":"step_update","step_update":{"step_type":"subagent","conversation_id":"'
        + parent
        + '","subagent_info":{"subagents":[{"conversation_id":"'
        + alpha
        + '"},{"conversation_id":"'
        + bravo
        + '"},{"conversation_id":"../../other"}]}}}'
    )
    report = '{"event":"step_update","step_update":{"step_type":"system_message"}}'
    intermediate = "\n".join(observer.observe(report))
    # conversation_child_activity embeds a compact frame JSON.
    assert '"name":"read_file"' in intermediate
    assert '"text":"Working"' in intermediate
    assert "hhcortex_subagent_outcome" not in intermediate
    assert len(observer.children) == 2

    summary = "Working " + "result " * 55000

    def check(frames: list[str], task_id: str, status: str, wanted_summary: str) -> None:
        for line in frames:
            frame = json.loads(line)
            if frame.get("event") == "hhcortex_subagent_outcome":
                assert frame["task_id"] == task_id
                assert frame["status"] == status
                assert frame["summary"] == wanted_summary
                return
        raise AssertionError("no terminal outcome")

    write(trace(bravo), json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": summary}))
    check(observer.observe(report), bravo, "completed", summary)
    write(
        f"{parent}/.system_generated/subagents/{alpha}.json",
        '{"conversationId":"' + alpha + '","state":"SUBAGENT_STATE_KILLED"}',
    )
    check(observer.observe('{"event":"result"}'), alpha, "stopped", "")
    assert observer.collect() == []