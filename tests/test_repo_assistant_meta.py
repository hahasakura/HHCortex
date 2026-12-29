"""Tests for the assistant metadata and shared-session repo mixins."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.repo.assistant import (
    AssistantRepo,
    encode_assistant_session,
)
from hhcortex.repo.assistant_meta import (
    ASSISTANT_DEFAULT_TITLE,
    IssueSidebarMixin,
    SidebarIssue,
    assistant_messages_contain,
    cli_failure_matches,
    issue_sidebar_identities,
    rewrite_cli_failure_messages,
    session_uses_engine,
)
from hhcortex.repo.assistant_shared import (
    AssistantSharedSessionNotFoundError,
    project_shared_assistant_session,
    run_assistant_session_id,
    valid_shared_assistant_session,
)
from hhcortex.repo.project_credentials import ProjectCredentialUnavailableError

ERR_SESSION_MISSING = "会话不存在"
ERR_SHARED_ISSUE = "共享运行会话的需求由运行决定"
ERR_ISSUE_STALE = "会话已更新，请重新打开后关联需求"
ERR_ISSUE_RUNNING = "请等待回复结束或停止生成，再关联需求"
ERR_TASK_ENV = "任务会话使用任务的运行环境，不能切换"
ERR_SWITCH_RUNNING = "生成期间不能切换运行环境"
ERR_SHARED_STALE = "共享会话已更新，请重新打开"
ERR_SHARED_RUNNING = "生成期间不能改写会话"
ERR_SOURCE_STALE = "原会话已更新，请重新打开后编辑"
ERR_SOURCE_RUNNING = "请先停止原会话的生成，再创建分支"
ERR_TURN_STALE = "会话已更新，请重新打开后编辑"
ERR_PICK_USER = "请选择用户消息"
ERR_TURN_RUNNING = "请先停止生成再编辑消息"
ERR_FORBIDDEN_MAIN = "无权覆盖主会话"
ERR_MAIN_STALE = "主会话已更新，请重新打开"
ERR_MAIN_RUNNING = "请先停止主会话生成"


_Repo = AssistantRepo


@pytest.fixture
async def env():
    st = await repo.open_test()
    r = _Repo(st.engine, users=st.users, notifications=st.notifications)
    try:
        yield st, r
    finally:
        await st.close()


async def _insert_generation(
    st,
    session_id: str,
    generation_id: str,
    status: str,
    payload: dict | None,
    user_id: int = 1,
) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO assistant_generations "
                "(session_id, user_id, generation_id, status, cancel_requested, "
                "payload, updated_at) VALUES (:sid, :uid, :gid, :status, 0, :payload, NULL)"
            ),
            {
                "sid": session_id,
                "uid": user_id,
                "gid": generation_id,
                "status": status,
                "payload": json.dumps(payload or {}, ensure_ascii=False),
            },
        )


async def _clear_generations(st, session_id: str) -> None:
    async with st.engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM assistant_generations WHERE session_id = :sid"),
            {"sid": session_id},
        )


async def _raw_session(st, session_id: str) -> dict:
    async with st.engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT * FROM assistant_sessions WHERE id = :id"),
                {"id": session_id},
            )
        ).first()
    assert row is not None
    return dict(row._mapping)


# --- Assistant context ---


async def test_set_assistant_session_issue_and_link(env):
    st, r = env
    await r.put_assistant_session(
        10, models.AssistantSession(id="issue-lock", project_id="p", title="t")
    )
    old = await r.assistant_session(10, "issue-lock")
    assert old is not None
    saved = await r.set_assistant_session_issue(10, "issue-lock", " issue ", old.updated_at)
    assert saved.issue_id == "issue"
    assert saved.history_revision == old.history_revision + 1
    assert saved.updated_at > old.updated_at
    stored = await r.assistant_session(10, "issue-lock")
    assert stored is not None and stored.issue_id == "issue"

    with pytest.raises(ValueError) as exc:
        await r.set_assistant_session_issue(10, old.id, "", old.updated_at)
    assert str(exc.value) == ERR_ISSUE_STALE

    with pytest.raises(ValueError) as exc:
        await r.set_assistant_session_issue(10, "nope", "x", None)
    assert str(exc.value) == ERR_SESSION_MISSING

    await r.put_assistant_session(
        10, models.AssistantSession(id="shared-issue", shared=True, run_id="r1")
    )
    shared = await r.assistant_session(10, "shared-issue")
    with pytest.raises(ValueError) as exc:
        await r.set_assistant_session_issue(10, "shared-issue", "x", shared.updated_at)
    assert str(exc.value) == ERR_SHARED_ISSUE

    # A running turn blocks re-binding the context.
    current = await r.assistant_session(10, "issue-lock")
    await _insert_generation(st, "issue-lock", "g1", "running", {})
    current = await r.assistant_session(10, "issue-lock")
    with pytest.raises(ValueError) as exc:
        await r.set_assistant_session_issue(10, "issue-lock", "", current.updated_at)
    assert str(exc.value) == ERR_ISSUE_RUNNING

    # Linking leaves updated_at untouched and only fires once.
    await r.put_assistant_session(10, models.AssistantSession(id="plain", project_id="p"))
    plain = await r.assistant_session(10, "plain")
    assert await r.link_assistant_session_issue(10, "plain", " iss1 ") is True
    linked = await r.assistant_session(10, "plain")
    assert linked is not None
    assert linked.issue_id == "iss1"
    assert linked.updated_at == plain.updated_at
    assert await r.link_assistant_session_issue(10, "plain", "iss2") is False
    assert await r.link_assistant_session_issue(10, "shared-issue", "x") is False
    await r.put_assistant_session(
        10, models.AssistantSession(id="run-plain", run_id="run-plain")
    )
    assert await r.link_assistant_session_issue(10, "run-plain", "x") is False
    with pytest.raises(ValueError) as exc:
        await r.link_assistant_session_issue(10, "nope", "x")
    assert str(exc.value) == ERR_SESSION_MISSING


# --- Assistant sandbox ---


async def test_sandbox_and_project_credentials(env):
    st, r = env
    await r.put_assistant_session(
        11, models.AssistantSession(id="sandbox", project_id="p")
    )
    await r.set_assistant_session_sandbox(11, "sandbox", "  sb-1 ")
    got = await r.assistant_session(11, "sandbox")
    assert got is not None and got.sandbox_profile_id == "sb-1"

    with pytest.raises(ValueError) as exc:
        await r.set_assistant_session_sandbox(11, "missing", "sb-1")
    assert str(exc.value) == ERR_SESSION_MISSING

    await r.put_assistant_session(
        11, models.AssistantSession(id="shared-sb", shared=True, run_id="r")
    )
    with pytest.raises(ValueError) as exc:
        await r.set_assistant_session_sandbox(11, "shared-sb", "sb-1")
    assert str(exc.value) == ERR_TASK_ENV

    await r.put_assistant_session(
        11, models.AssistantSession(id="run-sb", run_id="run-sb")
    )
    with pytest.raises(ValueError) as exc:
        await r.set_assistant_session_sandbox(11, "run-sb", "sb-1")
    assert str(exc.value) == ERR_TASK_ENV

    await _insert_generation(st, "sandbox", "g-run", "running", {})
    with pytest.raises(ValueError) as exc:
        await r.set_assistant_session_sandbox(11, "sandbox", "sb-2")
    assert str(exc.value) == ERR_SWITCH_RUNNING
    await _clear_generations(st, "sandbox")

    observed = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)
    await r.put_assistant_session(
        11,
        models.AssistantSession(
            id="cred",
            project_id="p",
            project_credential_ids=["a", "b"],
            project_credential_observations={
                "a": models.AssistantProjectCredentialObservation(
                    status="ok", observed_at=observed
                ),
                "b": models.AssistantProjectCredentialObservation(
                    status="ok", observed_at=observed
                ),
            },
        ),
    )
    with pytest.raises(ProjectCredentialUnavailableError):
        await r.set_assistant_session_project_credentials(11, "cred", "other", ["a"])
    await r.set_assistant_session_project_credentials(11, "cred", "p", ["a"])
    saved = await r.assistant_session(11, "cred")
    assert saved is not None
    assert saved.project_credential_ids == ["a"]
    assert "a" in saved.project_credential_observations
    assert "b" not in saved.project_credential_observations


# --- Assistant search ---


async def test_match_assistant_messages(env):
    _st, r = env
    await r.put_assistant_session(
        12,
        models.AssistantSession(
            id="search",
            project_id="p",
            messages=[
                models.AssistantMessage(role="user", content="Hello Needle World"),
                models.AssistantMessage(
                    role="assistant", content='{"message":"Found NEEDLE in reply"}'
                ),
                models.AssistantMessage(
                    role="assistant", content='{"Message":"Capital key needle"}'
                ),
                models.AssistantMessage(role="tool", content="needle in tool output"),
            ],
        ),
    )
    await r.put_assistant_session(
        12,
        models.AssistantSession(
            id="search-plain",
            project_id="p",
            messages=[
                models.AssistantMessage(role="assistant", content="plain needle reply")
            ],
        ),
    )
    await r.put_assistant_session(
        12,
        models.AssistantSession(
            id="search-absent",
            project_id="p",
            messages=[models.AssistantMessage(role="user", content="nothing here")],
        ),
    )
    sessions = [await r.assistant_session(12, sid) for sid in ("search", "search-absent")]
    matches = await r.match_assistant_messages(sessions, "  needle ")
    assert matches == {"search": True}
    assert await r.match_assistant_messages(sessions, "") == {}
    assert await r.match_assistant_messages(sessions, "   ") == {}

    # The caller-supplied owner and project must match the stored row.
    wrong_owner = await r.assistant_session(12, "search")
    wrong_owner.user_id = 99
    assert await r.match_assistant_messages([wrong_owner], "needle") == {}
    wrong_project = await r.assistant_session(12, "search")
    wrong_project.project_id = "other"
    assert await r.match_assistant_messages([wrong_project], "needle") == {}

    plain_sessions = [await r.assistant_session(12, "search-plain")]
    assert await r.match_assistant_messages(plain_sessions, "needle") == {
        "search-plain": True
    }
    assert assistant_messages_contain(
        [{"role": "user", "content": "MiXeD"}], "mixed"
    )
    assert not assistant_messages_contain(
        [{"role": "tool", "content": "needle"}], "needle"
    )
    assert not assistant_messages_contain(None, "needle")


# --- Session cleanup and title backfill ---


async def test_session_summaries_legacy_participants_and_order(env):
    st, r = env
    root_id = run_assistant_session_id("run-leg")
    messages = [
        models.AssistantMessage(role="user", content="甲", author_id=100, author_name="alice"),
        models.AssistantMessage(role="assistant", author_id=900, content="AI"),
        models.AssistantMessage(role="user", content="乙", author_id=101, author_name="bob"),
        models.AssistantMessage(
            role="user",
            content="再次发言",
            author_id=100,
            author_name="alice",
        ),
        models.AssistantMessage(
            role="user",
            author_id=102,
            trigger="group_followup",
            content="系统续接",
        ),
        models.AssistantMessage(
            role="user",
            author_id=103,
            content="已确认并执行 issues_save。请核对这条草稿的保存回执，继续完成原始请求；自动确认",
        ),
        models.AssistantMessage(role="user", content="未知历史"),
    ]
    await r.put_assistant_session(
        13,
        models.AssistantSession(
            id=root_id,
            shared=True,
            run_id="run-leg",
            project_id="p",
            title="Legacy",
            messages=messages,
        ),
    )
    # Simulate a pre-summary payload without changing history or running a migration.
    raw = await _raw_session(st, root_id)
    payload = json.loads(raw["payload"])
    payload.pop("participants", None)
    payload.pop("participantsVersion", None)
    payload.pop("unknownParticipants", None)
    async with st.engine.begin() as conn:
        await conn.execute(
            text("UPDATE assistant_sessions SET payload = :payload WHERE id = :id"),
            {"payload": json.dumps(payload, ensure_ascii=False), "id": root_id},
        )

    rows = await r._find_assistant_session_summaries("id = :id", {"id": root_id})
    assert len(rows) == 1
    summary = json.loads(rows[0]["payload"])
    assert "messages" not in summary
    assert summary["executionMessageCount"] == len(messages)
    assert summary["participantSummaryMessages"] == [
        {"role": "user", "authorId": 100, "authorName": "alice"},
        {"role": "user", "authorId": 101, "authorName": "bob"},
        {"role": "user", "authorId": 100, "authorName": "alice"},
        {"role": "user", "authorId": 0, "authorName": ""},
    ]

    listed = await r.list_shared_assistant_sessions()
    assert [item.id for item in listed] == [root_id]
    item = listed[0]
    assert item.messages == []
    assert [p.id for p in item.participants] == [100, 101]
    assert item.unknown_participants is True

    # A modern payload (participantsVersion 1) carries no participant summary.
    await r.put_assistant_session(
        13,
        models.AssistantSession(
            id="modern",
            project_id="p",
            messages=[models.AssistantMessage(role="user", content="hi", author_id=13)],
        ),
    )
    rows = await r._find_assistant_session_summaries("id = :id", {"id": "modern"})
    summary = json.loads(rows[0]["payload"])
    assert summary["participantSummaryMessages"] == []
    assert summary["executionMessageCount"] == 1
    plain = await r.assistant_session(13, "modern")
    assert plain is not None and [p.id for p in plain.participants] == [13]

    # Ordering is by updated_at descending; stable for equal timestamps.
    for sid, stamp in (
        ("order-a", "2026-01-01 00:00:00.000000"),
        ("order-b", "2026-03-01 00:00:00.000000"),
        ("order-c", "2026-02-01 00:00:00.000000"),
    ):
        await r.put_assistant_session(
            13, models.AssistantSession(id=sid, project_id="p", title=sid)
        )
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET updated_at = :u, created_at = :u "
                    "WHERE id = :id"
                ),
                {"u": stamp, "id": sid},
            )
    ordered = await r._find_assistant_session_summaries(
        "id IN :ids",
        {"ids": ["order-a", "order-b", "order-c"]},
    )
    assert [row["id"] for row in ordered] == ["order-b", "order-c", "order-a"]


async def test_assistant_list_backfills_blank_titles(env):
    st, r = env
    prefix = "blank-title"
    long_text = "长" * 40
    cases = {
        prefix + "-first-user": (
            [
                models.AssistantMessage(role="assistant", content="欢迎"),
                models.AssistantMessage(role="user", content="  最近有哪些需求在推进？\n"),
            ],
            "最近有哪些需求在推进？",
        ),
        prefix + "-long": (
            [models.AssistantMessage(role="user", content=long_text)],
            "长" * 36 + "…",
        ),
        prefix + "-empty": ([], ASSISTANT_DEFAULT_TITLE),
    }
    updated_at: dict[str, str | None] = {}
    for sid, (messages, _want) in cases.items():
        await r.put_assistant_session(
            14,
            models.AssistantSession(
                id=sid, project_id="project-b", title="占位", messages=messages
            ),
        )
        item = await r.assistant_session(14, sid)
        item.title = ""
        async with st.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE assistant_sessions SET title = '', payload = :payload "
                    "WHERE id = :id"
                ),
                {"payload": encode_assistant_session(item), "id": sid},
            )
        updated_at[sid] = (await _raw_session(st, sid))["updated_at"]

    # LOOP run sessions are always titled by their workflow and left alone.
    await r.put_assistant_session(
        14,
        models.AssistantSession(id="sop-blank", shared=True, run_id="run-blank"),
    )
    async with st.engine.begin() as conn:
        await conn.execute(
            text("UPDATE assistant_sessions SET title = '' WHERE id = 'sop-blank'")
        )

    seen = 0
    for item in await r.list_assistant_sessions(14):
        if item.id not in cases:
            continue
        seen += 1
        want = cases[item.id][1]
        assert item.title == want
        stored = await r.assistant_session(14, item.id)
        assert stored is not None and stored.title == want
        raw = await _raw_session(st, item.id)
        assert raw["title"] == want
        assert raw["updated_at"] == updated_at[item.id]
    assert seen == len(cases)

    run_row = await _raw_session(st, "sop-blank")
    assert run_row["title"] == ""


async def test_source_and_task_listing_and_ids_and_counts(env):
    _st, r = env
    await r.put_assistant_session(
        15,
        models.AssistantSession(
            id="sched-1",
            project_id="p",
            title="Task",
            source="scheduled",
            task_id="task-1",
            messages=[
                models.AssistantMessage(role="user", content="a"),
                models.AssistantMessage(role="assistant", content="b"),
            ],
        ),
    )
    await r.put_assistant_session(
        15,
        models.AssistantSession(
            id="chat-1", project_id="p", title="Chat", source="chat"
        ),
    )
    await r.put_assistant_session(
        16,
        models.AssistantSession(
            id="sched-2", project_id="p", title="Other", source="scheduled", task_id="task-2"
        ),
    )
    assert await r.list_assistant_sessions_by_source("") == []
    assert await r.list_assistant_sessions_by_source("  ") == []
    scheduled = await r.list_assistant_sessions_by_source(" scheduled ")
    assert {item.id for item in scheduled} == {"sched-1", "sched-2"}
    assert all(item.messages == [] for item in scheduled)
    by_task = await r.list_assistant_sessions_by_task("scheduled", " task-1 ")
    assert [item.id for item in by_task] == ["sched-1"]
    assert await r.list_assistant_sessions_by_task("scheduled", "") == []
    assert await r.list_assistant_sessions_by_task("chat", "task-1") == []
    assert await r.list_assistant_sessions_by_task("", "task-1") == []

    ids = await r.assistant_session_ids()
    assert {"sched-1", "chat-1", "sched-2"} <= set(ids)

    counts = await r.assistant_session_message_counts(["sched-1", "chat-1", "missing"])
    assert counts == {"sched-1": 2, "chat-1": 0}
    assert await r.assistant_session_message_counts([]) == {}

    plain = await r.list_assistant_sessions(15)
    assert {item.id for item in plain} == {"sched-1", "chat-1"}
    assert all(item.messages == [] for item in plain)


# --- Attachment references and run metadata ---


async def test_attachment_refs_existing_ids_and_sidebar(env):
    st, r = env
    await r.put_assistant_session(
        17,
        models.AssistantSession(
            id="att-sess",
            project_id="p",
            messages=[
                models.AssistantMessage(
                    role="user",
                    content="x",
                    attachments=[models.AssistantAttachment(id="att-1")],
                )
            ],
        ),
    )
    await _insert_generation(
        st,
        "att-sess",
        "att-gen",
        "completed",
        {"events": [{"data": "att-2"}]},
    )
    in_use = await r.assistant_attachments_in_use(["att-1", "att-2", "att-3"])
    assert in_use == {"att-1": True, "att-2": True}
    assert await r.assistant_attachments_in_use([]) == {}

    existing = await r.existing_assistant_session_ids(
        [" att-sess ", "att-sess", "missing", ""]
    )
    assert existing == {"att-sess": True, "missing": False}
    assert await r.existing_assistant_session_ids([]) == {}

    issues = st.issues
    await issues.put_issue(
        models.Issue(id="iss-1", project_id="platform", title="First requirement")
    )
    saved = await issues.issue("iss-1")
    assert saved is not None
    identities = await issue_sidebar_identities(st.engine, ["iss-1", "nope"])
    assert identities == {
        "iss-1": SidebarIssue(number=saved.number, title="First requirement")
    }
    assert await issue_sidebar_identities(st.engine, []) == {}

    class _Issues(IssueSidebarMixin):
        def __init__(self, engine):
            self.engine = engine

    attach = _Issues(st.engine)
    assert await attach.issue_sidebar_identities(["iss-1"]) == identities


# --- Task results and CLI notices ---


class _RecordingNotifications:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def validate_notification_bindings_in_tx(
        self, conn, project_id, bindings, strict
    ):
        return None

    async def enqueue_task_notifications(self, *args, **kwargs):
        self.calls.append(args)


async def test_save_assistant_task_result_updates_and_notifies(env):
    _st, r = env
    when = dt.datetime(2026, 1, 2, 3, 4, 5)
    await r.put_assistant_task(
        1,
        models.AssistantTask(
            id="task-1",
            project_id="platform",
            name="Daily",
            last_status="running",
            last_run_at=when,
            language="zh",
        ),
    )
    stub = _RecordingNotifications()
    r.notifications = stub
    result = models.AssistantTask(
        id="task-1",
        last_status="ok",
        last_message="done",
        last_run_at=when,
        session_id="sess-1",
    )
    await r.save_assistant_task_result(1, result)
    got = await r.assistant_task(1, "task-1")
    assert got is not None
    assert got.last_status == "ok"
    assert got.last_message == "done"
    assert got.last_error == ""
    assert got.session_id == "sess-1"
    assert len(stub.calls) == 1
    call = stub.calls[0]
    assert call[1:] == (
        "assistant_task",
        "task-1",
        "platform",
        "Daily",
        "succeeded",
        got.last_run_at,
        [],
        "done",
        "",
        "zh",
    )

    # A stale run timestamp is ignored.
    stale = models.AssistantTask(
        id="task-1",
        last_status="error",
        last_error="late",
        last_run_at=when - dt.timedelta(seconds=1),
    )
    await r.save_assistant_task_result(1, stale)
    assert len(stub.calls) == 1
    still = await r.assistant_task(1, "task-1")
    assert still is not None and still.last_status == "ok"

    # Unknown tasks are never recreated; another user's task is not touched.
    await r.save_assistant_task_result(
        1,
        models.AssistantTask(id="missing", last_status="ok", last_run_at=when),
    )
    await r.save_assistant_task_result(
        2,
        models.AssistantTask(
            id="task-1", last_status="error", last_run_at=when
        ),
    )
    assert (await r.assistant_task(1, "task-1")).last_status == "ok"

    # Only a transition out of running notifies.
    next_when = when + dt.timedelta(minutes=5)
    await r.put_assistant_task(
        1,
        models.AssistantTask(
            id="task-1",
            project_id="platform",
            name="Daily",
            last_status="ok",
            last_run_at=next_when,
        ),
    )
    await r.save_assistant_task_result(
        1,
        models.AssistantTask(
            id="task-1",
            last_status="error",
            last_error="boom",
            last_run_at=next_when,
            notification_result="summary",
        ),
    )
    failed = await r.assistant_task(1, "task-1")
    assert failed is not None
    assert failed.last_status == "error"
    assert failed.last_error == "boom"
    assert failed.notification_result == "summary"
    assert len(stub.calls) == 1

    # Without a configured notifications repo the update still lands.
    r.notifications = None
    third_when = next_when + dt.timedelta(minutes=5)
    await r.put_assistant_task(
        1,
        models.AssistantTask(
            id="task-2",
            project_id="platform",
            name="NoNotify",
            last_status="running",
            last_run_at=third_when,
        ),
    )
    await r.save_assistant_task_result(
        1,
        models.AssistantTask(
            id="task-2", last_status="ok", last_run_at=third_when
        ),
    )
    done = await r.assistant_task(1, "task-2")
    assert done is not None and done.last_status == "ok"


async def test_replace_installed_cli_failure_rewrites_sessions_and_generations(env):
    st, r = env
    missing = "Codex CLI 未安装"
    generic = "生成失败"
    next_text = "Codex 已安装，请重新发送。"
    failure = models.AssistantFailure(
        code="GENERATION_FAILED", phase="run", message="boom"
    )
    await r.put_assistant_session(
        11,
        models.AssistantSession(
            id="chat-cli",
            title="original",
            executor="codex",
            messages=[
                models.AssistantMessage(role="user", content="hi"),
                models.AssistantMessage(role="assistant", unfinished=missing),
                models.AssistantMessage(role="assistant", unfinished=generic),
                models.AssistantMessage(
                    role="assistant", unfinished="other", failure=failure
                ),
            ],
        ),
    )
    await r.put_assistant_session(
        11,
        models.AssistantSession(
            id="other-cli",
            title="other",
            model="claude:sonnet",
            messages=[
                models.AssistantMessage(role="user", content="hi"),
                models.AssistantMessage(role="assistant", unfinished=missing),
                models.AssistantMessage(role="assistant", unfinished=generic),
            ],
        ),
    )
    gen1 = models.AssistantGeneration(
        id="gen1",
        session_id="chat-cli",
        user_id=11,
        status="failed",
        error=generic,
        failure=failure,
    )
    gen2 = models.AssistantGeneration(
        id="gen2", session_id="other-cli", user_id=11, status="failed", error=missing
    )
    gen3 = models.AssistantGeneration(
        id="gen3",
        session_id="other-cli-generic",
        user_id=11,
        status="failed",
        error=generic,
    )
    gen4 = models.AssistantGeneration(
        id="gen4", session_id="running-cli", user_id=11, status="running", error=missing
    )
    await r.put_assistant_session(
        11, models.AssistantSession(id="other-cli-generic", model="claude:sonnet")
    )
    await r.put_assistant_session(
        11, models.AssistantSession(id="running-cli", executor="codex")
    )
    for generation in (gen1, gen2, gen3, gen4):
        await _insert_generation(
            st,
            generation.session_id,
            generation.id,
            generation.status,
            generation.to_wire(),
        )

    await r.replace_installed_cli_failure(
        " codex ", f" {missing} ", generic, f" {next_text} "
    )

    got = await r.assistant_session(11, "chat-cli")
    assert got is not None
    assert got.title == "original"
    assert got.messages[0].unfinished == ""
    assert got.messages[1].unfinished == next_text
    assert got.messages[2].unfinished == next_text
    assert got.messages[3].unfinished == next_text
    assert got.messages[3].failure is None

    other = await r.assistant_session(11, "other-cli")
    assert other is not None
    assert other.messages[1].unfinished == next_text
    assert other.messages[2].unfinished == generic
    assert other.messages[2].failure is None

    async with st.engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT session_id, generation_id, payload FROM assistant_generations")
            )
        ).fetchall()
    stored = {
        (row._mapping["session_id"], row._mapping["generation_id"]): json.loads(
            row._mapping["payload"]
        )
        for row in rows
    }
    assert stored[("chat-cli", "gen1")]["error"] == next_text
    assert "failure" not in stored[("chat-cli", "gen1")]
    assert stored[("other-cli", "gen2")]["error"] == next_text
    assert stored[("other-cli-generic", "gen3")]["error"] == generic
    assert stored[("running-cli", "gen4")]["error"] == missing

    # Blank arguments are a no-op.
    await r.put_assistant_session(
        11,
        models.AssistantSession(
            id="keep-cli",
            messages=[
                models.AssistantMessage(role="assistant", unfinished=missing)
            ],
        ),
    )
    await r.replace_installed_cli_failure("", missing, generic, next_text)
    await r.replace_installed_cli_failure("codex", "", generic, next_text)
    await r.replace_installed_cli_failure("codex", missing, generic, "  ")
    kept = await r.assistant_session(11, "keep-cli")
    assert kept is not None and kept.messages[0].unfinished == missing

    # Module helpers.
    assert session_uses_engine(models.AssistantSession(executor="codex"), "codex")
    assert session_uses_engine(models.AssistantSession(model="codex:gpt"), "codex")
    assert session_uses_engine(models.AssistantSession(model="codex"), "codex")
    assert not session_uses_engine(models.AssistantSession(model="codex2:x"), "codex")
    assert cli_failure_matches(missing, missing, generic, False)
    assert not cli_failure_matches(generic, missing, generic, False)
    assert cli_failure_matches(generic, missing, generic, True)
    assert not cli_failure_matches(" ", missing, generic, True)
    probe = models.AssistantSession(
        messages=[
            models.AssistantMessage(role="assistant", unfinished=generic),
            models.AssistantMessage(role="assistant", unfinished="keep"),
        ]
    )
    assert rewrite_cli_failure_messages(probe, missing, generic, next_text, False) is False
    assert rewrite_cli_failure_messages(probe, missing, generic, next_text, True) is True
    assert probe.messages[0].unfinished == next_text
    assert probe.messages[1].unfinished == "keep"


# --- Shared assistant sessions ---


def test_shared_session_helpers():
    digest = hashlib.sha256(b"run-1").hexdigest()
    assert run_assistant_session_id("run-1") == "sop-" + digest[:40]
    root = run_assistant_session_id("run-1")
    root_session = models.AssistantSession(id=root, shared=True, run_id="run-1")
    assert valid_shared_assistant_session(root_session)
    assert not valid_shared_assistant_session(
        models.AssistantSession(id=root, shared=False, run_id="run-1")
    )
    assert not valid_shared_assistant_session(
        models.AssistantSession(id=root, shared=True, run_id="")
    )
    branch = models.AssistantSession(
        id="sop-branch-one",
        shared=True,
        run_id="run-1",
        parent_session_id=root,
        root_session_id=root,
    )
    assert valid_shared_assistant_session(branch)
    assert not valid_shared_assistant_session(
        models.AssistantSession(
            id="sop-branch-one",
            shared=True,
            run_id="run-1",
            parent_session_id=root,
            root_session_id="sop-wrong",
        )
    )
    assert not valid_shared_assistant_session(
        models.AssistantSession(
            id="chat-branch",
            shared=True,
            run_id="run-1",
            parent_session_id=root,
            root_session_id=root,
        )
    )

    assert project_shared_assistant_session(
        models.AssistantSession(id="chat", project_id="p")
    )
    assert not project_shared_assistant_session(
        models.AssistantSession(id="chat", project_id="  ")
    )
    assert not project_shared_assistant_session(
        models.AssistantSession(id="chat", project_id="p", shared=True)
    )
    assert not project_shared_assistant_session(
        models.AssistantSession(id="chat", project_id="p", run_id="run-1")
    )
    assert not project_shared_assistant_session(
        models.AssistantSession(id="sop-x", project_id="p")
    )
    assert not project_shared_assistant_session(
        models.AssistantSession(id="chat", project_id="p", source="sop-designer")
    )


async def test_ensure_run_session_merges_legacy_and_execution(env):
    _st, r = env
    run_id = run_assistant_session_id("run-1")
    assert await r.shared_assistant_session("chat") == (None, False)
    assert await r.shared_assistant_session("sop-missing") == (None, False)

    await r.put_assistant_session(
        77,
        models.AssistantSession(
            id="legacy-77",
            project_id="platform",
            run_id="run-1",
            shared=False,
            messages=[
                models.AssistantMessage(role="user", content="old"),
                models.AssistantMessage(role="assistant", content="reply"),
            ],
        ),
    )
    target = models.AssistantExecutionTarget(pool="runner", runner_id="remote-runner")
    shared = await r.ensure_run_assistant_session(
        "run-1", "platform", "Run Title", 7, target
    )
    assert shared.id == run_id
    assert shared.shared is True
    assert shared.source == "sop"
    assert shared.run_id == "run-1"
    assert shared.title == "Run Title"
    assert shared.user_id == 7
    assert [m.content for m in shared.messages] == ["old", "reply"]
    assert shared.messages[0].author_id == 77
    assert shared.messages[0].author_name == "用户 77"
    # Legacy transcripts keep the cloud binding.
    assert shared.execution_target is not None
    assert shared.execution_target.pool == "cloud"
    assert shared.execution_target.runner_id == ""
    assert [p.id for p in shared.participants] == [77]

    again = await r.ensure_run_assistant_session("run-1", "platform", "Other", 99)
    assert again.id == run_id
    assert again.title == "Run Title"
    assert again.user_id == 7
    assert len(again.messages) == 2
    found, ok = await r.shared_assistant_session(run_id)
    assert ok and found is not None and found.id == run_id

    # A fresh run with no legacy rows inherits the frozen execution target.
    fresh = await r.ensure_run_assistant_session(
        "run-2", "platform", "R2", 41, target
    )
    assert fresh.execution_target == target
    assert fresh.messages == []

    # Legacy messages from a known user take the login name.
    await r.put_assistant_session(
        1,
        models.AssistantSession(
            id="legacy-1",
            project_id="platform",
            run_id="run-3",
            shared=False,
            messages=[
                models.AssistantMessage(role="user", content="known"),
                models.AssistantMessage(role="assistant", content="a"),
            ],
        ),
    )
    named = await r.ensure_run_assistant_session("run-3", "platform", "R3", 9)
    assert named.messages[0].author_id == 1
    assert named.messages[0].author_name == "demo-owner"
    assert named.messages[1].author_name == ""


async def test_shared_lists_metadata_and_project_session(env):
    _st, r = env
    root = await r.ensure_run_assistant_session("run-list", "platform", "Shared", 7)
    await r.put_assistant_session(
        8,
        models.AssistantSession(
            id="own-project",
            project_id="platform",
            title="Own",
            messages=[models.AssistantMessage(role="user", content="mine")],
        ),
    )
    await r.put_assistant_session(
        8,
        models.AssistantSession(
            id="own-private",
            title="Private",
            messages=[models.AssistantMessage(role="user", content="secret")],
        ),
    )
    await r.put_assistant_session(
        8,
        models.AssistantSession(
            id="designer", project_id="platform", source="sop-designer"
        ),
    )
    await r.put_assistant_session(
        9,
        models.AssistantSession(
            id="peer-project",
            project_id="platform",
            title="Peer",
            messages=[models.AssistantMessage(role="user", content="peer")],
        ),
    )
    await r.put_assistant_session(
        9, models.AssistantSession(id="sop-invalid", project_id="platform")
    )

    shared_list = await r.list_shared_assistant_sessions()
    assert [item.id for item in shared_list] == [root.id]
    assert shared_list[0].messages == []
    assert shared_list[0].title == "Shared"

    shared, project = await r.list_cross_user_assistant_sessions(8)
    assert {item.id for item in shared} == {root.id}
    assert {item.id for item in project} == {"peer-project"}
    assert all(item.messages == [] for item in shared + project)

    # Ownership of the exclusion id is honoured both ways.
    shared_for_peer, project_for_peer = await r.list_cross_user_assistant_sessions(9)
    assert {item.id for item in shared_for_peer} == {root.id}
    assert {item.id for item in project_for_peer} == {"own-project"}

    metadata = await r.assistant_session_metadata(root.id)
    assert metadata is not None
    assert metadata.messages == []
    assert metadata.title == "Shared"
    assert await r.assistant_session_metadata("missing") is None
    stripped = await r.assistant_session_metadata("own-project")
    assert stripped is not None and stripped.messages == []

    assert await r.project_assistant_session(root.id) is None
    assert await r.project_assistant_session("sop-invalid") is None
    projected = await r.project_assistant_session("peer-project")
    assert projected is not None
    assert projected.user_id == 9
    assert projected.messages == []
    assert await r.project_assistant_session("own-private") is None
    assert await r.project_assistant_session("designer") is None
    assert await r.project_assistant_session("missing") is None
    assert await r.assistant_session_metadata("  ") is None


async def test_put_shared_receipt_cas_and_running_guard(env):
    st, r = env
    root = await r.ensure_run_assistant_session("run-receipt", "platform", "Root", 7)
    old = await r.assistant_session(7, root.id)
    assert old is not None
    nxt = copy.deepcopy(old)
    nxt.messages.append(
        models.AssistantMessage(
            role="user", content="new", author_id=7, author_name="demo-owner"
        )
    )
    await r.put_shared_assistant_receipt(7, nxt, old)
    saved = await r.assistant_session(7, root.id)
    assert saved is not None
    assert len(saved.messages) == 1 and saved.messages[0].content == "new"
    assert saved.updated_at > old.updated_at
    assert saved.shared is True

    # Stale receipt: the old snapshot no longer matches the row.
    with pytest.raises(ValueError) as exc:
        await r.put_shared_assistant_receipt(7, old, old)
    assert str(exc.value) == ERR_SHARED_STALE

    current = await r.assistant_session(7, root.id)
    # The expected snapshot must match the stored transcript.
    wrong_expected = copy.deepcopy(current)
    wrong_expected.messages = []
    with pytest.raises(ValueError) as exc:
        await r.put_shared_assistant_receipt(7, current, wrong_expected)
    assert str(exc.value) == ERR_SHARED_STALE

    # A running generation rejects the rewrite.
    await _insert_generation(st, root.id, "g-run", "running", {})
    current = await r.assistant_session(7, root.id)
    updated = copy.deepcopy(current)
    updated.messages.append(models.AssistantMessage(role="user", content="blocked"))
    with pytest.raises(ValueError) as exc:
        await r.put_shared_assistant_receipt(7, updated, current)
    assert str(exc.value) == ERR_SHARED_RUNNING
    await _clear_generations(st, root.id)

    # Project-shared ordinary chats also accept receipts.
    await r.put_assistant_session(
        9,
        models.AssistantSession(
            id="proj-chat",
            project_id="platform",
            messages=[models.AssistantMessage(role="user", content="hello")],
        ),
    )
    proj_old = await r.assistant_session(9, "proj-chat")
    proj_next = copy.deepcopy(proj_old)
    proj_next.messages.append(
        models.AssistantMessage(role="assistant", content="reply")
    )
    await r.put_shared_assistant_receipt(9, proj_next, proj_old)
    proj_saved = await r.assistant_session(9, "proj-chat")
    assert [m.content for m in proj_saved.messages] == ["hello", "reply"]

    # Private chats and missing rows are refused.
    await r.put_assistant_session(
        9,
        models.AssistantSession(
            id="private-chat",
            messages=[models.AssistantMessage(role="user", content="secret")],
        ),
    )
    private_old = await r.assistant_session(9, "private-chat")
    private_next = copy.deepcopy(private_old)
    private_next.messages.append(models.AssistantMessage(role="user", content="x"))
    with pytest.raises(ValueError) as exc:
        await r.put_shared_assistant_receipt(9, private_next, private_old)
    assert str(exc.value) == ERR_SHARED_STALE

    missing = models.AssistantSession(id="sop-missing")
    with pytest.raises(AssistantSharedSessionNotFoundError) as exc:
        await r.put_shared_assistant_receipt(9, missing, missing)
    assert isinstance(exc.value, LookupError)
    assert isinstance(exc.value, ValueError)


async def test_create_branch_inherits_target_and_guards(env):
    st, r = env
    target = models.AssistantExecutionTarget(pool="runner", runner_id="remote-runner")
    source = await r.ensure_run_assistant_session(
        "run-branch", "platform", "Root", 41, target
    )
    source = await r.assistant_session(41, source.id)
    assert source is not None
    assert source.execution_target == target
    branch = models.AssistantSession(
        id="sop-branch-1",
        shared=True,
        run_id="run-branch",
        project_id="platform",
        user_id=41,
        parent_session_id=source.id,
        root_session_id=source.id,
        title="branch",
    )
    await r.create_assistant_session_branch(source, branch)
    saved = await r.assistant_session(41, "sop-branch-1")
    assert saved is not None
    assert saved.parent_session_id == source.id
    assert saved.root_session_id == source.id
    assert saved.shared is True
    assert saved.execution_target == target
    assert saved.title == "branch"

    # Stale source snaps are rejected.
    stale = copy.deepcopy(source)
    stale.updated_at = source.updated_at - dt.timedelta(seconds=1)
    with pytest.raises(ValueError) as exc:
        await r.create_assistant_session_branch(
            stale,
            models.AssistantSession(
                id="sop-branch-2",
                shared=True,
                run_id="run-branch",
                project_id="platform",
                user_id=41,
                parent_session_id=source.id,
                root_session_id=source.id,
            ),
        )
    assert str(exc.value) == ERR_SOURCE_STALE

    # A running turn on the source blocks branching.
    await _insert_generation(st, source.id, "g-run", "running", {})
    current = await r.assistant_session(41, source.id)
    with pytest.raises(ValueError) as exc:
        await r.create_assistant_session_branch(
            current,
            models.AssistantSession(
                id="sop-branch-3",
                shared=True,
                run_id="run-branch",
                project_id="platform",
                user_id=41,
                parent_session_id=source.id,
                root_session_id=source.id,
            ),
        )
    assert str(exc.value) == ERR_SOURCE_RUNNING
    await _clear_generations(st, source.id)

    missing_source = models.AssistantSession(id="sop-nope", user_id=41)
    with pytest.raises(AssistantSharedSessionNotFoundError):
        await r.create_assistant_session_branch(
            missing_source,
            models.AssistantSession(
                id="sop-branch-4", shared=True, user_id=41
            ),
        )


async def test_replace_assistant_turn_edits_and_overwrites_main(env):
    st, r = env
    root_id = run_assistant_session_id("run-turn")
    await r.put_assistant_session(
        5,
        models.AssistantSession(
            id=root_id,
            shared=True,
            run_id="run-turn",
            project_id="platform",
            title="Root",
            messages=[
                models.AssistantMessage(role="user", content="q1"),
                models.AssistantMessage(role="assistant", content="a1"),
                models.AssistantMessage(role="user", content="q2"),
                models.AssistantMessage(role="assistant", content="a2"),
            ],
        ),
    )
    source = await r.assistant_session(5, root_id)
    assert source is not None
    await r.replace_assistant_turn(
        source, 2, models.AssistantMessage(role="user", content="edited q2")
    )
    saved = await r.assistant_session(5, root_id)
    assert saved is not None
    assert [m.content for m in saved.messages] == ["q1", "a1", "edited q2"]
    assert saved.history_revision == source.history_revision + 1
    assert saved.updated_at > source.updated_at

    # Stale source timestamp.
    with pytest.raises(ValueError) as exc:
        await r.replace_assistant_turn(
            source, 0, models.AssistantMessage(role="user", content="late")
        )
    assert str(exc.value) == ERR_TURN_STALE

    current = await r.assistant_session(5, root_id)
    with pytest.raises(ValueError) as exc:
        await r.replace_assistant_turn(
            current, 1, models.AssistantMessage(role="user", content="not user")
        )
    assert str(exc.value) == ERR_PICK_USER
    with pytest.raises(ValueError) as exc:
        await r.replace_assistant_turn(
            current, -1, models.AssistantMessage(role="user", content="neg")
        )
    assert str(exc.value) == ERR_PICK_USER
    with pytest.raises(ValueError) as exc:
        await r.replace_assistant_turn(
            current, 99, models.AssistantMessage(role="user", content="oob")
        )
    assert str(exc.value) == ERR_PICK_USER

    await _insert_generation(st, root_id, "g-run", "running", {})
    current = await r.assistant_session(5, root_id)
    with pytest.raises(ValueError) as exc:
        await r.replace_assistant_turn(
            current, 0, models.AssistantMessage(role="user", content="blocked")
        )
    assert str(exc.value) == ERR_TURN_RUNNING
    await _clear_generations(st, root_id)

    # A branch may overwrite its main conversation with the edited prefix.
    await r.put_assistant_session(
        5,
        models.AssistantSession(
            id="sop-branch-edit",
            shared=True,
            run_id="run-turn",
            project_id="platform",
            user_id=5,
            parent_session_id=root_id,
            root_session_id=root_id,
            title="Branch",
            messages=[
                models.AssistantMessage(role="user", content="q1"),
                models.AssistantMessage(role="assistant", content="a1"),
                models.AssistantMessage(role="user", content="branch q"),
            ],
        ),
    )
    branch = await r.assistant_session(5, "sop-branch-edit")
    main = await r.assistant_session(5, root_id)
    await r.replace_assistant_turn(
        branch,
        0,
        models.AssistantMessage(role="user", content="via branch"),
        main,
    )
    updated_main = await r.assistant_session(5, root_id)
    updated_branch = await r.assistant_session(5, "sop-branch-edit")
    assert [m.content for m in updated_main.messages] == ["via branch"]
    assert updated_main.history_revision == main.history_revision + 1
    assert [m.content for m in updated_branch.messages] == [
        "q1",
        "a1",
        "branch q",
    ]

    # Main overwrite guards: forbidden target, stale main and running main.
    with pytest.raises(ValueError) as exc:
        await r.replace_assistant_turn(
            updated_main,
            0,
            models.AssistantMessage(role="user", content="nope"),
            updated_branch,
        )
    assert str(exc.value) == ERR_FORBIDDEN_MAIN

    with pytest.raises(ValueError) as exc:
        await r.replace_assistant_turn(
            updated_branch,
            0,
            models.AssistantMessage(role="user", content="stale main"),
            main,
        )
    assert str(exc.value) == ERR_MAIN_STALE

    await _insert_generation(st, root_id, "g-main", "running", {})
    fresh_branch = await r.assistant_session(5, "sop-branch-edit")
    fresh_main = await r.assistant_session(5, root_id)
    with pytest.raises(ValueError) as exc:
        await r.replace_assistant_turn(
            fresh_branch,
            0,
            models.AssistantMessage(role="user", content="blocked main"),
            fresh_main,
        )
    assert str(exc.value) == ERR_MAIN_RUNNING

    # Editing a missing session raises the raw not-found error.
    with pytest.raises(AssistantSharedSessionNotFoundError):
        await r.replace_assistant_turn(
            models.AssistantSession(id="sop-absent", user_id=5),
            0,
            models.AssistantMessage(role="user", content="x"),
        )