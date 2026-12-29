"""HTTP API assistant native-session tests.

Covered scenarios include CLI command options before the positional prompt delimiter, shared checkpoint resume across actors and handler restarts, history rebuild, branch isolation, interrupted-turn identity, rejected resume recovery, context-limit compaction, shared-session lock fencing, skill symlink installation and cache error reporting.

Notable gaps:
- Role agent rendering and dispatch labels are covered by ``test_httpapi_assistant_subagents.py``.
- The ``chat`` handler uses an injected ``generate`` callable and does not run native CLI phases or live CLI invocation recording.
- The direct chat handler holds an in-process per-handler ``active`` set and has no background generation route wiring into the durable shared-session slot.
- Integration scenarios requiring an isolated MySQL instance, POSIX fake CLI recording scripts or private CodeBuddy keys are not available here.
- The checkpoint and prompt layer is exercised directly because ``AssistantHandlers.chat`` calls ``generate`` instead of driving the native CLI process.
"""

from __future__ import annotations

import copy
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.domain import models
from hhcortex.httpapi import assistant as assistant_module
from hhcortex.httpapi import assistant_failure, assistant_stream
from hhcortex.httpapi import assistant_native_session as native
from hhcortex.httpapi import assistant_resume_recovery as resume_recovery
from hhcortex.httpapi import server as server_module
from hhcortex.httpapi.assistant import AssistantHandlers
from hhcortex.httpapi.assistant_session import assistant_shared_session_root
from hhcortex.httpapi.assistant_subagents import write_conversation_assets
from hhcortex.repo import open_test
from hhcortex.repo.assistant_shared import run_assistant_session_id
from hhcortex.runtime.conversation_assets import ConversationStateError


@pytest.fixture(autouse=True)
def _conversation_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_DIR", str(tmp_path / "conversations"))
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_SESSION_DIR", str(tmp_path / "sessions"))


@asynccontextmanager
async def _workbench(
    tmp_path: Path,
) -> AsyncIterator[tuple[Any, Any, Any, Any]]:
    store = await open_test()
    try:
        await store.users.put_user(
            models.User(login_name="workbench-owner", chinese_name="Owner")
        )
        await store.users.put_user(
            models.User(login_name="peer", chinese_name="Peer")
        )
        owner = await store.users.user_by_login_name("workbench-owner")
        peer = await store.users.user_by_login_name("peer")
        await store.projects.put_project(
            models.Project(id="workbench", name="Workbench", owner_id=owner.id)
        )
        server = server_module.new_server(store=store, docker_ready=False)
        handler = AssistantHandlers(server)
        yield store, owner, peer, handler
    finally:
        await store.close()


def _saved(
    session_id: str,
    messages: list[Any],
    *,
    owner_id: int = 1,
    history_revision: int = 0,
    run_id: str = "shared-run",
    project_id: str = "workbench",
) -> models.AssistantSession:
    return models.AssistantSession(
        id=session_id,
        shared=True,
        user_id=owner_id,
        run_id=run_id,
        project_id=project_id,
        history_revision=history_revision,
        messages=messages,
    )


def _req(session_id: str, messages: list[Any], *, language: str = "zh") -> SimpleNamespace:
    return SimpleNamespace(
        project_id="workbench",
        run_id="shared-run",
        session_id=session_id,
        model="codebuddy:test",
        language=language,
        messages=messages,
    )


def _start_attempt(session: Any) -> None:
    """Persist in-progress state before dispatching a native session."""

    session.begin()
    session.checkpoint.unstarted = False
    session.write_checkpoint()


def test_assistant_cli_options_precede_prompt_delimiter() -> None:
    for report in (False, True):
        command = assistant_module.prepare_assistant_command(
            assistant_module.AssistantCommandOpts(
                bin="codebuddy",
                config="/tmp/test-mcp.json",
                prompt="only positional argument",
                session_id="af-test",
                resume=True,
                report_only=report,
            )
        )
        argv = list(command.argv)
        positions = [index for index, arg in enumerate(argv) if arg == "--"]
        assert positions, argv
        for index in positions:
            assert index == len(argv) - 2 and argv[index + 1] == "only positional argument"


def test_shared_native_session_resumes_across_actors_and_handler_restart() -> None:
    a = SimpleNamespace(id=11)
    b = SimpleNamespace(id=22)
    session_id = "shared-native-resume-test"
    legacy = models.AssistantMessage(role="user", content="历史咨询", author_id=a.id)
    first_user = models.AssistantMessage(
        role="user", content="第一轮独有文本", author_id=a.id
    )
    first_reply = models.AssistantMessage(role="assistant", content="原生回复")
    first_messages = [legacy, first_user]
    req1 = _req(session_id, first_messages)
    handler1 = AssistantHandlers()
    session1 = handler1.open_native_session(
        req1, _saved(session_id, first_messages), a, ""
    )
    try:
        first_id = session1.checkpoint.session_id
        assert first_id != ""
        assert not session1.resume and session1.checkpoint.unstarted
        root1 = session1.root
        assert root1 == native.assistant_shared_session_root(session_id)
        assert root1 == assistant_shared_session_root(session_id)
        _start_attempt(session1)
        committed = [legacy, first_user, first_reply]
        session1.commit(committed)
    finally:
        session1.close()

    second_user = models.AssistantMessage(
        role="user", content="第二轮独有文本", author_id=b.id
    )
    second_messages = committed + [second_user]
    req2 = _req(session_id, second_messages)
    handler2 = AssistantHandlers()
    session2 = handler2.open_native_session(
        req2, _saved(session_id, committed), b, ""
    )
    try:
        assert session2.resume and session2.checkpoint.session_id == first_id
        assert session2.root == root1
        prompt = handler2.incremental_prompt(req2, session2.checkpoint)
        for old in ("历史咨询", "第一轮独有文本", "原生回复"):
            assert old not in prompt, old
        assert "第二轮独有文本" in prompt
        assert f'"authorId":{b.id}' in prompt
    finally:
        session2.close()


async def test_shared_native_session_rebuilds_edited_history_once(
    tmp_path: Path,
) -> None:
    async with _workbench(tmp_path) as (store, owner, peer, handler):
        session_id = run_assistant_session_id("edit-run")
        original = models.AssistantMessage(
            role="user", content="即将被编辑的问题", author_id=owner.id
        )
        await store.assistant.put_assistant_session(
            owner.id,
            _saved(session_id, [original], owner_id=owner.id, run_id="edit-run"),
        )
        saved, ok = await store.assistant.shared_assistant_session(session_id)
        assert ok and saved is not None
        req1 = _req(session_id, saved.messages)
        session1 = handler.open_native_session(req1, saved, owner, "")
        first_id = session1.checkpoint.session_id
        try:
            _start_attempt(session1)
            reply = models.AssistantMessage(role="assistant", content="原生回复")
            session1.commit(list(saved.messages) + [reply])
        finally:
            session1.close()

        edited = copy.deepcopy(saved.messages[0])
        edited.content = "编辑后的问题"
        edited.author_id = peer.id
        await store.assistant.replace_assistant_turn(saved, 0, edited)
        edited_saved, ok = await store.assistant.shared_assistant_session(session_id)
        assert ok and edited_saved is not None
        assert edited_saved.history_revision > 0
        req2 = _req(session_id, edited_saved.messages)
        session2 = handler.open_native_session(req2, edited_saved, peer, "")
        try:
            rebuilt_id = session2.checkpoint.session_id
            assert rebuilt_id != "" and rebuilt_id != first_id and not session2.resume
            prompt = handler.fresh_phase_prompt(req2, "", 0)
            assert "编辑后的问题" in prompt and "即将被编辑的问题" not in prompt
            _start_attempt(session2)
            reply = models.AssistantMessage(role="assistant", content="重建回复")
            rebuilt_messages = list(edited_saved.messages) + [reply]
            session2.commit(rebuilt_messages)
        finally:
            session2.close()

        follow_user = models.AssistantMessage(role="user", content="编辑后继续")
        req3 = _req(session_id, rebuilt_messages + [follow_user])
        session3 = handler.open_native_session(
            req3, _saved(session_id, rebuilt_messages, history_revision=edited_saved.history_revision), owner, ""
        )
        try:
            assert session3.resume and session3.checkpoint.session_id == rebuilt_id
            prompt = handler.incremental_prompt(req3, session3.checkpoint)
            assert "编辑后继续" in prompt and "编辑后的问题" not in prompt
        finally:
            session3.close()


async def test_shared_native_branch_has_independent_continuable_state(
    tmp_path: Path,
) -> None:
    async with _workbench(tmp_path) as (store, owner, peer, handler):
        main_id = run_assistant_session_id("branch-run")
        first_user = models.AssistantMessage(
            role="user", content="主会话问题", author_id=owner.id
        )
        await store.assistant.put_assistant_session(
            owner.id,
            _saved(main_id, [first_user], owner_id=owner.id, run_id="branch-run"),
        )
        main_saved, ok = await store.assistant.shared_assistant_session(main_id)
        assert ok and main_saved is not None
        req_main = _req(main_id, main_saved.messages)
        main_native = handler.open_native_session(req_main, main_saved, owner, "")
        main_native_id = main_native.checkpoint.session_id
        try:
            _start_attempt(main_native)
            reply = models.AssistantMessage(role="assistant", content="主会话回复")
            main_committed = list(main_saved.messages) + [reply]
            main_native.commit(main_committed)
        finally:
            main_native.close()
        main_saved, ok = await store.assistant.shared_assistant_session(main_id)
        assert ok and main_saved is not None

        branch = models.AssistantSession(
            id="sop-branch-native-test",
            shared=True,
            user_id=owner.id,
            run_id=main_saved.run_id,
            project_id=main_saved.project_id,
            parent_session_id=main_saved.id,
            root_session_id=main_saved.id,
            messages=copy.deepcopy(main_saved.messages[:2]),
        )
        await store.assistant.create_assistant_session_branch(main_saved, branch)
        branch_saved, ok = await store.assistant.shared_assistant_session(branch.id)
        assert ok and branch_saved is not None
        branch_req = _req(branch.id, branch_saved.messages)
        branch_native = handler.open_native_session(branch_req, branch_saved, peer, "")
        branch_native_id = branch_native.checkpoint.session_id
        try:
            assert branch_native.root != native.assistant_shared_session_root(main_id)
            _start_attempt(branch_native)
            reply = models.AssistantMessage(role="assistant", content="分支回复")
            branch_committed = list(branch_saved.messages) + [reply]
            branch_native.commit(branch_committed)
        finally:
            branch_native.close()

        branch_follow = models.AssistantMessage(role="user", content="分支继续")
        branch_req2 = _req(branch.id, branch_committed + [branch_follow])
        branch_native2 = handler.open_native_session(
            branch_req2, _saved(branch.id, branch_committed), owner, ""
        )
        try:
            assert (
                branch_native2.resume
                and branch_native2.checkpoint.session_id == branch_native_id
            )
        finally:
            branch_native2.close()

        main_follow = models.AssistantMessage(
            role="user", content="主会话继续", author_id=peer.id
        )
        main_req2 = _req(main_id, main_committed + [main_follow])
        main_native2 = handler.open_native_session(
            main_req2, _saved(main_id, main_committed), peer, ""
        )
        try:
            assert (
                main_native2.resume
                and main_native2.checkpoint.session_id == main_native_id
            )
            assert main_native2.checkpoint.session_id != branch_native_id
        finally:
            main_native2.close()


def test_shared_native_session_preserves_identity_after_interrupted_turn() -> None:
    for mode in ("fail", "progress-missing", "rejected-after-tool"):
        session_id = f"shared-interrupted-{mode}"
        first_user = models.AssistantMessage(
            role="user", content="恢复时需要的历史", author_id=1
        )
        first_messages = [first_user]
        first_native = native.open_assistant_native_session(
            _req(session_id, first_messages),
            _saved(session_id, first_messages),
            SimpleNamespace(id=1),
            "",
        )
        session_identity = first_native.checkpoint.session_id
        try:
            _start_attempt(first_native)
            committed = [
                first_user,
                models.AssistantMessage(role="assistant", content="第一轮回复"),
            ]
            first_native.commit(committed)
        finally:
            first_native.close()

        new_user = models.AssistantMessage(role="user", content="本轮新问题", author_id=2)
        failed_messages = committed + [new_user]
        failed_native = native.open_assistant_native_session(
            _req(session_id, failed_messages),
            _saved(session_id, committed),
            SimpleNamespace(id=2),
            "",
        )
        assert failed_native.resume
        assert failed_native.checkpoint.session_id == session_identity
        try:
            _start_attempt(failed_native)
            # The turn fails before commit; the checkpoint stays unready.
        finally:
            failed_native.close()

        retry_native = native.open_assistant_native_session(
            _req(session_id, failed_messages),
            _saved(session_id, failed_messages),
            SimpleNamespace(id=2),
            "",
        )
        try:
            assert retry_native.checkpoint.session_id == session_identity
            assert retry_native.resume
            prompt = native.assistant_incremental_prompt(
                _req(session_id, failed_messages), retry_native.checkpoint
            )
            assert "上一轮执行中断" in prompt
        finally:
            retry_native.close()


def test_shared_native_session_restarts_after_rejected_resume() -> None:
    handler = AssistantHandlers()
    for mode in ("missing", "rejected"):
        session_id = f"shared-rejected-{mode}"
        first_user = models.AssistantMessage(
            role="user", content="恢复时需要的历史", author_id=1
        )
        first_native = native.open_assistant_native_session(
            _req(session_id, [first_user]),
            _saved(session_id, [first_user]),
            SimpleNamespace(id=1),
            "",
        )
        original_id = first_native.checkpoint.session_id
        try:
            _start_attempt(first_native)
            committed = [
                first_user,
                models.AssistantMessage(role="assistant", content="第一轮回复"),
            ]
            first_native.commit(committed)
        finally:
            first_native.close()

        new_user = models.AssistantMessage(role="user", content="本轮新问题", author_id=2)
        messages = committed + [new_user]
        req = _req(session_id, messages)
        resuming = native.open_assistant_native_session(
            req, _saved(session_id, committed), SimpleNamespace(id=2), ""
        )
        try:
            assert resuming.resume and resuming.checkpoint.session_id == original_id
            _start_attempt(resuming)
            error = (
                RuntimeError(resume_recovery.ERR_ASSISTANT_SESSION_MISSING)
                if mode == "missing"
                else RuntimeError(
                    "API Error: 400 the request parameters were rejected by the model provider"
                )
            )
            assert resume_recovery.assistant_resume_recoverable("", error, req)
            resuming.restart()
            fresh_id = resuming.checkpoint.session_id
            assert fresh_id != "" and fresh_id != original_id and not resuming.resume
            assert resuming.checkpoint.unstarted
            fresh_prompt = handler.fresh_phase_prompt(req, "", 0)
            assert "恢复时需要的历史" in fresh_prompt and "本轮新问题" in fresh_prompt
            resuming.checkpoint.unstarted = False
            resuming.write_checkpoint()
            fresh_committed = messages + [
                models.AssistantMessage(role="assistant", content="重建回复")
            ]
            resuming.commit(fresh_committed)
        finally:
            resuming.close()

        next_req = _req(
            session_id,
            fresh_committed + [models.AssistantMessage(role="user", content="下一轮")],
        )
        next_native = native.open_assistant_native_session(
            next_req, _saved(session_id, fresh_committed), SimpleNamespace(id=1), ""
        )
        try:
            assert next_native.resume and next_native.checkpoint.session_id == fresh_id
        finally:
            next_native.close()


def test_shared_native_session_recovers_from_synthesized_context_limit() -> None:
    handler = AssistantHandlers()
    synthetic_lines = (
        '{"type":"assistant","message":{"model":"<synthetic>","content":[{"type":"text","text":"Prompt is too long"}]},"error":"invalid_request"}',
        '{"type":"assistant","message":{"model":"<synthetic>","content":[{"type":"text","text":"Prompt is too long"}]}}',
    )
    for mode in ("context-limit", "context-limit-untagged"):
        session_id = f"shared-context-{mode}"
        first_user = models.AssistantMessage(
            role="user", content="恢复时需要的历史", author_id=1
        )
        first_native = native.open_assistant_native_session(
            _req(session_id, [first_user]),
            _saved(session_id, [first_user]),
            SimpleNamespace(id=1),
            "",
        )
        original_id = first_native.checkpoint.session_id
        try:
            _start_attempt(first_native)
            committed = [
                first_user,
                models.AssistantMessage(role="assistant", content="第一轮回复"),
            ]
            first_native.commit(committed)
        finally:
            first_native.close()

        new_user = models.AssistantMessage(role="user", content="本轮新问题", author_id=2)
        messages = committed + [new_user]
        req = _req(session_id, messages)
        resuming = native.open_assistant_native_session(
            req, _saved(session_id, committed), SimpleNamespace(id=2), ""
        )
        try:
            assert resuming.resume and resuming.checkpoint.session_id == original_id
            _start_attempt(resuming)
            error = RuntimeError("Prompt is too long")
            assert resume_recovery.assistant_resume_recoverable("", error, req)
            assert resume_recovery.assistant_context_limit_exceeded("", error, req)
            compact_level, changed = resume_recovery.next_assistant_compact_level(
                messages, 0, True
            )
            assert compact_level > 0 and changed
            resuming.restart()
            fresh_id = resuming.checkpoint.session_id
            assert fresh_id != "" and fresh_id != original_id and not resuming.resume
            prompt = handler.fresh_phase_prompt_with_compact_level(
                req, "", 0, compact_level
            )
            assert "本轮新问题" in prompt
            assert "原原生会话因上下文过长已自动压缩并重建" in prompt
            for line in synthetic_lines:
                events = assistant_stream.assistant_stream_events(line)
                for event in events:
                    assert not resume_recovery.assistant_phase_progress(event)
            resuming.checkpoint.unstarted = False
            resuming.write_checkpoint()
            fresh_committed = messages + [
                models.AssistantMessage(role="assistant", content="压缩后回复")
            ]
            assert "Prompt is too long" not in fresh_committed[-1].content
            resuming.commit(fresh_committed)
        finally:
            resuming.close()

        next_req = _req(
            session_id,
            fresh_committed + [models.AssistantMessage(role="user", content="下一轮")],
        )
        next_native = native.open_assistant_native_session(
            next_req, _saved(session_id, fresh_committed), SimpleNamespace(id=1), ""
        )
        try:
            assert next_native.resume and next_native.checkpoint.session_id == fresh_id
        finally:
            next_native.close()


def test_shared_native_session_fences_a_stale_writer() -> None:
    session_id = "shared-stale-writer"
    user_message = models.AssistantMessage(role="user", content="第一轮", author_id=1)
    req = _req(session_id, [user_message])
    saved = _saved(session_id, [user_message])
    writer = native.open_assistant_native_session(req, saved, SimpleNamespace(id=1), "")
    try:
        link = Path(writer.root) / "home" / ".agents" / "skills" / "waiting"
        link.parent.mkdir(parents=True, exist_ok=True)
        created = True
        try:
            os.symlink("original", link, target_is_directory=True)
        except OSError:
            created = False
        with pytest.raises(native.AssistantNativeBusyError) as excinfo:
            native.open_assistant_native_session(req, saved, SimpleNamespace(id=2), "")
        busy = excinfo.value
        assert "另一进程中生成" in str(busy)
        failure = assistant_failure.classify_assistant_failure(busy, None)
        assert failure.code == "SHARED_SESSION_BUSY" and failure.phase == "setup"
        status, message = assistant_failure.assistant_generation_failure(busy, None)
        assert status == 409 and "另一进程中生成" in message
        if created:
            assert os.readlink(link) == "original"
    finally:
        writer.close()


async def test_shared_native_session_continues_after_skill_install_symlink(
    tmp_path: Path,
) -> None:
    async with _workbench(tmp_path) as (_store, owner, peer, handler):
        session_id = "shared-skill-link"
        first_user = models.AssistantMessage(
            role="user", content="安装技能", author_id=owner.id
        )
        first_native = handler.open_native_session(
            _req(session_id, [first_user]),
            _saved(session_id, [first_user]),
            owner,
            "",
        )
        original_id = first_native.checkpoint.session_id
        root = Path(first_native.root)
        try:
            _start_attempt(first_native)
            committed = [
                first_user,
                models.AssistantMessage(role="assistant", content="第一轮回复"),
            ]
            first_native.commit(committed)
        finally:
            first_native.close()

        skill_rel = "home/.agents/skills/@publisher/design/SKILL.md"
        skill_path = root / skill_rel
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text("installed skill", encoding="utf-8")
        link_path = root / "home" / ".agents" / "skills" / "design"
        try:
            os.symlink("@publisher/design", link_path, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        second_user = models.AssistantMessage(
            role="user", content="继续上次的工作", author_id=peer.id
        )
        resuming_req = _req(session_id, committed + [second_user])
        resuming = handler.open_native_session(
            resuming_req,
            _saved(session_id, committed),
            peer,
            "",
        )
        try:
            assert resuming.resume and resuming.checkpoint.session_id == original_id
            assert resuming.root == str(root)
            removed: list[str] = []
            await write_conversation_assets(
                handler,
                str(root),
                SimpleNamespace(
                    project_id="workbench",
                    model="",
                    roles=[],
                    skills=[],
                    workspace_mode=False,
                    attachment_ids={},
                    attachment_owners={},
                    referenced_issue_ids=[],
                ),
                lambda paths: removed.extend(paths),
            )
            assert "home/.agents/skills/design" in removed
            assert not os.path.lexists(link_path)
            assert skill_path.read_text(encoding="utf-8") == "installed skill"
        finally:
            resuming.close()


def test_shared_native_session_reports_cache_read_failure() -> None:
    session_id = "shared-cache-read-failure"
    user_message = models.AssistantMessage(role="user", content="继续", author_id=1)
    req = _req(session_id, [user_message])
    root = native.assistant_shared_session_root(session_id)
    os.makedirs(os.path.join(root, "session.json"), exist_ok=True)
    with pytest.raises(ConversationStateError) as excinfo:
        native.open_assistant_native_session(
            req, _saved(session_id, [user_message]), SimpleNamespace(id=1), ""
        )
    error = excinfo.value
    text = str(error)
    assert "读取共享会话缓存" in text and "session.json" in text
    assert root not in text
    assert error.cause is not None
    failure = assistant_failure.classify_assistant_failure(error, None)
    assert failure.code == "CONVERSATION_STATE_ERROR"
    status, message = assistant_failure.assistant_generation_failure(error, None)
    assert status == 500 and "读取共享会话缓存" in message and root not in message