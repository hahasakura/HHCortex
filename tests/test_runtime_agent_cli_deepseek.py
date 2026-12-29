"""DeepSeek Harness (dsh) CLI policy, prompt, and credential tests.

On Windows the oversized-prompt process case uses a Python stdin sink instead of a POSIX ``sh`` fake CLI; the generated command, stdin content and interaction flag keep the same assertions.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hhcortex.runtime.agent_cli import (
    AGENT_CLI_KEY_ENV,
    AGENT_CLI_PROTOCOL_CHAT,
    AGENT_CLI_PROTOCOL_MESSAGES,
    AGENT_CLI_PROTOCOL_RESPONSES,
    DSH_PROJECT_CREDENTIAL_MODULE_URL,
    DSH_REASONING_MODULE_URL,
    DSH_SUBAGENT_TOOL_POLICY_URL,
    AgentCLIOptions,
    agent_cli_pi_api,
    apply_agent_cli_credential,
    host_agent_cli_home,
)
from hhcortex.runtime.conversation_process import conversation_command_for
from hhcortex.runtime.core import ProviderCredential, RunCredentials
from hhcortex.runtime.project_credentials import DSH_PROJECT_CREDENTIAL_KEYS_ENV
from hhcortex.runtime.provider import MAX_ARGV_PROMPT_BYTES
from hhcortex.runtime.provider_agentcli import (
    AgentCLICommandOptions,
    agent_cli_command,
)
from hhcortex.runtime.sandbox_local import execute_local_command

NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node unavailable")
def test_deepseek_subagent_tool_policy_uses_executing_agent() -> None:
    script = """
import assert from 'node:assert/strict';
const {apply} = await import(process.argv[1]);
const reserved = [
  'mcp__agentflow_session__submit_assistant_reply',
  'mcp__agentflow_session__workbench_workspace_open',
  'mcp__agentflow_session__workbench_platform_mode',
];
let guard;
apply({tools: {guard: (check) => { guard = check; }}}, {subagentBlockedTools: reserved});
const root = {session: {header: {id: 'main'}}};
const child = {session: {header: {origin: 'subagent', id: 'child'}}};
const resumed = {session: {header: {delegationDepth: 1, id: 'resumed'}}};
for (const name of reserved) {
  assert.match(guard({name, agent: child}), /Only Main Bot/);
  assert.match(guard({name, agent: resumed}), /Only Main Bot/);
  assert.match(guard({name}), /Only Main Bot/);
  assert.equal(guard({name, agent: root}), undefined);
}
assert.equal(guard({name: 'mcp__agentflow_session__workbench_publish_artifact', agent: child}), undefined);
"""
    result = subprocess.run(
        [
            NODE or "node",
            "--input-type=module",
            "-e",
            script,
            DSH_SUBAGENT_TOOL_POLICY_URL,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def test_deepseek_oversized_prompt_reaches_cli_on_stdin(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "workspace"
    directory.mkdir()
    binary = directory / "dsh"
    system = "Follow the project instructions."
    prompt = "长对话" * 24_000 + "\nend"
    cases = [
        (
            "fresh",
            "",
            "<system_instructions>\n"
            + system
            + "\n</system_instructions>\n\n"
            + prompt,
        ),
        ("resume", "native-session", prompt),
    ]
    for name, resume, wanted in cases:
        command = agent_cli_command(
            "dsh",
            AgentCLICommandOptions(
                binary=str(binary),
                chat=True,
                resume=resume,
                system_prompt=system,
                prompt=prompt,
            ),
        )
        assert command.argv[0] == str(binary)
        assert command.stdin is not None, name
        received = await command.stdin.read()
        if isinstance(received, str):
            received = received.encode("utf-8")
        assert received == wanted.encode("utf-8"), (name, len(received), len(wanted))
        assert conversation_command_for(command, RunCredentials()).interactive

        fresh_command = agent_cli_command(
            "dsh",
            AgentCLICommandOptions(
                binary=str(binary),
                chat=True,
                resume=resume,
                system_prompt=system,
                prompt=prompt,
            ),
        )
        if sys.platform == "win32":
            target = Path(str(binary) + ".stdin")
            sink = (
                "import pathlib, sys; "
                "pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
            )
            fresh_command.argv = [sys.executable, "-c", sink, str(target)]
        else:
            binary.write_text(
                "#!/bin/sh\nexec cat > \"$0.stdin\"\n", encoding="utf-8"
            )
            binary.chmod(0o700)
            target = Path(str(binary) + ".stdin")
        _out, err = await execute_local_command(
            None, str(directory), fresh_command, RunCredentials(), None
        )
        assert err is None, (name, err)
        assert target.read_bytes() == wanted.encode("utf-8"), name


def test_deepseek_short_prompt_uses_positional_argument() -> None:
    prompt = "x" * MAX_ARGV_PROMPT_BYTES
    command = agent_cli_command(
        "dsh", AgentCLICommandOptions(chat=True, prompt=prompt)
    )
    assert command.stdin is None
    assert command.argv[-1] == prompt


def test_agent_cli_pi_api() -> None:
    expected = {
        AGENT_CLI_PROTOCOL_CHAT: "openai-completions",
        AGENT_CLI_PROTOCOL_RESPONSES: "openai-responses",
        AGENT_CLI_PROTOCOL_MESSAGES: "anthropic-messages",
        "unknown": "",
    }
    for protocol, wanted in expected.items():
        assert agent_cli_pi_api(protocol) == wanted


def test_apply_deepseek_credential_custom_base_url(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    (home_root / ".dsh").mkdir(parents=True)
    (home_root / ".dsh" / "agentflow-mcp.json").write_text("[]", encoding="utf-8")
    argv, env = apply_agent_cli_credential(
        "dsh",
        ProviderCredential(
            api_key="k",
            base_url="https://gw.example/",
            protocol=AGENT_CLI_PROTOCOL_MESSAGES,
        ),
        AgentCLIOptions(model="m"),
        host_agent_cli_home(str(home_root)),
        "/h",
        ["dsh", "--profile", "headless", "--json", "x"],
    )
    assert argv == [
        "dsh",
        "--profile",
        "headless",
        "--patch",
        "/h/.dsh/agentflow-model.json",
        "--patch",
        "/h/.dsh/agentflow-mcp.json",
        "--json",
        "x",
    ]
    assert env.get(DSH_PROJECT_CREDENTIAL_KEYS_ENV) == ""
    assert env[AGENT_CLI_KEY_ENV] == "k"
    assert env["DSH_HOME"] == "/h/.dsh"
    assert env.get("DEEPSEEK_API_KEY", "") == ""
    patch = json.loads(
        (home_root / ".dsh" / "agentflow-model.json").read_text(encoding="utf-8")
    )
    assert len(patch) == 3
    inserts = patch[0]["insert"]
    assert len(inserts) == 2
    assert inserts[0] == {
        "id": "hhcortex-reasoning-stream",
        "name": DSH_REASONING_MODULE_URL,
    }
    assert inserts[1] == {
        "id": "hhcortex-project-credentials",
        "name": DSH_PROJECT_CREDENTIAL_MODULE_URL,
    }
    assert patch[1]["id"] == "llm-pi-ai"
    provider = patch[1]["config"]["providers"]["agentflow"]
    assert provider["api"] == "anthropic-messages"
    assert provider["baseURL"] == "https://gw.example"
    assert patch[2]["id"] == "agent-default-model"
    assert patch[2]["config"]["provider"] == "agentflow"
    assert patch[2]["config"]["model"] == "m"


def test_apply_deepseek_credential_default_model(tmp_path: Path) -> None:
    cases = [
        ("official", "default", "", "", "", ""),
        ("official with provider prefix", " dsh:default ", "", "", "", ""),
        ("official with reasoning override", "default", "", "max", "", "max"),
        ("official resume", "default", "", "", "native-session", "high"),
        ("custom gateway", "default", "https://gw.example/v1", "", "", ""),
        (
            "custom gateway with provider prefix",
            "dsh:default",
            "https://gw.example/v1",
            "",
            "",
            "",
        ),
    ]
    for name, model, base_url, effort, resume, want_effort in cases:
        home_root = tmp_path / name.replace(" ", "-")
        home_root.mkdir()
        command = agent_cli_command(
            "dsh",
            AgentCLICommandOptions(
                model=model,
                effort=effort,
                resume=resume,
                prompt="fixture",
            ),
        )
        path = home_root / ".dsh" / "agentflow-model.json"
        if base_url != "":
            with pytest.raises(ValueError, match="需要指定模型"):
                apply_agent_cli_credential(
                    "dsh",
                    ProviderCredential(api_key="fixture", base_url=base_url),
                    command.agent_cli,
                    host_agent_cli_home(str(home_root)),
                    str(home_root),
                    command.argv,
                )
            assert not path.exists(), name
            continue
        _, env = apply_agent_cli_credential(
            "dsh",
            ProviderCredential(api_key="fixture", base_url=base_url),
            command.agent_cli,
            host_agent_cli_home(str(home_root)),
            str(home_root),
            command.argv,
        )
        assert env["DEEPSEEK_API_KEY"] == "fixture"
        patch = json.loads(path.read_text(encoding="utf-8"))
        selection = None
        for module in patch:
            if module.get("id") == "agent-default-model":
                selection = module.get("config")
        if want_effort == "":
            assert selection is None, (name, selection)
            continue
        assert selection is not None, name
        assert selection.get("provider") == "deepseek-official"
        assert selection.get("model") == "deepseek-flash"
        assert selection.get("reasoningEffort") == want_effort


def test_apply_deepseek_credential_rejects_short_argv(tmp_path: Path) -> None:
    with pytest.raises(
        ValueError, match="invalid DeepSeek Harness invocation"
    ):
        apply_agent_cli_credential(
            "dsh",
            ProviderCredential(api_key="k"),
            AgentCLIOptions(model="m"),
            host_agent_cli_home(str(tmp_path)),
            "/h",
            ["dsh"],
        )


def test_apply_deepseek_credential_sets_turn_effort(tmp_path: Path) -> None:
    cases = [
        ("", "none", "deepseek-official", "off"),
        ("", "max", "deepseek-official", "max"),
        ("", "", "deepseek-official", "high"),
        ("https://gw.example/v1", "max", "agentflow-reasoning", "max"),
        ("https://gw.example/v1", "", "agentflow", None),
    ]
    for index, (base_url, effort, provider, wanted) in enumerate(cases):
        home_root = tmp_path / f"case-{index}"
        home_root.mkdir()
        command = agent_cli_command(
            "dsh",
            AgentCLICommandOptions(
                model="deepseek-flash",
                effort=effort,
                resume="session",
                prompt="probe",
            ),
        )
        apply_agent_cli_credential(
            "dsh",
            ProviderCredential(api_key="k", base_url=base_url),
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
        selection = patch[-1]
        assert selection["id"] == "agent-default-model"
        assert selection["config"].get("provider") == provider
        assert selection["config"].get("reasoningEffort") == wanted


def test_deepseek_harness_zhipu_flash_output_limit(tmp_path: Path) -> None:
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
            AGENT_CLI_PROTOCOL_MESSAGES,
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
            AGENT_CLI_PROTOCOL_MESSAGES,
            0,
        ),
    ]
    for index, (_name, base_url, model, protocol, limit) in enumerate(cases):
        home_root = tmp_path / f"case-{index}"
        home_root.mkdir()
        apply_agent_cli_credential(
            "dsh",
            ProviderCredential(
                api_key="fixture", base_url=base_url, protocol=protocol
            ),
            AgentCLIOptions(model=model),
            host_agent_cli_home(str(home_root)),
            "/home",
            ["dsh", "--profile", "headless", "--json", "fixture"],
        )
        patch = json.loads(
            (home_root / ".dsh" / "agentflow-model.json").read_text(
                encoding="utf-8"
            )
        )
        models = None
        for module in patch:
            providers = (module.get("config") or {}).get("providers") or {}
            if "agentflow" in providers:
                models = providers["agentflow"]["models"]
                break
        assert models is not None and len(models) == 1, _name
        if limit == 0:
            assert "maxTokens" not in models[0], _name
        else:
            assert models[0].get("maxTokens") == limit, _name


def test_deepseek_harness_zhipu_flash_wire_effort(tmp_path: Path) -> None:
    endpoint = "https://open.bigmodel.cn/api/paas/v4"
    cases = [
        (endpoint, "high", True),
        (endpoint, "none", False),
        (endpoint, "", False),
        ("https://gw.example/v1", "high", False),
    ]
    for index, (base, effort, wire_effort) in enumerate(cases):
        home_root = tmp_path / f"case-{index}"
        home_root.mkdir()
        try:
            apply_agent_cli_credential(
                "dsh",
                ProviderCredential(
                    api_key="fixture",
                    base_url=base,
                    protocol=AGENT_CLI_PROTOCOL_CHAT,
                ),
                AgentCLIOptions(model="glm-5.3-flash", effort=effort),
                host_agent_cli_home(str(home_root)),
                str(home_root),
                ["dsh", "--profile", "headless", "--json", "test"],
            )
        except ValueError:
            pytest.fail(f"{base} effort {effort!r} unexpectedly failed")
        patch_text = (
            home_root / ".dsh" / "agentflow-model.json"
        ).read_text(encoding="utf-8")
        if base == endpoint and effort == "none":
            assert '"reasoningEffort":' not in patch_text
        assert (
            '"supportsReasoningEffort": true' in patch_text
        ) is wire_effort, (base, effort, patch_text)