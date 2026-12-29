"""Bot native session and pending-draft state machine tests."""

from __future__ import annotations

import asyncio
import datetime as dt
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import models
from hhcortex.domain.constants import BotDraftDefaultSOP
from hhcortex.domain.models import BotDraftSOP, BotDraftSOPOption
from hhcortex.repo import bot_pending_drafts as drafts
from hhcortex.repo._db import time_ptr, utc_now
from hhcortex.repo.assistant import AssistantRepo
from hhcortex.repo.bot_native_sessions import BotNativeSession
from hhcortex.repo.bot_pending_drafts import (
    BOT_DRAFT_CANCELLED,
    BOT_DRAFT_EXECUTED,
    BOT_DRAFT_EXECUTING,
    BOT_DRAFT_EXPIRED,
    BOT_DRAFT_FAILED,
    BOT_DRAFT_NEEDS_REVIEW,
    BOT_DRAFT_PENDING,
    BOT_DRAFT_TTL,
    BotDraftNotPendingError,
    bot_draft_hash,
    cancel_bot_drafts_where,
)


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


def _sop() -> BotDraftSOP:
    return BotDraftSOP(
        index=0,
        workflow_id="wf-dev",
        default_name="研发交付",
        workflows=[
            BotDraftSOPOption(id="wf-dev", name="研发交付"),
            BotDraftSOPOption(id="wf-fix", name="缺陷修复"),
        ],
        repository_id="repo-main",
        default_repository_name="lf-loop-sandbox",
        repositories=[
            BotDraftSOPOption(id="repo-main", name="lf-loop-sandbox"),
            BotDraftSOPOption(id="repo-web", name="web-console"),
        ],
    )


# --- native sessions -------------------------------------------------------


async def test_bot_native_session_start_finish_and_list(store: repo.MysqlStore) -> None:
    a = _repo(store)
    suffix = repo.rand_text()
    interaction = f"inter-{suffix}"
    first = await a.start_bot_native_session(
        BotNativeSession(
            config_id="cfg",
            project_id="p",
            conversation_id="conv",
            bot_session_id="bs",
            interaction_id=interaction,
            user_id=3,
            engine="codebuddy",
            requested_session_id="req-1",
            storage_scope="assistant-cli-home",
        )
    )
    assert first.startswith("bns-") and len(first) == 4 + 24

    assert await a.finish_bot_native_session(first, "nat-1", "completed") == first
    returned = await a.finish_bot_native_session(first, "nat-2", "failed")
    assert returned != first and returned.startswith("bns-")
    # The original mapping keeps its native session; a new row records the
    # different one the CLI reported.
    native, labels = await a.bot_native_sessions(interaction)
    assert len(native) == 2
    assert labels == ["nat-1|completed", "nat-2|failed"]
    assert native[0].config_id == "cfg" and native[0].user_id == 3
    assert native[0].engine == "codebuddy"
    assert native[0].requested_session_id == "req-1"
    assert native[0].storage_scope == "assistant-cli-home"
    assert native[0].conversation_id == "conv" and native[0].bot_session_id == "bs"
    assert native[1].interaction_id == interaction

    # Same native session updates the row in place.
    other = await a.start_bot_native_session(
        BotNativeSession(config_id="cfg", interaction_id=f"other-{suffix}")
    )
    assert await a.finish_bot_native_session(other, "nat-same", "failed") == other
    assert await a.finish_bot_native_session(other, "nat-same", "completed") == other
    async with store.engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT native_session_id, status, finished_at "
                    "FROM bot_native_sessions WHERE id = :id"
                ),
                {"id": other},
            )
        ).mappings().one()
    assert row["native_session_id"] == "nat-same" and row["status"] == "completed"
    assert row["finished_at"] is not None

    # A finish without a reported native ID keeps the recorded one.
    third = await a.start_bot_native_session(
        BotNativeSession(config_id="cfg", interaction_id=interaction)
    )
    await a.finish_bot_native_session(third, "nat-third", "completed")
    await a.finish_bot_native_session(third, "", "interrupted")
    native, labels = await a.bot_native_sessions(interaction)
    assert labels[-1] == "nat-third|interrupted"

    with pytest.raises(LookupError):
        await a.finish_bot_native_session("missing-bns", "x", "completed")


# --- pending drafts --------------------------------------------------------


async def test_bot_pending_draft_state_machine(store: repo.MysqlStore) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    d = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id="c",
            identity_scope="c",
            sender_id="u",
            project_id="p",
            user_id=7,
            summary="1. x",
            drafts='[{"tool":"issues_save"}]',
        ),
        now,
    )
    assert d.id != "" and d.status == BOT_DRAFT_PENDING and d.exec_key != ""
    assert d.expires_at == now + BOT_DRAFT_TTL
    assert d.created_at == now and d.updated_at == now

    with pytest.raises(LookupError):
        await a.begin_bot_pending_draft(d.id, 8, now)

    begun = await a.begin_bot_pending_draft(d.id, 7, now)
    assert begun.status == BOT_DRAFT_EXECUTING and begun.updated_at == now

    with pytest.raises(BotDraftNotPendingError) as caught:
        await a.begin_bot_pending_draft(d.id, 7, now)
    assert caught.value.draft is not None
    assert caught.value.draft.status == BOT_DRAFT_EXECUTING

    # Concurrent confirmations: exactly one moves the draft to executing.
    c = await a.create_bot_pending_draft(
        models.BotPendingDraft(config_id="c", user_id=7, drafts="[]"), now
    )

    async def begin() -> str:
        try:
            await a.begin_bot_pending_draft(c.id, 7, now)
            return "ok"
        except BotDraftNotPendingError:
            return "not_pending"

    results = await asyncio.gather(*(begin() for _ in range(8)))
    assert results.count("ok") == 1

    # Interrupted while executing: reported for review, never re-run.
    stale = await a.bot_pending_draft(d.id, now + dt.timedelta(minutes=11))
    assert stale.status == BOT_DRAFT_NEEDS_REVIEW
    with pytest.raises(BotDraftNotPendingError):
        await a.begin_bot_pending_draft(d.id, 7, now + dt.timedelta(minutes=12))

    # Expiry.
    e = await a.create_bot_pending_draft(
        models.BotPendingDraft(config_id="c", user_id=7, drafts="[]"), now
    )
    with pytest.raises(BotDraftNotPendingError) as caught_expired:
        await a.begin_bot_pending_draft(e.id, 7, now + BOT_DRAFT_TTL)
    assert caught_expired.value.draft.status == BOT_DRAFT_EXPIRED
    assert caught_expired.value.draft.reason == "草稿已过期"

    # Tampered frozen parameters are refused.
    tampered = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id="c", user_id=7, drafts='[{"tool":"issues_save"}]'
        ),
        now,
    )
    async with store.engine.begin() as conn:
        await conn.execute(
            text("UPDATE bot_pending_drafts SET drafts = :d WHERE id = :id"),
            {"d": '[{"tool":"projects_delete"}]', "id": tampered.id},
        )
    with pytest.raises(BotDraftNotPendingError) as caught_tampered:
        await a.begin_bot_pending_draft(tampered.id, 7, now)
    assert caught_tampered.value.draft.status == BOT_DRAFT_CANCELLED
    assert caught_tampered.value.draft.reason == "草稿参数校验失败，已停止执行"


async def test_bot_pending_draft_lazy_expiry_finish_and_cancel(
    store: repo.MysqlStore,
) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    base = models.BotPendingDraft(
        config_id="c", sender_id="u", user_id=7, drafts="[]", summary="s"
    )
    d = await a.create_bot_pending_draft(base, now)
    # Lazy expiry on read.
    expired = await a.bot_pending_draft(d.id, now + BOT_DRAFT_TTL)
    assert expired.status == BOT_DRAFT_EXPIRED and expired.reason == "草稿已过期"
    async with store.engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT status, reason, updated_at FROM bot_pending_drafts "
                    "WHERE id = :id"
                ),
                {"id": d.id},
            )
        ).mappings().one()
    assert row["status"] == BOT_DRAFT_EXPIRED and row["reason"] == "草稿已过期"

    # Finish records the outcome only for an executing draft.
    executing = await a.create_bot_pending_draft(base, now)
    await a.begin_bot_pending_draft(executing.id, 7, now)
    await a.finish_bot_pending_draft(
        executing.id, BOT_DRAFT_EXECUTED, "ok", now + dt.timedelta(seconds=5)
    )
    done = await a.bot_pending_draft(executing.id, now)
    assert done.status == BOT_DRAFT_EXECUTED and done.result == "ok"
    assert done.executed_at == now + dt.timedelta(seconds=5)
    # A second finish cannot restart a finished draft.
    await a.finish_bot_pending_draft(executing.id, BOT_DRAFT_FAILED, "no", now)
    assert (await a.bot_pending_draft(executing.id, now)).status == BOT_DRAFT_EXECUTED

    # Cancel only by the bound user on a pending draft; the reason is clipped.
    cancel_target = await a.create_bot_pending_draft(base, now)
    with pytest.raises(BotDraftNotPendingError):
        await a.cancel_bot_pending_draft(cancel_target.id, 8, "wrong user", now)
    long_reason = "因" * 200
    await a.cancel_bot_pending_draft(cancel_target.id, 7, long_reason, now)
    cancelled = await a.bot_pending_draft(cancel_target.id, now)
    assert cancelled.status == BOT_DRAFT_CANCELLED
    assert cancelled.reason == "因" * 120
    with pytest.raises(BotDraftNotPendingError):
        await a.cancel_bot_pending_draft(cancel_target.id, 7, "again", now)

    # A missing draft updates no row, like any other non-pending draft.
    with pytest.raises(BotDraftNotPendingError):
        await a.cancel_bot_pending_draft("missing-draft", 7, "x", now)

    # Lookup of a missing draft raises LookupError.
    with pytest.raises(LookupError):
        await a.bot_pending_draft("missing-draft", now)


async def test_bot_pending_draft_for_interaction(store: repo.MysqlStore) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    suffix = repo.rand_text()
    interaction = f"inter-{suffix}"
    assert await a.bot_pending_draft_for_interaction("") is None
    assert await a.bot_pending_draft_for_interaction(interaction) is None
    first = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id="c", user_id=7, interaction_id=interaction, drafts="[]"
        ),
        now,
    )
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE bot_pending_drafts SET created_at = :at WHERE id = :id"
            ),
            {"at": "2021-01-01 00:00:00.000000", "id": first.id},
        )
    second = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id="c", user_id=7, interaction_id=interaction, drafts="[]"
        ),
        now,
    )
    found = await a.bot_pending_draft_for_interaction(interaction)
    assert found is not None and found.id == second.id
    await a.cancel_bot_pending_draft(second.id, 7, "x", now)
    found = await a.bot_pending_draft_for_interaction(interaction)
    assert found is not None and found.id == first.id


async def test_bot_pending_draft_sop_choice_and_repository(store: repo.MysqlStore) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    sop = _sop()
    d = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id="c",
            sender_id="u",
            user_id=7,
            drafts="[]",
            summary="1. 保存需求",
            sop=sop,
        ),
        now,
    )
    assert d.sop is not None
    assert d.sop.workflow_id == "wf-dev"
    assert d.sop.default_name == "研发交付"
    assert [w.id for w in d.sop.workflows] == ["wf-dev", "wf-fix"]
    assert d.sop.default_repository_name == "lf-loop-sandbox"
    assert [r.id for r in d.sop.repositories] == ["repo-main", "repo-web"]

    # Choice: offered LOOP or the default; other config/sender/value refused.
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_choice(d.id, "other", "u", "wf-fix", now)
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_choice(d.id, "c", "someone-else", "wf-fix", now)
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_choice(d.id, "c", "u", "wf-other", now)
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_choice(
            d.id, "c", "u", "wf-fix", now + BOT_DRAFT_TTL
        )
    picked = await a.set_bot_pending_draft_choice(d.id, "c", "u", "wf-fix", now)
    assert picked.choice == "wf-fix"
    loaded = await a.bot_pending_draft(d.id, now)
    assert loaded.choice == "wf-fix"
    default_pick = await a.set_bot_pending_draft_choice(
        d.id, "c", "u", BotDraftDefaultSOP, now
    )
    assert default_pick.choice == BotDraftDefaultSOP

    # Repository choice.
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_repository(d.id, "c", "u", "repo-other", now)
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_repository(
            d.id, "c", "someone-else", "repo-web", now
        )
    repo_pick = await a.set_bot_pending_draft_repository(d.id, "c", "u", "repo-web", now)
    assert repo_pick.repo_choice == "repo-web"
    loaded = await a.bot_pending_draft(d.id, now)
    assert loaded.repo_choice == "repo-web"
    # The choice survives an executing transition (the card's confirm button).
    await a.begin_bot_pending_draft(d.id, 7, now)
    loaded = await a.bot_pending_draft(d.id, now)
    assert loaded.choice == BotDraftDefaultSOP and loaded.repo_choice == "repo-web"
    # Once executing, choices cannot change.
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_choice(d.id, "c", "u", "wf-dev", now)
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_repository(d.id, "c", "u", "repo-main", now)

    # A draft without SOP options accepts no choice.
    plain = await a.create_bot_pending_draft(
        models.BotPendingDraft(config_id="c", sender_id="u", user_id=7, drafts="[]"),
        now,
    )
    assert plain.sop is None
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_choice(plain.id, "c", "u", "wf-dev", now)
    with pytest.raises(BotDraftNotPendingError):
        await a.set_bot_pending_draft_repository(plain.id, "c", "u", "repo-web", now)


async def test_bot_pending_draft_bad_sop_options_ignored(store: repo.MysqlStore) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    d = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id="c", sender_id="u", user_id=7, drafts="[]", sop=_sop()
        ),
        now,
    )
    async with store.engine.begin() as conn:
        await conn.execute(
            text("UPDATE bot_pending_drafts SET sop_options = :o WHERE id = :id"),
            {"o": "{bad-json", "id": d.id},
        )
    loaded = await a.bot_pending_draft(d.id, now)
    assert loaded.sop is None


async def test_cancel_bot_drafts_where_helper(store: repo.MysqlStore) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    suffix = repo.rand_text()
    config = f"cfg-{suffix}"
    pending = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id=config, sender_id="u", user_id=7, drafts="[]"
        ),
        now,
    )
    executing = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id=config, sender_id="u", user_id=7, drafts="[]"
        ),
        now,
    )
    await a.begin_bot_pending_draft(executing.id, 7, now)
    other = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id=f"other-{suffix}", sender_id="u", user_id=7, drafts="[]"
        ),
        now,
    )
    async with store.engine.begin() as conn:
        await cancel_bot_drafts_where(
            conn,
            "机器人被停用",
            "config_id = :config",
            {"config": config},
        )
    assert (await a.bot_pending_draft(pending.id, now)).status == BOT_DRAFT_CANCELLED
    cancelled = await a.bot_pending_draft(pending.id, now)
    assert cancelled.reason == "机器人被停用"
    assert (await a.bot_pending_draft(executing.id, now)).status == BOT_DRAFT_EXECUTING
    assert (await a.bot_pending_draft(other.id, now)).status == BOT_DRAFT_PENDING

    # The users repo shares the same semantics for unbinding (scoped by the
    # binding's identity scope and sender).
    bound = await a.create_bot_pending_draft(
        models.BotPendingDraft(
            config_id=config,
            identity_scope=suffix,
            sender_id="u",
            user_id=7,
            drafts="[]",
        ),
        now,
    )
    binding_id = f"binding-{suffix}"
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_user_bindings (id, bot_id, config_id, channel, "
                "guide_count, sender_id, sender_name, user_id, created_at, updated_at) "
                "VALUES (:id, :bot, :config, '', 0, 'u', '', 7, :now, :now)"
            ),
            {
                "id": binding_id,
                "bot": suffix,
                "config": config,
                "now": time_ptr(now),
            },
        )
    await store.users.revoke_bot_user_binding(binding_id, 7, now)
    assert (await a.bot_pending_draft(bound.id, now)).status == BOT_DRAFT_CANCELLED
    assert (await a.bot_pending_draft(other.id, now)).status == BOT_DRAFT_PENDING


async def test_bot_draft_hash_value() -> None:
    assert bot_draft_hash("[]") == bot_draft_hash("[]")
    assert bot_draft_hash("[]") != bot_draft_hash("[1]")
    assert len(bot_draft_hash("x")) == 64
    assert drafts.BOT_DRAFT_TTL == dt.timedelta(minutes=30)