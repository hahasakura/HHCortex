"""ZCode command, credential, cleanup, bind composition, and sample stream tests.

Four cases are
already covered by tests/test_runtime_agentcli_core.py and are recorded as
overlaps in the migration gap notes: ZCode credential protocols, ZCode MCP
config, concurrent child session routing, and translator failure details. The
cleanup-script execution case requires POSIX /bin/sh and is skipped on win32.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.runtime.agent_cli import (
    AgentCLIOptions,
    apply_agent_cli_credential,
    host_agent_cli_home,
    write_agent_cli_mcp_config,
)
from hhcortex.runtime.agent_cli_stream import new_agent_cli_translator
from hhcortex.runtime.agent_cli_zcode import (
    ZCODE_CHAT_DISALLOWED_TOOLS,
    ZCODE_CLEANUP_SCRIPT,
    ZCODE_CONFIG_PATH,
    ZCODE_DEFAULT_BASE_URL,
    ZCODE_PERSONAL_FILE_ENV,
    ZCODE_SOP_DISALLOWED_TOOLS,
)
from hhcortex.runtime.command_binding import (
    bind_agent_cli_command,
    bind_command,
)
from hhcortex.runtime.core import ProviderCredential, RunCredentials
from hhcortex.runtime.mcp_call import (
    ISOLATED_MCP_CALL_PREAMBLE,
    LOCAL_MCP_CALL_PREAMBLE,
    bind_mcp_call_argv,
)
from hhcortex.runtime.provider_agentcli import (
    AgentCLICommandOptions,
    agent_cli_command,
)

WIN32 = sys.platform == "win32"
TESTDATA = Path(__file__).resolve().parents[1] / "internal" / "runtime" / "testdata"


def _zcode_key_files(home: Path) -> list[Path]:
    return list((home / ".zcode" / "v2").glob("provider_config.*.json"))


def _portable_path(value: str) -> str:
    return value.replace("\\", "/")


def test_zcode_command() -> None:
    sop = agent_cli_command(
        "zcode",
        AgentCLICommandOptions(
            prompt="do it", system_prompt="SYS", model="glm-5.3"
        ),
    ).argv
    assert sop[0] == "zcode" and sop[1] == "--prompt"
    assert "SYS" in sop[2] and sop[2].endswith("do it")
    for arg in (
        "--output-format",
        "stream-json",
        "--mode",
        "yolo",
        "--no-color",
        "--disallowed-tools",
        ZCODE_SOP_DISALLOWED_TOOLS,
    ):
        assert arg in sop, (arg, sop)
    assert "--resume" not in sop
    assert "--model" not in sop
    assert "Bash" not in ZCODE_SOP_DISALLOWED_TOOLS

    chat = agent_cli_command(
        "zcode",
        AgentCLICommandOptions(
            prompt="hi",
            system_prompt="SYS",
            chat=True,
            resume="sess_1",
        ),
    )
    assert chat.agent_cli.read_only
    assert chat.provider == "zcode"
    index = chat.argv.index("--disallowed-tools")
    assert chat.argv[index + 1] == ZCODE_CHAT_DISALLOWED_TOOLS
    disallowed = chat.argv[index + 1].split()
    for tool in (
        "Bash",
        "Edit",
        "Write",
        "WebFetch",
        "Agent",
        "SendMessage",
        "TaskOutput",
        "TaskStop",
        "mcp__node_repl__js",
        "AskUserQuestion",
        "EnterPlanMode",
        "ExitPlanMode",
    ):
        assert tool in disallowed, tool
    resume_index = chat.argv.index("--resume")
    assert chat.argv[resume_index + 1] == "sess_1"
    assert chat.argv[2] == "hi"

    workspace = agent_cli_command(
        "zcode",
        AgentCLICommandOptions(
            chat=True, workspace=True, prompt="edit", resume="sess_1"
        ),
    )
    assert not workspace.agent_cli.read_only
    index = workspace.argv.index("--disallowed-tools")
    assert workspace.argv[index + 1] == ZCODE_SOP_DISALLOWED_TOOLS


def test_apply_zcode_credential(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    home_root.mkdir()
    home = host_agent_cli_home(str(home_root))
    write_agent_cli_mcp_config(
        "zcode",
        home,
        {"gw": {"type": "http", "url": "http://127.0.0.1:1/mcp"}},
        {},
    )
    argv = ["zcode", "--prompt", "it's \"quoted\" $HOME"]
    bound, env = apply_agent_cli_credential(
        "zcode",
        ProviderCredential(api_key=" secret-key "),
        AgentCLIOptions(model="glm-5.3", effort="max"),
        home,
        "/w/home",
        argv,
    )
    assert bound[:4] == ["sh", "-c", ZCODE_CLEANUP_SCRIPT, "zcode"]
    assert bound[4:] == argv
    files = _zcode_key_files(home_root)
    assert len(files) == 1
    if not WIN32:
        assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert env[ZCODE_PERSONAL_FILE_ENV] == "/w/home/.zcode/v2/" + files[0].name
    assert env["ZCODE_DATA_BASE_DIR"] == "/w/home"
    assert env["USERPROFILE"] == "/w/home"
    document = json.loads(files[0].read_text(encoding="utf-8"))
    rules = document["config"]
    provider = rules["providerConfigRules"]["providerRules"][0]
    config = provider["config"]
    api = config["api"]
    assert provider["providerId"] == "agentflow"
    assert config["group"] == "standard-personal"
    assert config["access"]["apiKey"] == "secret-key"
    assert config["access"]["type"] == "api-key"
    assert api["type"] == "anthropic-messages"
    assert api["baseUrl"] == ZCODE_DEFAULT_BASE_URL
    assert config["personalModelIds"][0] == "glm-5.3"
    selection = rules["defaultModelSelection"]
    assert selection["providerId"] == "agentflow"
    assert selection["modelId"] == "glm-5.3"
    assert selection.get("options") is None
    model_rule = rules["modelConfigRules"]["providerModelRules"][0]
    configured = model_rule["config"]["optionSpecs"]["reasoningLevel"]
    assert model_rule["modelId"] == "glm-5.3"
    assert (
        configured["map"]
        == '{"output_config":{"effort":"max"},"thinking":{"type":"enabled"}}'
    )

    config_path = home_root / ZCODE_CONFIG_PATH
    cli_text = config_path.read_text(encoding="utf-8")
    assert "secret-key" not in cli_text
    cli = json.loads(cli_text)
    assert cli["features"]["mcp"] is True
    assert cli["mcp"]["servers"]["gw"] is not None
    assert cli.get("hooks") is None

    existing = (
        '{"hooks":{"events":{"SessionStart":[{"hooks":[{"type":"command",'
        '"command":"echo hi"}]}],"Stop":[{"hooks":[]}]}},"other":1}'
    )
    config_path.write_text(existing, encoding="utf-8")
    _, env2 = apply_agent_cli_credential(
        "zcode",
        ProviderCredential(api_key="k"),
        AgentCLIOptions(model="glm-5.3"),
        home,
        "/w/home",
        argv,
    )
    assert env2[ZCODE_PERSONAL_FILE_ENV] != env[ZCODE_PERSONAL_FILE_ENV]
    assert len(_zcode_key_files(home_root)) == 2
    cli = json.loads(config_path.read_text(encoding="utf-8"))
    events = cli["hooks"]["events"]
    assert len(events["SessionStart"]) == 1
    assert events.get("Stop") is not None
    assert cli["other"] == 1


@pytest.mark.skipif(WIN32, reason="POSIX shell cleanup wrapper")
def test_zcode_cleanup_script_removes_key_file(tmp_path: Path) -> None:
    import subprocess

    home_root = tmp_path / "home"
    home_root.mkdir()
    home = host_agent_cli_home(str(home_root))
    fake = tmp_path / "zcode"
    fake.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\"\n"
        "printf 'base=%s builtin=%s data=%s\\n' "
        "\"${ZCODE_BASE_URL-unset}\" "
        "\"${ZCODE_BUILTIN_PROVIDER_CONFIG_FILE-unset}\" "
        "\"$ZCODE_DATA_BASE_DIR\"\n"
        "rm -f \"$ZCODE_PERSONAL_PROVIDER_CONFIG_FILE\"\n"
        ": > \"$ZCODE_PERSONAL_PROVIDER_CONFIG_FILE\"\n"
        "exit 7\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    argv, env = apply_agent_cli_credential(
        "zcode",
        ProviderCredential(api_key="k"),
        AgentCLIOptions(model="m"),
        home,
        str(home_root),
        [str(fake), "--prompt", "it's \"q\" $HOME"],
    )
    run_env = dict(os.environ)
    run_env["ZCODE_BASE_URL"] = "https://host.example"
    run_env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = ""
    run_env.update(env)
    result = subprocess.run(
        [argv[0], *argv[1:]],
        capture_output=True,
        env=run_env,
        check=False,
    )
    assert result.returncode == 7, result.stderr
    expected = (
        "--prompt it's \"q\" $HOME\n"
        f"base=unset builtin=unset data={home_root}\n"
    )
    assert result.stdout.decode("utf-8") == expected
    assert _zcode_key_files(home_root) == []
    assert not Path(env[ZCODE_PERSONAL_FILE_ENV]).exists()


async def test_zcode_bind_command_composition(tmp_path: Path) -> None:
    cli = ["zcode", "--prompt", "p"]

    def check(argv: list[str], preamble: str) -> None:
        assert len(argv) == 4 + len(cli), argv
        assert argv[0] == "sh" and argv[1] == "-c"
        assert argv[4:] == cli
        assert argv[2].startswith(preamble), argv[2][:120]
        assert argv[2].endswith(ZCODE_CLEANUP_SCRIPT)

    for driver, preamble in (
        ("seatbelt", ISOLATED_MCP_CALL_PREAMBLE),
        ("local", LOCAL_MCP_CALL_PREAMBLE),
    ):
        workspace = tmp_path / driver
        workspace.mkdir()
        sandbox = SimpleNamespace(
            workspace=str(workspace),
            driver=lambda driver=driver: driver,
            environment={},
        )
        command = agent_cli_command(
            "zcode", AgentCLICommandOptions(model="m", prompt="p")
        )
        command.credential_bindings = ["agent-cli", "git", "mcp"]
        command.private_home = True
        command.private_home_key = "zcode-a"
        bound = await bind_command(
            None,
            sandbox,
            str(workspace),
            command,
            RunCredentials(
                agent_cli={"zcode": ProviderCredential(api_key="k")}
            ),
        )
        assert len(bound.argv) >= 4
        assert bound.argv[0] == "sh"
        assert bound.argv[2].startswith(preamble)
        assert bound.argv[2].endswith(ZCODE_CLEANUP_SCRIPT)
        assert bound.argv[4] == "zcode"
        home = os.path.join(
            str(workspace), ".agentflow", "private-home", "zcode-a"
        )
        portable_home = _portable_path(home)
        assert bound.environment[ZCODE_PERSONAL_FILE_ENV].startswith(
            portable_home + "/.zcode/v2/"
        )
        assert bound.environment["HOME"] == home
        assert (
            _portable_path(bound.environment["ZCODE_DATA_BASE_DIR"])
            == portable_home
        )
        assert bound.environment["ZCODE_API_KEY"] == ""
        assert bound.environment["ZCODE_BASE_URL"] == ""
        assert bound.environment["ZCODE_STORAGE_DIR"] == ""

        runner_argv, runner_env = bind_agent_cli_command(
            sandbox,
            str(workspace),
            command,
            ProviderCredential(api_key="k"),
            list(cli),
        )
        assert runner_env["ZCODE_API_KEY"] == ""
        assert runner_env["HOME"] == home
        assert _portable_path(runner_env["USERPROFILE"]) == portable_home
        assert runner_env[ZCODE_PERSONAL_FILE_ENV] != ""
        check(bind_mcp_call_argv(sandbox, runner_argv), preamble)

    workspace = tmp_path / "docker"
    workspace.mkdir()
    sandbox = SimpleNamespace(
        workspace=str(workspace),
        driver=lambda: "docker",
        environment={},
    )
    command = agent_cli_command(
        "zcode", AgentCLICommandOptions(model="m", prompt="p")
    )
    command.private_home = True
    command.private_home_key = "zcode-a"
    argv, env = bind_agent_cli_command(
        sandbox,
        str(workspace),
        command,
        ProviderCredential(api_key="k"),
        list(cli),
    )
    got = bind_mcp_call_argv(sandbox, argv)
    assert got == argv
    assert got[2] == ZCODE_CLEANUP_SCRIPT
    assert env[ZCODE_PERSONAL_FILE_ENV].startswith(
        "/workspace/.agentflow/private-home/zcode-a/.zcode/v2/provider_config."
    )
    expected_home = (
        workspace / ".agentflow" / "private-home" / "zcode-a"
    )
    assert len(_zcode_key_files(expected_home)) == 1


def _replay_zcode(name: str) -> list[dict[str, Any]]:
    translate = new_agent_cli_translator("zcode")
    events: list[dict[str, Any]] = []
    for line in (TESTDATA / name).read_text(encoding="utf-8").splitlines():
        for output in translate(line):
            events.append(json.loads(output))
    return events


def test_zcode_translator_success_sample() -> None:
    events = _replay_zcode("zcode-0.17.1-stream-sample.ndjson")
    thinking = ""
    text = ""
    tool_input = ""
    tool_result = ""
    tool_error: Any = None
    deltas = ""
    tool_calls = 0
    for event in events:
        assert event.get("session_id") == (
            "sess_27fb868f-6a9f-4930-948e-eaf76f370523"
        )
        kind = event.get("type")
        if kind == "stream_event":
            delta = event.get("event", {}).get("delta")
            if isinstance(delta, dict):
                part = delta.get("text", "")
                if part == "":
                    part = delta.get("thinking", "")
                deltas += part
        elif kind == "assistant":
            blocks = event["message"]["content"]
            block = blocks[0]
            block_type = block["type"]
            if block_type == "thinking":
                thinking = block["thinking"]
            elif block_type == "text":
                text = block["text"]
            elif block_type == "tool_use":
                tool_calls += 1
                data = json.dumps(
                    block["input"],
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
                tool_input = block["id"] + " " + block["name"] + " " + data
        elif kind == "user":
            block = event["message"]["content"][0]
            tool_result = block["tool_use_id"] + " " + block["content"]
            tool_error = block["is_error"]
    assert events[0]["type"] == "system"
    assert events[0]["subtype"] == "init"
    assert thinking == "plan: write file"
    assert text == "done"
    assert deltas == "plan: write filedone"
    assert tool_input == 'call_1 Write {"content":"hi\\n","file_path":"hello.txt"}'
    assert tool_result.startswith("call_1 File created successfully")
    assert tool_error is False
    last = events[-1]
    usage = last["usage"]
    assert last["type"] == "result"
    assert last["is_error"] is False
    assert last["result"] == "done"
    assert usage["input_tokens"] == 200
    assert usage["output_tokens"] == 20
    assert usage["cache_read_input_tokens"] == 0
    assert tool_calls == 1


def test_zcode_translator_unauthorized_sample() -> None:
    events = _replay_zcode("zcode-0.17.1-stream-401-sample.ndjson")
    last = events[-1]
    assert last["type"] == "result"
    assert last["is_error"] is True
    assert last["result"] == "Invalid API key (HTTP 401)"
    assert len(events) == 2
    assert events[0]["subtype"] == "init"