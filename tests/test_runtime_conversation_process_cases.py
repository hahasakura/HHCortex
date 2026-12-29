"""Conversation process pool, relay, assets, and native approval tests.

Cross-platform process cases use Python child scripts instead of ``sh``.
POSIX-only fake CLI wrappers (Cursor plugin and ZCode credential cleanup) are
skipped on win32. Python has no CLI version probing in the conversation
process pool, so the two version-probe cases are documented gaps (see the
migration gap notes).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.runtime import conversation_process as cp
from hhcortex.runtime import conversation_sandbox as cs
from hhcortex.runtime.agent_cli import AGENT_CLI_KIMI
from hhcortex.runtime.agent_cli_kimi_subagents import kimi_approved_subagent
from hhcortex.runtime.agent_cli_stream import new_agent_cli_translator
from hhcortex.runtime.conversation_assets import (
    CONVERSATION_GUARD_FILES,
    ConversationStateError,
)
from hhcortex.runtime.conversation_process import (
    ConversationCommand,
    ConversationFile,
    ConversationProcessPool,
    ConversationProcessRequest,
    remap_conversation_stdin,
    replace_conversation_gateway,
    start_conversation_relay,
)
from hhcortex.runtime.conversation_sandbox import conversation_guard_mounts
from hhcortex.runtime.core import AgentCLIOptions, ProviderCredential, RunCredentials

WIN32 = sys.platform == "win32"
POSIX = pytest.mark.skipif(WIN32, reason="POSIX fake CLI wrapper")


async def _conversation_poll(
    pool: ConversationProcessPool, ctx: Any, root: str, process_id: str
) -> str:
    out: list[str] = []
    after = 0
    while True:
        result = await pool.handle(
            ctx,
            root,
            req=ConversationProcessRequest(operation="poll", id=process_id, after=after),
        )
        for event in result.events:
            out.append(event.message)
        after = result.sequence
        if result.done:
            if result.error:
                raise AssertionError(result.error)
            return "".join(out)


async def test_conversation_relay_keeps_pending_tool_call_open() -> None:
    release = asyncio.Event()
    reply = '{"jsonrpc":"2.0","id":12,"result":{"ok":true}}'

    async def forward(ctx: Any, token: str, body: bytes) -> Any:
        del ctx, token, body
        await release.wait()
        return reply

    url, stop = await start_conversation_relay(None, "test-token", forward, False)
    try:
        port = int(url.rsplit(":", 1)[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            payload = (
                b'{"jsonrpc":"2.0","id":12,"method":"tools/call",'
                b'"params":{"name":"pending-tool"}}'
            )
            request = (
                "POST /internal/agent-tools/test-token/mcp HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "Accept: application/json, text/event-stream\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode() + payload
            writer.write(request)
            await writer.drain()
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3.0)
            assert b"200 OK" in header
            assert b"Content-Type: text/event-stream" in header
            line = await asyncio.wait_for(reader.readline(), 3.0)
            assert line == b": awaiting tool result\n"
            release.set()
            rest = await asyncio.wait_for(reader.read(), 3.0)
            assert rest == ("\nevent: message\ndata: " + reply + "\n\n").encode()
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        stop()


def test_kimi_approved_subagent_streams_before_buffered_tool_result() -> None:
    request = (
        '{"method":"agentflow/nativeApproval","params":{"name":"Agent",'
        '"toolCallId":"kimi-call","input":{"subagent_type":"coder"}}}'
    )
    assert kimi_approved_subagent(request, '{"result":{"pending":true}}') == ""
    line = kimi_approved_subagent(request, '{"result":{"allow":true}}')
    translate = new_agent_cli_translator(AGENT_CLI_KIMI)
    opened = "\n".join(translate(line))
    assert '"name":"Agent"' in opened
    assert '"id":"kimi-call"' in opened
    assert translate(line) == []
    result = "\n".join(
        translate(
            '{"role":"tool","tool_call_id":"kimi-call",'
            '"content":"agent_id: child\\nstatus: completed\\n\\nDone"}'
        )
    )
    assert '"tool_use_id":"kimi-call"' in result
    assert '"status":"completed"' in result


def test_conversation_stdin_remaps_quoted_codex_workspace() -> None:
    source = '/api/state "chat"'
    root = '/runner/state "chat"\\one'
    workspace = '/runner/workspaces "project"\\two'
    payload = json.dumps(
        {"method": "thread/start", "params": {"cwd": os.path.join(source, "ws")}},
        separators=(",", ":"),
    )
    got = remap_conversation_stdin(payload + "\n", source, root, workspace, "codex")
    request = json.loads(got)
    assert request["params"]["cwd"] == workspace


@POSIX
async def test_cursor_conversation_loads_synced_role_plugin(tmp_path: Path) -> None:
    ctx = None
    root = tmp_path / "root"
    root.mkdir()
    pool = ConversationProcessPool()
    plugin = cp.AGENT_CLI_CONVERSATION_ROLE_DIRECTORIES["cursor"].split("/agents")[0]
    manifest = plugin + "/.cursor-plugin/plugin.json"
    await pool.handle(
        ctx,
        str(root),
        req=ConversationProcessRequest(
            operation="sync",
            files=[
                ConversationFile(
                    path=manifest,
                    data=b'{"name":"hhcortex-roles"}',
                    mode=0o644,
                )
            ],
        ),
    )
    binary = tmp_path / "cursor-agent"
    binary.write_text("#!/bin/sh\nprintf '[%s]' \"$@\"\n", encoding="utf-8")
    binary.chmod(0o700)
    for want in (True, False):
        if not want:
            await pool.handle(
                ctx,
                str(root),
                req=ConversationProcessRequest(operation="resetAssets"),
            )
        result = await pool.handle(
            ctx,
            str(root),
            req=ConversationProcessRequest(
                operation="start",
                command=ConversationCommand(
                    provider="cursor", argv=[str(binary), "-p", "Review."]
                ),
            ),
        )
        out = await asyncio.wait_for(
            _conversation_poll(pool, ctx, str(root), result.id), 8.0
        )
        has_plugin = (
            "[--plugin-dir][" + os.path.join(str(root), plugin) + "]" in out
        )
        assert has_plugin is want, (want, out)


async def test_conversation_process_bidirectional_and_root_fence(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    pool = ConversationProcessPool()
    script = (
        "import sys\n"
        "line = sys.stdin.readline().strip()\n"
        "print('out:' + line, flush=True)\n"
        "print('err', file=sys.stderr, flush=True)\n"
    )
    request = ConversationProcessRequest(
        operation="start",
        source_root="/api-state",
        command=ConversationCommand(
            argv=[sys.executable, "-u", "-c", script], interactive=True
        ),
    )
    result = await pool.handle(None, str(root), req=request)
    with pytest.raises(ValueError):
        await pool.handle(
            None, str(root), req=ConversationProcessRequest(operation="sync")
        )
    with pytest.raises(ValueError):
        await pool.handle(None, str(root), req=request)
    await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(
            operation="write",
            id=result.id,
            source_root="/api-state",
            data="/api-state/ws/a\n",
        ),
    )
    output = await asyncio.wait_for(
        _conversation_poll(pool, None, str(root), result.id), 10.0
    )
    normalized_output = output.replace("\\", "/")
    expected_path = os.path.join(str(root), "ws", "a").replace("\\", "/")
    assert expected_path in normalized_output
    assert "err" in output
    await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(operation="write", id=result.id, eof=True),
    )
    await pool.handle(
        None, str(root), req=ConversationProcessRequest(operation="prepare")
    )


async def test_conversation_process_eof_after_exit(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    pool = ConversationProcessPool()
    script = "print('done', flush=True)"
    start = await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(
            operation="start",
            command=ConversationCommand(
                argv=[sys.executable, "-u", "-c", script], interactive=True
            ),
        ),
    )
    output = await asyncio.wait_for(
        _conversation_poll(pool, None, str(root), start.id), 10.0
    )
    assert output.strip() == "done"
    await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(operation="write", id=start.id, eof=True),
    )


async def test_conversation_process_stops_after_terminal_result(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    pool = ConversationProcessPool()
    script = (
        "import json, time\n"
        "print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'done'}), flush=True)\n"
        "time.sleep(60)\n"
    )
    started_at = asyncio.get_running_loop().time()
    started = await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(
            operation="start",
            command=ConversationCommand(argv=[sys.executable, "-u", "-c", script]),
        ),
    )
    output = await asyncio.wait_for(
        _conversation_poll(pool, None, str(root), started.id), 8.0
    )
    assert json.loads(output.strip())["result"] == "done"
    elapsed = asyncio.get_running_loop().time() - started_at
    assert elapsed < 6.0


class ProcessSandbox:
    """Minimal native-sandbox stand-in matching conversation CLI detection."""

    def __init__(self, workspace: str) -> None:
        self._workspace = workspace

    @property
    def workspace(self) -> str:
        return self._workspace

    def driver(self) -> str:
        return "seatbelt"


async def _start_codebuddy_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> tuple[ConversationProcessPool, str, str]:
    root = tmp_path / "root"
    workspace = tmp_path / "workspace"
    install = tmp_path / "install"
    for directory in (root, workspace, install):
        directory.mkdir()
    binary = install / "codebuddy"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    script_path = install / "fake_codebuddy.py"
    script_path.write_text(script, encoding="utf-8")
    monkeypatch.setattr(cp, "conversation_binary", lambda provider: sys.executable)
    monkeypatch.setattr(cs, "_conversation_binary", lambda provider: sys.executable)
    monkeypatch.setattr(
        cp,
        "install_conversation_approval",
        lambda root, provider, command: command,
    )
    pool = ConversationProcessPool()
    spec = SimpleNamespace(profile=SimpleNamespace(driver="seatbelt"))

    async def factory(ctx: Any, root: str) -> Any:
        del ctx, root
        return ProcessSandbox(str(workspace)), None

    start = await pool.handle(
        None,
        str(root),
        workspace=str(workspace),
        sandbox=spec,
        req=ConversationProcessRequest(
            operation="start",
            command=ConversationCommand(
                provider="codebuddy",
                interactive=True,
                argv=[
                    str(binary),
                    str(script_path),
                    "-p",
                    "--input-format",
                    "stream-json",
                    "--output-format",
                    "stream-json",
                ],
            ),
        ),
        factories=[factory],
    )
    return pool, str(root), start.id


async def test_conversation_codebuddy_keeps_stdin_open_until_background_agent_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        "import sys\n"
        "prompt = sys.stdin.readline()\n"
        "if not prompt: sys.exit(1)\n"
        "print('{\"type\":\"system\",\"subtype\":\"task_started\",\"task_type\":\"Agent\",\"task_id\":\"agent-1\"}', flush=True)\n"
        "print('{\"type\":\"result\",\"result\":\"parent result\"}', flush=True)\n"
        "import time; time.sleep(3)\n"
        "probe = sys.stdin.readline()\n"
        "if not probe: sys.exit(1)\n"
        "print('stdin remained open: ' + probe.strip(), flush=True)\n"
        "print('{\"type\":\"system\",\"subtype\":\"task_notification\",\"task_id\":\"agent-1\",\"status\":\"completed\",\"summary\":\"child receipt\"}', flush=True)\n"
        "extra = sys.stdin.readline()\n"
        "if extra: sys.exit(1)\n"
        "print('stdin closed after child receipt', flush=True)\n"
    )
    pool, root, process_id = await _start_codebuddy_process(tmp_path, monkeypatch, script)
    for req in (
        ConversationProcessRequest(data='{"type":"user"}\n'),
        ConversationProcessRequest(eof=True),
        ConversationProcessRequest(data="probe\n"),
    ):
        req.operation = "write"
        req.id = process_id
        await pool.handle(None, root, req=req)
    output = await asyncio.wait_for(
        _conversation_poll(pool, None, root, process_id), 10.0
    )
    for want in (
        "parent result",
        "stdin remained open: probe",
        '"summary":"child receipt"',
        "stdin closed after child receipt",
    ):
        assert want in output, (want, output)


async def test_conversation_codebuddy_closes_input_on_early_resume_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        "import sys\n"
        "print('{\"type\":\"error\",\"error\":\"No conversation found with session ID: missing\"}', flush=True)\n"
        "extra = sys.stdin.readline()\n"
        "if extra: sys.exit(1)\n"
        "print('stdin closed after resume error', flush=True)\n"
    )
    pool, root, process_id = await _start_codebuddy_process(tmp_path, monkeypatch, script)
    output = await asyncio.wait_for(
        _conversation_poll(pool, None, root, process_id), 8.0
    )
    for req in (
        ConversationProcessRequest(data='{"type":"user"}\n'),
        ConversationProcessRequest(eof=True),
    ):
        req.operation = "write"
        req.id = process_id
        await pool.handle(None, root, req=req)
    for want in (
        "No conversation found with session ID: missing",
        "stdin closed after resume error",
    ):
        assert want in output, (want, output)


@pytest.mark.skipif(
    shutil.which("python3") is None, reason="python3 unavailable"
)
async def test_conversation_platform_refreshes_persistent_approval_extensions(
    tmp_path: Path,
) -> None:
    providers = {
        "pi": "home/.pi/agent/extensions/hhcortex-approval.ts",
        "opencode": "home/.config/opencode/plugins/hhcortex-approval.js",
        "cursor": "home/.cursor/hooks.json",
        "agy": "home/.gemini/config/hooks.json",
    }
    for provider, rel in providers.items():
        root = tmp_path / provider
        path = root / rel.replace("/", os.sep)
        path.parent.mkdir(parents=True)
        path.write_text("stale-workspace-hook", encoding="utf-8")
        pool = ConversationProcessPool()
        result = await pool.handle(
            None,
            str(root),
            req=ConversationProcessRequest(
                operation="start",
                command=ConversationCommand(
                    provider=provider,
                    argv=[sys.executable, "-c", "pass"],
                ),
            ),
        )
        await asyncio.wait_for(
            _conversation_poll(pool, None, str(root), result.id), 10.0
        )
        data = path.read_text(encoding="utf-8")
        assert data and "stale-workspace-hook" not in data, provider
        if provider == "pi":
            assert 'event.toolName==="codemode"' in data


async def test_conversation_process_cancel_unblocks_unread_input(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    pool = ConversationProcessPool()
    script = "import time; time.sleep(30)"
    result = await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(
            operation="start",
            command=ConversationCommand(
                argv=[sys.executable, "-c", script], interactive=True
            ),
        ),
    )
    input_ctx = asyncio.Event()
    task = asyncio.create_task(
        pool.handle(
            input_ctx,
            str(root),
            req=ConversationProcessRequest(
                operation="write", id=result.id, data="x" * (1 << 20)
            ),
        )
    )
    await asyncio.sleep(0.05)
    input_ctx.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3.0)
    await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(operation="stop", id=result.id),
    )
    await pool.handle(
        None, str(root), req=ConversationProcessRequest(operation="prepare")
    )


async def test_conversation_assets_reset_chmod_and_reject_symlink(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    pool = ConversationProcessPool()

    async def sync_file(path: str, data: bytes, mode: int, **kwargs: Any) -> Any:
        return await pool.handle(
            None,
            str(root),
            req=ConversationProcessRequest(
                operation="sync",
                files=[ConversationFile(path=path, data=data, mode=mode)],
                **kwargs,
            ),
        )

    rel = "home/.agents/skills/test/run.sh"
    await sync_file(rel, b"#!/bin/sh\n", 0o600)
    await sync_file(rel, b"#!/bin/sh\n", 0o700)
    mode = stat.S_IMODE((root / rel).stat().st_mode)
    if not WIN32:
        assert mode == 0o700
    native = root / "home" / "history.json"
    native.write_bytes(b"native")
    await sync_file("attachments/a/source.pdf", bytes([0, 255, 42]), 0o600)
    prepared = await pool.handle(
        None, str(root), req=ConversationProcessRequest(operation="prepare")
    )
    assert prepared.prompt_input_files is True
    source_root = tmp_path / "source"
    source_root.mkdir()
    prompt_path = root / "prompt-input" / "turn-1" / "prompt-1.md"
    await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(
            operation="sync",
            source_root=str(source_root),
            files=[
                ConversationFile(
                    path="prompt-input/turn-1/prompt-1.md",
                    rewrite=True,
                    mode=0o600,
                    data=(
                        "Read "
                        + os.path.join(str(source_root), "attachments", "source.txt")
                    ).encode(),
                )
            ],
        ),
    )
    assert prompt_path.read_text(encoding="utf-8") == (
        "Read " + os.path.join(str(root), "attachments", "source.txt")
    )
    await pool.handle(
        None, str(root), req=ConversationProcessRequest(operation="resetAssets")
    )
    assert not (root / rel).exists()
    assert not prompt_path.exists()
    assert native.read_bytes() == b"native"
    shutil.rmtree(root / "home" / ".agents", ignore_errors=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), str(root / "home" / ".agents"), target_is_directory=True)
    with pytest.raises((ValueError, ConversationStateError)):
        await sync_file(rel, b"bad", 0o700)
    assert not (outside / "skills" / "test" / "run.sh").exists()


async def test_conversation_rewrite_only_generated_inputs(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for rel in (
        "current-mcp.json",
        "home/.agents/skills/test/SKILL.md",
        "home/history.json",
    ):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("http://old", encoding="utf-8")
    replace_conversation_gateway(str(root), "http://old", "http://new")
    for rel in ("home/.agents/skills/test/SKILL.md", "home/history.json"):
        assert (root / rel).read_text(encoding="utf-8") == "http://old"
    assert (root / "current-mcp.json").read_text(encoding="utf-8") == "http://new"


def test_conversation_guard_paths_remain_platform_owned(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    args = conversation_guard_mounts(str(root))
    joined = "\n".join(args)
    for rel in CONVERSATION_GUARD_FILES:
        path = os.path.join(str(root), rel.replace("/", os.sep))
        assert path + ":" + path + ":ro" in joined, rel


async def test_conversation_kimi_fails_closed_without_hook_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    pool = ConversationProcessPool()
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(Exception) as exc_info:
        await pool.handle(
            None,
            str(root),
            req=ConversationProcessRequest(
                operation="start",
                command=ConversationCommand(provider="kimi", argv=["kimi"]),
            ),
        )
    assert "Python3" in str(exc_info.value)
    await pool.handle(
        None, str(root), req=ConversationProcessRequest(operation="prepare")
    )


async def test_conversation_slow_preparation_does_not_block_other_sessions(
    tmp_path: Path,
) -> None:
    pool = ConversationProcessPool()
    preparing = asyncio.Event()
    release = asyncio.Event()

    async def factory(ctx: Any, root: str) -> Any:
        del ctx, root
        preparing.set()
        await release.wait()
        return None, None, RuntimeError("released")

    root = tmp_path / "root"
    root.mkdir()
    start_task = asyncio.create_task(
        pool.handle(
            None,
            str(root),
            req=ConversationProcessRequest(
                operation="start",
                command=ConversationCommand(
                    argv=[sys.executable, "-c", "pass"]
                ),
            ),
            factories=[factory],
        )
    )
    await asyncio.wait_for(preparing.wait(), 2.0)
    other = tmp_path / "other"
    other.mkdir()
    result = await asyncio.wait_for(
        pool.handle(
            None,
            str(other),
            req=ConversationProcessRequest(operation="prepare"),
        ),
        2.0,
    )
    assert result.root == str(other)
    start_task.cancel()
    try:
        await asyncio.wait_for(start_task, 2.0)
    except (asyncio.CancelledError, Exception):
        pass


@POSIX
@pytest.mark.skipif(
    shutil.which("python3") is None, reason="python3 unavailable"
)
async def test_conversation_cancelled_zcode_removes_credential_without_exit_trap(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    binary = tmp_path / "fake-zcode"
    binary.write_text(
        "#!/bin/sh\nprintf 'started\\n'\nwhile :; do sleep 1; done\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    pool = ConversationProcessPool()
    result = await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(
            operation="start",
            command=ConversationCommand(
                provider="zcode",
                argv=[str(binary)],
                bindings=["agent-cli"],
                agent_cli=AgentCLIOptions(model="m"),
                credentials=RunCredentials(
                    agent_cli={
                        "zcode": ProviderCredential(api_key="zcode-cancellation-test-key")
                    }
                ),
            ),
        ),
    )
    provider_dir = root / "home" / ".zcode" / "v2"
    files = list(provider_dir.glob("provider_config.*.json"))
    assert len(files) == 1
    journal = provider_dir / "journal.db"
    journal.write_text("keep native history", encoding="utf-8")
    await pool.handle(
        None,
        str(root),
        req=ConversationProcessRequest(operation="stop", id=result.id),
    )
    assert list(provider_dir.glob("provider_config.*.json")) == []
    assert journal.read_text(encoding="utf-8") == "keep native history"


async def test_conversation_process_poll_returns_cancellation(tmp_path: Path) -> None:
    from hhcortex.runtime.conversation_process import _ConversationProcess

    for before in (True, False):
        pool = ConversationProcessPool()
        root = str(tmp_path / ("before" if before else "during"))
        entry = _ConversationProcess(
            root=root,
            provider="",
            id="poll",
            loop=asyncio.get_running_loop(),
            cancel=lambda: None,
        )
        pool.entries["poll"] = entry
        ctx = asyncio.Event()
        if before:
            ctx.set()
        else:
            asyncio.get_running_loop().call_later(0.01, ctx.set)
        with pytest.raises(asyncio.CancelledError):
            await pool.handle(
                ctx,
                root,
                req=ConversationProcessRequest(operation="poll", id="poll"),
            )
