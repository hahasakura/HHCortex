"""Bot chat repository tests for clarification lifecycle and chat origins."""

from __future__ import annotations

import datetime as dt
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import bot_clarify, constants, models
from hhcortex.repo import bot_chat
from hhcortex.repo.assistant import AssistantRepo
from hhcortex.repo.bot_chat import (
    BotClarifyActiveError,
    BotClarifyUnchangedError,
    bot_issue_origin_id,
)
from hhcortex.repo.users import hex_sha256


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


BotRepo = AssistantRepo


@pytest.fixture(params=["sqlite", "mysql"])
async def store(request: pytest.FixtureRequest) -> repo.MysqlStore:
    if request.param == "sqlite":
        st = await repo.open_test()
    else:
        st = await repo.open_store(_dsn())
    try:
        yield st
    finally:
        await st.close()


def _repo(store: repo.MysqlStore) -> BotRepo:
    return BotRepo(
        store.engine, users=store.users, notifications=store.notifications
    )


async def test_record_bot_chat_origin_run_first_wins_and_issue_refresh(
    store: repo.MysqlStore,
) -> None:
    a = _repo(store)
    suffix = repo.rand_text()
    conv = f"conv-{suffix}"
    issue = f"issue-{suffix}"
    base = models.BotChatOrigin(
        config_id="bot-1",
        project_id="p1",
        conversation_id=conv,
        chat_type="group",
        chat_id="oc_group",
        sender_id="ou_starter",
        user_id=11,
    )
    run_origin = models.BotChatOrigin(**{**base.__dict__, "run_id": "run-1"})
    await a.record_bot_chat_origin(run_origin)
    # A later origin of the same run does not move it.
    moved = models.BotChatOrigin(
        **{**run_origin.__dict__, "chat_id": "oc_other", "sender_id": "ou_late"}
    )
    await a.record_bot_chat_origin(moved)
    got = await a.bot_run_origin("run-1")
    assert got is not None
    assert got.id == hex_sha256("run\x00run-1")
    assert got.chat_id == "oc_group"
    assert got.sender_id == "ou_starter"
    assert got.conversation_id == conv
    assert got.user_id == 11
    assert got.created_at is not None
    assert await a.bot_run_origin("") is None
    assert await a.bot_run_origin("missing-run") is None

    # Requirement origin: the row is refreshed so the latest one is found.
    first = models.BotChatOrigin(
        **{**base.__dict__, "issue_id": issue, "sender_id": "ou_first", "user_id": 1}
    )
    await a.record_bot_chat_origin(first)
    async with store.engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT id, sender_id, user_id FROM bot_chat_origins "
                    "WHERE conversation_id = :conv AND issue_id = :issue"
                ),
                {"conv": conv, "issue": issue},
            )
        ).mappings().one()
    assert row["id"] == bot_issue_origin_id(conv, issue)
    assert row["sender_id"] == "ou_first"

    second = models.BotChatOrigin(
        **{**base.__dict__, "issue_id": issue, "sender_id": "ou_second", "user_id": 2}
    )
    await a.record_bot_chat_origin(second)
    async with store.engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT sender_id, user_id FROM bot_chat_origins "
                    "WHERE id = :id"
                ),
                {"id": bot_issue_origin_id(conv, issue)},
            )
        ).mappings().one()
    assert row["sender_id"] == "ou_second" and int(row["user_id"]) == 2
    assert await a.latest_bot_chat_issue(conv) == issue
    assert await a.latest_bot_chat_issue("no-such-conversation") is None

    # Incomplete origins are ignored.
    await a.record_bot_chat_origin(models.BotChatOrigin(conversation_id=conv))
    await a.record_bot_chat_origin(models.BotChatOrigin(config_id="bot-1"))
    await a.record_bot_chat_origin(
        models.BotChatOrigin(config_id="bot-1", conversation_id=conv)
    )
    async with store.engine.connect() as conn:
        count = (
            await conn.execute(
                text("SELECT COUNT(*) FROM bot_chat_origins WHERE conversation_id = :c"),
                {"c": conv},
            )
        ).scalar()
    assert int(count or 0) == 2


async def test_bot_clarify_session_lifecycle(store: repo.MysqlStore) -> None:
    a = _repo(store)
    suffix = repo.rand_text()
    conv = f"conv-{suffix}"
    sess = await a.create_bot_clarify_session(
        models.BotClarifySession(
            config_id="b",
            project_id="p",
            conversation_id=conv,
            chat_type="group",
            chat_id="oc",
            issue_id="i1",
            starter_sender="ou",
            starter_user_id=7,
            status=constants.BotClarifyAnalyzing,
            round_message="kickoff",
            language="zh",
        )
    )
    assert sess.id != "" and sess.version == 1
    assert sess.last_activity_at is not None
    stored = await a.bot_clarify_session(sess.id)
    assert stored.round_message == "kickoff" and stored.language == "zh"

    with pytest.raises(BotClarifyActiveError) as caught:
        await a.create_bot_clarify_session(
            models.BotClarifySession(
                config_id="b",
                conversation_id=conv,
                issue_id="i2",
                status=constants.BotClarifyAnalyzing,
            )
        )
    assert caught.value.session is not None and caught.value.session.id == sess.id

    with pytest.raises(BotClarifyActiveError):
        await a.create_bot_clarify_session(
            models.BotClarifySession(
                config_id="b",
                conversation_id=f"conv2-{suffix}",
                issue_id="i1",
                status=constants.BotClarifyAnalyzing,
            )
        )
    assert await a.active_bot_clarify_issue("i1")
    active = await a.active_bot_clarify_session(conv)
    assert active is not None and active.id == sess.id

    def ask(c: models.BotClarifySession) -> None:
        c.status = constants.BotClarifyAsking
        c.round = 1
        c.questions = [
            models.BotClarifyQuestion(n=1, question="验收方式？"),
            models.BotClarifyQuestion(n=2, question="要不要短信？"),
        ]

    updated = await a.update_bot_clarify_session(sess.id, ask)
    assert updated.version == 2 and len(updated.questions) == 2

    def answer(c: models.BotClarifySession) -> None:
        q = bot_clarify.session_question(c, 2)
        assert q is not None
        q.answers.append(
            models.BotClarifyAnswer(sender="ou", name="张三", text="要")
        )

    updated = await a.update_bot_clarify_session(sess.id, answer)
    assert bot_clarify.session_answer_count(updated) == 1
    assert not bot_clarify.session_all_answered(updated)
    assert bot_clarify.question_labels(bot_clarify.session_unanswered(updated)) == "Q1"

    def unchanged(_: models.BotClarifySession) -> None:
        raise BotClarifyUnchangedError()

    same = await a.update_bot_clarify_session(sess.id, unchanged)
    assert same.version == updated.version

    open_sessions = await a.open_bot_clarify_sessions(10)
    assert len(open_sessions) == 1
    q2 = bot_clarify.session_question(open_sessions[0], 2)
    assert q2 is not None and q2.answers[0].name == "张三"

    def fail(c: models.BotClarifySession) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError) as caught_err:
        await a.update_bot_clarify_session(sess.id, fail)
    assert caught_err.value.session.version == updated.version  # type: ignore[attr-defined]

    def end(c: models.BotClarifySession) -> None:
        c.status = constants.BotClarifyEnded

    await a.update_bot_clarify_session(sess.id, end)
    assert await a.active_bot_clarify_session(conv) is None
    fresh = await a.create_bot_clarify_session(
        models.BotClarifySession(
            config_id="b",
            conversation_id=conv,
            issue_id="i2",
            status=constants.BotClarifyAnalyzing,
        )
    )
    assert fresh.id != sess.id and fresh.version == 1
    assert await a.bot_clarify_session(fresh.id) == await a.bot_clarify_session(fresh.id)

    with pytest.raises(LookupError):
        await a.bot_clarify_session("missing-clarify")

    item = models.BotInteraction(
        id="post-1",
        bot_id="b",
        action="clarify_post",
        delivery_id=sess.id,
        platform_message_id="om_card",
    )
    assert await store.bot_interactions.enqueue_bot_interaction(item, "group", "oc")
    found = await a.bot_interaction_by_platform_message("b", "om_card")
    assert found is not None and found.id == "post-1"
    assert await a.bot_interaction_by_platform_message("other-bot", "om_card") is None
    assert await a.bot_interaction_by_platform_message("b", "") is None


async def test_bot_clarify_payload_roundtrip_and_bad_payload(store: repo.MysqlStore) -> None:
    a = _repo(store)
    suffix = repo.rand_text()
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    session = await a.create_bot_clarify_session(
        models.BotClarifySession(
            config_id="b",
            conversation_id=f"conv-{suffix}",
            issue_id=f"i-{suffix}",
            status=constants.BotClarifyConcluded,
            general=[models.BotClarifyAnswer(sender="ou", name="李四", text="嗯", at=now)],
            pending=[
                models.BotClarifyPending(
                    id="p1", sender="ou", name="李四", text="这是回答吗？", n=1, at=now
                )
            ],
            summary="结论",
            error="",
        )
    )
    loaded = await a.bot_clarify_session(session.id)
    assert loaded.summary == "结论"
    assert len(loaded.general) == 1 and loaded.general[0].name == "李四"
    assert loaded.general[0].at is not None
    assert len(loaded.pending) == 1 and loaded.pending[0].n == 1
    assert len(loaded.questions) == 0

    # A malformed payload leaves the payload fields at their zero values.
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE bot_clarify_sessions SET payload = :payload WHERE id = :id"
            ),
            {"payload": "not-json", "id": session.id},
        )
    broken = await a.bot_clarify_session(session.id)
    assert broken.id == session.id
    assert broken.general == [] and broken.pending == [] and broken.summary == ""


async def test_bot_chat_origin_helpers() -> None:
    assert bot_issue_origin_id("conv", "issue") == hex_sha256(
        "issue\x00conv\x00issue"
    )
    assert bot_chat.bot_issue_origin_id("conv", "issue") == bot_issue_origin_id(
        "conv", "issue"
    )


async def test_bot_clarify_update_is_optimistic(store: repo.MysqlStore) -> None:
    a = _repo(store)
    suffix = repo.rand_text()
    session = await a.create_bot_clarify_session(
        models.BotClarifySession(
            config_id="b",
            conversation_id=f"conv-{suffix}",
            issue_id=f"i-{suffix}",
            status=constants.BotClarifyAsking,
        )
    )
    seen_versions: list[int] = []

    async def bump(c: models.BotClarifySession) -> None:
        seen_versions.append(c.version)
        c.round = c.version

    first = await a.update_bot_clarify_session(session.id, bump)
    second = await a.update_bot_clarify_session(session.id, bump)
    assert first.version == 2 and second.version == 3
    assert seen_versions == [1, 2]
    stored = await a.bot_clarify_session(session.id)
    assert stored.version == 3 and stored.round == 2


async def test_store_isolation_multiple_origins(store: repo.MysqlStore) -> None:
    a = _repo(store)
    suffix = repo.rand_text()
    conv = f"conv-{suffix}"
    older = models.BotChatOrigin(
        config_id="b", conversation_id=conv, issue_id="old-issue", user_id=1
    )
    await a.record_bot_chat_origin(older)
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE bot_chat_origins SET created_at = :at WHERE id = :id"
            ),
            {
                "at": "2020-01-01 00:00:00.000000",
                "id": bot_issue_origin_id(conv, "old-issue"),
            },
        )
    newer = models.BotChatOrigin(
        config_id="b", conversation_id=conv, issue_id="new-issue", user_id=2
    )
    await a.record_bot_chat_origin(newer)
    assert await a.latest_bot_chat_issue(conv) == "new-issue"