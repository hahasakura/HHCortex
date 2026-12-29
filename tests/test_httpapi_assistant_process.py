"""HTTP API assistant process tests.

Covered scenarios include remote sync of skill trees, generated invocation config/settings, unstarted shared-session identity, runner dispatch ownership, image and path chunking.

Documented gaps:
- Conversation executor preparation/failure, credential repair, stop confirmation, remote-start retry and runner share recheck paths are not present in the Python handler layer.
- Python has no production ``conversationInputFiles`` walker; these tests build the transfer list with the same asset and symlink/size rules to exercise ``ConversationProcessPool`` sync. The pool is also covered by ``test_runtime_conv_conversation.py``.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.domain import models
from hhcortex.domain.constants import RunnerStatusOnline, RunnerVersionCLISettings
from hhcortex.httpapi import assistant_execution
from hhcortex.httpapi import server as server_module
from hhcortex.httpapi.agent_tool_session import AgentToolSession
from hhcortex.httpapi.assistant import AssistantHandlers
from hhcortex.httpapi.assistant_engine_cli import (
    AssistantEngineInvocationOpts,
    prepare_assistant_claude_invocation,
)
from hhcortex.httpapi.assistant_session_origin import with_assistant_session_origin
from hhcortex.repo import open_test
from hhcortex.runtime.conversation_assets import (
    conversation_asset,
    conversation_asset_directory,
    conversation_text_chunk_len,
)
from hhcortex.runtime.conversation_process import (
    ConversationFile,
    ConversationProcessPool,
    ConversationProcessRequest,
    conversation_stdin_path,
)
from hhcortex.runtime.skill_tree import write_skill_tree

MAX_CONVERSATION_INPUT_CHUNK = 1 << 20


@pytest.fixture(autouse=True)
def _conversation_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_DIR", str(tmp_path / "conversations"))
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_SESSION_DIR", str(tmp_path / "sessions"))


@asynccontextmanager
async def _workbench(tmp_path: Path) -> AsyncIterator[tuple[Any, Any, Any]]:
    store = await open_test()
    try:
        await store.users.put_user(
            models.User(login_name="workbench-owner", chinese_name="Owner")
        )
        owner = await store.users.user_by_login_name("workbench-owner")
        await store.projects.put_project(
            models.Project(id="workbench", name="Workbench", owner_id=owner.id)
        )
        server = server_module.new_server(store=store, docker_ready=False)
        handler = AssistantHandlers(server)
        yield store, owner, handler
    finally:
        await store.close()


def _conversation_input_files(root: str) -> list[ConversationFile]:
    out: list[ConversationFile] = []

    def walk(directory: str) -> None:
        rel_dir = os.path.relpath(directory, root).replace(os.sep, "/")
        if rel_dir != "." and not conversation_asset_directory(rel_dir):
            return
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            try:
                info = os.lstat(path)
            except OSError as exc:
                raise RuntimeError(f"无法读取会话资产 {rel}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                continue
            if stat.S_ISDIR(info.st_mode):
                walk(path)
                continue
            allowed, rewrite = conversation_asset(rel)
            if not allowed:
                continue
            if info.st_size > 10 << 20:
                raise ValueError(f"会话资产超过 10MB：{rel}")
            with open(path, "rb") as handle:
                data = handle.read()
            out.append(
                ConversationFile(
                    path=rel,
                    data=data,
                    mode=stat.S_IMODE(info.st_mode),
                    rewrite=rewrite,
                )
            )

    walk(root)
    return out


async def test_conversation_remote_sync_preserves_complete_skill_trees(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    assets = {
        "projects/example.txt": b"project asset",
        "tmp/check.sh": b"#!/bin/sh\nprintf skill-ok\\n",
        "node_modules/data.bin": bytes([0, 255, 42]),
        "sessions/nested.txt": b"session example",
    }
    refs = [
        models.SkillFileRef(path=path, size=len(data), mode=0o755)
        for path, data in assets.items()
    ]
    skill_dir = source / "home" / ".agents" / "skills"
    write_skill_tree(
        str(skill_dir),
        [
            models.SkillDefinition(
                id="sessions",
                name="Sessions",
                content="Use the included assets",
                file_refs=refs,
            )
        ],
        {"sessions": assets},
    )
    native_journal = source / "home" / ".claude" / "projects" / "native-journal.jsonl"
    native_journal.parent.mkdir(parents=True, exist_ok=True)
    native_journal.write_text("native journal", encoding="utf-8")

    assert conversation_asset("home/.claude/projects/native-journal.jsonl") == (
        False,
        False,
    )
    assert conversation_asset_directory("home/.claude/projects") is False
    files = _conversation_input_files(str(source))
    pool = ConversationProcessPool()
    await pool.handle(
        None,
        str(destination),
        req=ConversationProcessRequest(
            operation="sync", source_root=str(source), files=files
        ),
    )
    for path, want in assets.items():
        target = (
            destination / "home" / ".agents" / "skills" / "sessions" / path
        )
        assert target.read_bytes() == want, path
        if sys.platform != "win32":
            assert stat.S_IMODE(target.stat().st_mode) == 0o755, path
    assert (
        destination / "home" / ".agents" / "skills" / "sessions" / "SKILL.md"
    ).exists()
    assert not (
        destination / "home" / ".claude" / "projects" / "native-journal.jsonl"
    ).exists()


async def test_conversation_claude_generated_invocation_survives_remote_sync(
    tmp_path: Path,
) -> None:
    for workspace in (False, True):
        source = tmp_path / f"source-{workspace}"
        destination = tmp_path / f"destination-{workspace}"
        source.mkdir()
        config = source / "current-mcp.json"
        config.write_text(
            json.dumps({"mcpServers": {"session": {"command": str(source) + "/gateway"}}}),
            encoding="utf-8",
        )
        invocation = prepare_assistant_claude_invocation(
            AssistantEngineInvocationOpts(
                root=str(source),
                config=str(config),
                bin="claude",
                model="fixture",
                session_id="remote-claude",
                workspace=workspace,
            )
        )
        files = _conversation_input_files(str(source))
        pool = ConversationProcessPool()
        await pool.handle(
            None,
            str(destination),
            req=ConversationProcessRequest(
                operation="sync", source_root=str(source), files=files
            ),
        )
        argv = list(invocation.command.argv)
        for flag in ("--mcp-config", "--settings"):
            found = False
            for index, arg in enumerate(argv[:-1]):
                if arg != flag:
                    continue
                found = True
                source_path = argv[index + 1]
                destination_path = Path(source_path.replace(str(source), str(destination)))
                data = destination_path.read_text(encoding="utf-8")
                original = Path(source_path).read_text(encoding="utf-8")
                assert data == original.replace(str(source), str(destination)), flag
            assert found, flag


def test_unstarted_shared_session_retains_identity_and_uses_full_prompt() -> None:
    user = SimpleNamespace(id=1)
    saved = models.AssistantSession(
        id="shared-unstarted",
        shared=True,
        user_id=user.id,
        run_id="shared-run",
        project_id="workbench",
        messages=[models.AssistantMessage(role="user", content="第一轮", author_id=user.id)],
    )
    req = SimpleNamespace(
        session_id=saved.id,
        project_id="workbench",
        run_id="shared-run",
        model="codebuddy:test",
        language="zh",
        messages=saved.messages,
    )
    first = AssistantHandlers().open_native_session(req, saved, user, "")
    session_id = first.checkpoint.session_id
    assert first.checkpoint.unstarted and not first.resume
    first.begin()
    first.close()
    retry = AssistantHandlers().open_native_session(req, saved, user, "")
    try:
        assert not retry.resume and retry.checkpoint.session_id == session_id
        retry.checkpoint.unstarted = False
        retry.write_checkpoint()
    finally:
        retry.close()
    uncertain = AssistantHandlers().open_native_session(req, saved, user, "")
    try:
        assert uncertain.resume and uncertain.checkpoint.session_id == session_id
    finally:
        uncertain.close()


async def test_conversation_dispatch_allows_unshared_runner_only_for_owners_chat(
    tmp_path: Path,
) -> None:
    async with _workbench(tmp_path) as (store, owner, handler):
        handler.runner_controls = SimpleNamespace()
        runner = models.Runner(
            id="owner-runner",
            owner_user_id=owner.id,
            status=RunnerStatusOnline,
            runner_version=RunnerVersionCLISettings,
        )
        await store.runners.put_runner(runner)
        base_ctx: dict[str, Any] = {}
        scheduled_ctx = with_assistant_session_origin(base_ctx, "scheduled", "task")
        for name, ctx, require_share, want_error in (
            ("chat", base_ctx, False, False),
            ("scheduled", scheduled_ctx, False, True),
            ("LOOP helper", base_ctx, True, True),
        ):
            session = AgentToolSession(
                user_id=owner.id,
                project_id="workbench",
                execution_runner_id=runner.id,
                require_runner_share=require_share,
            )
            if want_error:
                with pytest.raises(RuntimeError) as excinfo:
                    await handler.conversation_runner(ctx, session, True)
                assert str(excinfo.value) == assistant_execution.ERR_ASSISTANT_RUNNER_ACCESS_REVOKED, name
            else:
                got = await handler.conversation_runner(ctx, session, True)
                assert got.id == runner.id, name


def test_conversation_image_input_chunk_preserves_remote_path_and_utf8() -> None:
    root = "/hhcortex/source/session"
    for name, part in (("path", root), ("UTF8", "图")):
        input_value = (
            "x" * (MAX_CONVERSATION_INPUT_CHUNK - 1)
            + part
            + "z" * MAX_CONVERSATION_INPUT_CHUNK
        )
        first = conversation_text_chunk_len(
            input_value, MAX_CONVERSATION_INPUT_CHUNK, root
        )
        assert first == MAX_CONVERSATION_INPUT_CHUNK - 1, name


def test_conversation_input_chunk_preserves_encoded_workspace_path() -> None:
    root = r'/session "quote"\path'
    encoded_root = conversation_stdin_path(root, "codex")
    encoded_workspace = conversation_stdin_path(os.path.join(root, "ws"), "codex")
    start = MAX_CONVERSATION_INPUT_CHUNK - len(encoded_root) - 1
    input_value = "x" * start + encoded_workspace + "tail"
    got = conversation_text_chunk_len(
        input_value, MAX_CONVERSATION_INPUT_CHUNK, encoded_workspace, encoded_root
    )
    assert got == start