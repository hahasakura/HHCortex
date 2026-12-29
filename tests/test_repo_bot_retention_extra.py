"""Also covers the clarification/chat-origin retention categories added to the shared retention result."""

from __future__ import annotations

import datetime as dt
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import bot_clarify, constants, models
from hhcortex.repo import bot_retention as retention
from hhcortex.repo._db import time_ptr, utc_now
from hhcortex.repo.assistant import AssistantRepo
from hhcortex.repo.bot_chat import bot_issue_origin_id
from hhcortex.repo.bot_interactions import (
    BotRetentionPolicy,
    BotRetentionResult,
)
from hhcortex.repo.bot_pending_drafts import (
    BOT_DRAFT_CANCELLED,
    BOT_DRAFT_EXECUTED,
    BOT_DRAFT_EXPIRED,
    BOT_DRAFT_NEEDS_REVIEW,
    BOT_DRAFT_PENDING,
)
from hhcortex.repo.bot_retention import (
    BOT_NATIVE_CLEANUP_ERROR,
    BOT_NATIVE_CLEANUP_MISSING,
    BOT_NATIVE_CLEANUP_REMOVED,
    BOT_NATIVE_CLEANUP_UNSUPPORTED,
    BotNativeCleanupResult,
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
        # SQLite gets a fresh store per test; keep the shared disposable MySQL
        # database equally isolated for retention counts and due-job queries.
        async with st.engine.begin() as conn:
            for table in (
                "bot_pending_drafts",
                "bot_native_sessions",
                "bot_clarify_sessions",
                "bot_chat_origins",
            ):
                await conn.execute(text(f"DELETE FROM {table}"))
    try:
        yield st
    finally:
        if request.param == "mysql":
            async with st.engine.begin() as conn:
                for table in (
                    "bot_pending_drafts",
                    "bot_native_sessions",
                    "bot_clarify_sessions",
                    "bot_chat_origins",
                ):
                    await conn.execute(text(f"DELETE FROM {table}"))
        await st.close()


def _repo(store: repo.MysqlStore) -> BotRepo:
    return BotRepo(
        store.engine, users=store.users, notifications=store.notifications
    )


async def _exec(store: repo.MysqlStore, sql: str, **params: object) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(text(sql), params)


async def _insert_draft(
    store: repo.MysqlStore,
    row_id: str,
    *,
    status: str,
    at: dt.datetime,
    expires_at: dt.datetime,
    config_id: str = "cfg",
    drafts: str = '[{"tool":"issues_save"}]',
    summary: str = "1. 保存需求",
) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_pending_drafts (id, config_id, identity_scope, "
                "sender_id, project_id, user_id, interaction_id, summary, drafts, "
                "params_hash, status, exec_key, result, reason, expires_at, "
                "created_at, updated_at, executed_at, body_purged_at, "
                "sop_options, sop_choice, repo_choice) VALUES (:id, :config, '', "
                "'', '', 1, '', :summary, :drafts, '', :status, '', '', '', "
                ":expires_at, :created_at, :updated_at, NULL, NULL, '', '', '')"
            ),
            {
                "id": row_id,
                "config": config_id,
                "summary": summary,
                "drafts": drafts,
                "status": status,
                "expires_at": time_ptr(expires_at),
                "created_at": time_ptr(at),
                "updated_at": time_ptr(at),
            },
        )


async def _insert_native(
    store: repo.MysqlStore,
    row_id: str,
    *,
    status: str,
    cleanup: str,
    at: dt.datetime,
    config_id: str = "cfg",
    user_id: int = 1,
    requested: str | None = None,
    native: str | None = None,
    cleanup_detail: str = "",
    log_path: str = "",
    cleaned_at: dt.datetime | None = None,
) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_native_sessions (id, config_id, project_id, "
                "user_id, conversation_id, bot_session_id, interaction_id, engine, "
                "requested_session_id, native_session_id, storage_scope, log_path, "
                "status, cleanup_status, cleanup_detail, created_at, finished_at, "
                "cleaned_at) VALUES (:id, :config, '', :user_id, '', '', '', "
                "'codebuddy', :requested, :native, 'assistant-cli-home', :log_path, "
                ":status, :cleanup, :cleanup_detail, :created_at, :finished_at, "
                ":cleaned_at)"
            ),
            {
                "id": row_id,
                "config": config_id,
                "user_id": user_id,
                "requested": requested if requested is not None else f"req-{row_id}",
                "native": native if native is not None else f"nat-{row_id}",
                "log_path": log_path,
                "status": status,
                "cleanup": cleanup,
                "cleanup_detail": cleanup_detail,
                "created_at": time_ptr(at),
                "finished_at": time_ptr(at),
                "cleaned_at": time_ptr(cleaned_at),
            },
        )


async def _insert_clarify(
    store: repo.MysqlStore,
    row_id: str,
    *,
    status: str,
    at: dt.datetime,
    payload: str = '{"summary":"结论"}',
    issue_id: str = "issue",
    conversation_id: str = "conv",
) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_clarify_sessions (id, config_id, project_id, "
                "conversation_id, issue_id, chat_type, chat_id, starter_sender, "
                "starter_user_id, status, round, payload, last_answer_at, "
                "last_activity_at, version, created_at, updated_at) VALUES "
                "(:id, 'cfg', 'p', :conv, :issue, 'group', 'oc', 'ou', 1, "
                ":status, 1, :payload, NULL, :at, 1, :at, :at)"
            ),
            {
                "id": row_id,
                "conv": conversation_id,
                "issue": issue_id,
                "status": status,
                "payload": payload,
                "at": time_ptr(at),
            },
        )


def _policy() -> BotRetentionPolicy:
    day = dt.timedelta(days=1)
    return BotRetentionPolicy(body=90 * day, record=180 * day, batch=2, batches=5)


async def test_bot_chat_retention_purge(store: repo.MysqlStore) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    day = dt.timedelta(days=1)
    suffix = repo.rand_text()

    def ident(name: str) -> str:
        return f"{name}-{suffix}"

    # Drafts seeded at known ages.
    await _insert_draft(
        store,
        ident("g-pending-expired"),
        status=BOT_DRAFT_PENDING,
        at=now - 2 * day,
        expires_at=now - 2 * day + dt.timedelta(minutes=30),
        config_id=ident("cfg"),
    )
    await _insert_draft(
        store,
        ident("g-body-old"),
        status=BOT_DRAFT_EXECUTED,
        at=now - 100 * day,
        expires_at=now - 100 * day + dt.timedelta(minutes=30),
        config_id=ident("cfg"),
    )
    await _insert_draft(
        store,
        ident("g-old"),
        status=BOT_DRAFT_CANCELLED,
        at=now - 200 * day,
        expires_at=now - 200 * day + dt.timedelta(minutes=30),
        config_id=ident("cfg"),
    )
    await _insert_draft(
        store,
        ident("g-review"),
        status=BOT_DRAFT_NEEDS_REVIEW,
        at=now - 400 * day,
        expires_at=now - 400 * day + dt.timedelta(minutes=30),
        config_id=ident("cfg"),
    )
    await _insert_draft(
        store,
        ident("g-live"),
        status=BOT_DRAFT_PENDING,
        at=now,
        expires_at=now + dt.timedelta(minutes=10),
        config_id=ident("cfg"),
    )

    # Native session mappings.
    await _insert_native(
        store,
        ident("n-removed-old"),
        status="completed",
        cleanup=BOT_NATIVE_CLEANUP_REMOVED,
        at=now - 200 * day,
        config_id=ident("cfg"),
    )
    await _insert_native(
        store,
        ident("n-error-old"),
        status="completed",
        cleanup=BOT_NATIVE_CLEANUP_ERROR,
        at=now - 200 * day,
        config_id=ident("cfg"),
    )
    await _insert_native(
        store,
        ident("n-pending-old"),
        status="completed",
        cleanup="",
        at=now - 200 * day,
        config_id=ident("cfg"),
    )
    # Unfinished mapping stays regardless of age.
    await _insert_native(
        store,
        ident("n-running-old"),
        status="started",
        cleanup=BOT_NATIVE_CLEANUP_REMOVED,
        at=now - 400 * day,
        config_id=ident("cfg"),
    )

    # Clarification sessions.
    await _insert_clarify(
        store,
        ident("clarify-body-old"),
        status=constants.BotClarifySaved,
        at=now - 100 * day,
        issue_id=ident("i-body-old"),
        conversation_id=ident("conv-body-old"),
    )
    await _insert_clarify(
        store,
        ident("clarify-old"),
        status=constants.BotClarifyEnded,
        at=now - 200 * day,
        issue_id=ident("i-old"),
        conversation_id=ident("conv-old"),
    )
    await _insert_clarify(
        store,
        ident("clarify-open"),
        status=constants.BotClarifyAsking,
        at=now - 400 * day,
        issue_id=ident("i-open"),
        conversation_id=ident("conv-open"),
    )
    await _insert_clarify(
        store,
        ident("clarify-fresh"),
        status=constants.BotClarifySaved,
        at=now - 10 * day,
        issue_id=ident("i-fresh"),
        conversation_id=ident("conv-fresh"),
    )

    # Chat origins.
    old_origin = models.BotChatOrigin(
        config_id=ident("cfg"),
        project_id="p",
        conversation_id=ident("conv-origin"),
        run_id=ident("run-old"),
    )
    await a.record_bot_chat_origin(old_origin)
    fresh_origin = models.BotChatOrigin(
        config_id=ident("cfg"),
        project_id="p",
        conversation_id=ident("conv-origin"),
        issue_id=ident("issue-fresh"),
    )
    await a.record_bot_chat_origin(fresh_origin)
    old_origin_id = hex_sha256("run\x00" + ident("run-old"))
    await _exec(
        store,
        "UPDATE bot_chat_origins SET created_at = :at WHERE id = :id",
        at=time_ptr(now - 200 * day),
        id=old_origin_id,
    )
    await _exec(
        store,
        "UPDATE bot_chat_origins SET created_at = :at WHERE id = :id",
        at=time_ptr(now - 10 * day),
        id=bot_issue_origin_id(ident("conv-origin"), ident("issue-fresh")),
    )

    result = await a.purge_bot_chat_records(now, _policy())
    assert result.drafts_expired >= 1, result
    assert result.draft_bodies >= 1, result
    assert result.drafts >= 1, result
    assert result.native_mappings >= 1, result
    assert result.clarify_bodies == 2, result
    assert result.clarify_sessions == 1, result
    assert result.chat_origins == 1, result
    assert result.interactions == 0 and result.deliveries == 0

    # Aggregation helpers accumulate totals and combine results.
    combined = BotRetentionResult()
    combined.add(result)
    assert combined.total() == result.total()

    # Expired pending draft.
    expired = await a.bot_pending_draft(ident("g-pending-expired"), now)
    assert expired.status == BOT_DRAFT_EXPIRED
    # Body purged, row kept, updated_at not moved.
    body = await a.bot_pending_draft(ident("g-body-old"), now)
    assert body.drafts == "" and body.summary == ""
    assert body.status == BOT_DRAFT_EXECUTED
    assert body.updated_at is not None and body.updated_at < now - 99 * day
    async with store.engine.connect() as conn:
        purged_at = (
            await conn.execute(
                text(
                    "SELECT body_purged_at FROM bot_pending_drafts WHERE id = :id"
                ),
                {"id": ident("g-body-old")},
            )
        ).scalar()
    assert purged_at is not None
    # Old draft deleted.
    with pytest.raises(LookupError):
        await a.bot_pending_draft(ident("g-old"), now)
    # needs_review draft untouched.
    review = await a.bot_pending_draft(ident("g-review"), now)
    assert review.drafts != ""
    # Live draft untouched.
    live = await a.bot_pending_draft(ident("g-live"), now)
    assert live.status == BOT_DRAFT_PENDING and live.drafts != ""

    # Native mappings left: error, pending and running rows.
    async with store.engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT id FROM bot_native_sessions WHERE config_id = :cfg "
                    "ORDER BY id"
                ),
                {"cfg": ident("cfg")},
            )
        ).fetchall()
    left = sorted(str(row[0]) for row in rows)
    assert left == sorted(
        [
            ident("n-error-old"),
            ident("n-pending-old"),
            ident("n-running-old"),
        ]
    )
    due = await a.due_bot_native_cleanups(now - 90 * day, 100)
    due_ids = {item.id for item in due}
    assert ident("n-error-old") in due_ids
    assert ident("n-pending-old") in due_ids
    assert ident("n-removed-old") not in due_ids

    # Clarifications: body of old finished sessions erased, old row deleted,
    # open and fresh ones intact.
    kept_body = await a.bot_clarify_session(ident("clarify-body-old"))
    assert kept_body.status == constants.BotClarifySaved
    assert kept_body.summary == "" and kept_body.round_message == ""
    with pytest.raises(LookupError):
        await a.bot_clarify_session(ident("clarify-old"))
    open_sess = await a.bot_clarify_session(ident("clarify-open"))
    assert open_sess.summary == "结论"
    fresh_sess = await a.bot_clarify_session(ident("clarify-fresh"))
    assert fresh_sess.summary == "结论"

    # Origins: old run origin deleted, fresh issue origin kept.
    assert await a.bot_run_origin(ident("run-old")) is None
    assert await a.bot_run_origin(ident("run-fresh")) is None
    async with store.engine.connect() as conn:
        origins = (
            await conn.execute(
                text(
                    "SELECT issue_id FROM bot_chat_origins "
                    "WHERE conversation_id = :conv"
                ),
                {"conv": ident("conv-origin")},
            )
        ).fetchall()
    assert [str(row[0]) for row in origins] == [ident("issue-fresh")]


async def test_bot_retention_second_run_is_idempotent(store: repo.MysqlStore) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    day = dt.timedelta(days=1)
    await _insert_draft(
        store,
        f"old-{repo.rand_text()}",
        status=BOT_DRAFT_CANCELLED,
        at=now - 200 * day,
        expires_at=now - 200 * day + dt.timedelta(minutes=30),
    )
    first = await a.purge_bot_chat_records(now, _policy())
    assert first.total() >= 2
    second = await a.purge_bot_chat_records(now, _policy())
    assert second.total() == 0

    empty = await a.purge_bot_chat_records(
        now, BotRetentionPolicy(body=dt.timedelta(0), record=dt.timedelta(0))
    )
    assert empty.total() == 0


async def test_due_bot_native_cleanups_skips_shared_sessions(
    store: repo.MysqlStore,
) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    day = dt.timedelta(days=1)
    old = now - 100 * day
    recent = now - dt.timedelta(hours=1)
    await _insert_native(
        store,
        "a",
        user_id=1,
        requested="shared-req",
        native="nat-a",
        status="completed",
        cleanup="",
        at=old,
    )
    await _insert_native(
        store,
        "b",
        user_id=1,
        requested="shared-req",
        native="nat-b",
        status="completed",
        cleanup="",
        at=recent,
    )
    await _insert_native(
        store,
        "c",
        user_id=1,
        requested="own-req",
        native="nat-c",
        status="completed",
        cleanup="",
        at=old,
    )
    # d is unfinished (no finished_at); e shares its requested session and is
    # old, but must wait until d is finished too.
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO bot_native_sessions (id, config_id, project_id, "
                "user_id, conversation_id, bot_session_id, interaction_id, engine, "
                "requested_session_id, native_session_id, storage_scope, log_path, "
                "status, cleanup_status, cleanup_detail, created_at, finished_at, "
                "cleaned_at) VALUES ('d', '', '', 1, '', '', '', 'codebuddy', "
                "'run-req', '', 'assistant-cli-home', '', 'started', '', '', "
                ":at, NULL, NULL)"
            ),
            {"at": time_ptr(old)},
        )
    await _insert_native(
        store,
        "e",
        user_id=1,
        requested="run-req",
        native="nat-e",
        status="failed",
        cleanup="",
        at=old,
    )

    due = await a.due_bot_native_cleanups(now - 90 * day, 10)
    assert [item.id for item in due] == ["c"]
    item = due[0]
    assert item.engine == "codebuddy"
    assert item.storage_scope == "assistant-cli-home"
    assert item.user_id == 1
    assert item.requested_session_id == "own-req"
    assert item.native_id == "nat-c"
    assert item.finished_at is not None

    await a.record_bot_native_cleanup(
        BotNativeCleanupResult(
            id="c",
            status=BOT_NATIVE_CLEANUP_REMOVED,
            paths=[".codebuddy/projects/x/own-req.jsonl"],
        ),
        now,
    )
    status, paths, _ = await a.bot_native_cleanup_state("c")
    assert status == BOT_NATIVE_CLEANUP_REMOVED
    assert paths == ".codebuddy/projects/x/own-req.jsonl"

    # A settled mapping is not overwritten by a late duplicate run.
    await a.record_bot_native_cleanup(
        BotNativeCleanupResult(
            id="c", status=BOT_NATIVE_CLEANUP_ERROR, detail="late"
        ),
        now,
    )
    status, paths, detail = await a.bot_native_cleanup_state("c")
    assert status == BOT_NATIVE_CLEANUP_REMOVED
    assert paths == ".codebuddy/projects/x/own-req.jsonl"
    assert detail == ""

    # A settled mapping is no longer due.
    due = await a.due_bot_native_cleanups(now - 90 * day, 10)
    assert all(item.id != "c" for item in due)

    # A failed mapping is retried and its state replaced by the new outcome.
    await a.record_bot_native_cleanup(
        BotNativeCleanupResult(
            id="a", status=BOT_NATIVE_CLEANUP_ERROR, detail="d" * 300
        ),
        now,
    )
    status, _, detail = await a.bot_native_cleanup_state("a")
    assert status == BOT_NATIVE_CLEANUP_ERROR
    assert detail == "d" * 120
    await a.record_bot_native_cleanup(
        BotNativeCleanupResult(id="a", status=BOT_NATIVE_CLEANUP_MISSING), now
    )
    status, _, detail = await a.bot_native_cleanup_state("a")
    assert status == BOT_NATIVE_CLEANUP_MISSING and detail == ""

    with pytest.raises(LookupError):
        await a.bot_native_cleanup_state("no-such-mapping")


async def test_record_bot_native_cleanup_clips_paths_and_sets_time(
    store: repo.MysqlStore,
) -> None:
    a = _repo(store)
    now = utc_now().replace(microsecond=0)
    await _insert_native(
        store,
        "long-paths",
        status="completed",
        cleanup=BOT_NATIVE_CLEANUP_ERROR,
        at=now - 2 * dt.timedelta(days=1),
    )
    paths = [f".codebuddy/projects/very-long-workspace-name-{i:03d}/session.jsonl" for i in range(20)]
    joined = "\n".join(paths)
    assert len(joined) > 512
    await a.record_bot_native_cleanup(
        BotNativeCleanupResult(
            id="long-paths",
            status=BOT_NATIVE_CLEANUP_UNSUPPORTED,
            paths=paths,
            detail="未知的存储范围：x",
        ),
        now,
    )
    status, stored_paths, detail = await a.bot_native_cleanup_state("long-paths")
    assert status == BOT_NATIVE_CLEANUP_UNSUPPORTED
    assert len(stored_paths) == 512 and stored_paths.endswith("...")
    assert stored_paths == joined[:509] + "..."
    assert detail == "未知的存储范围：x"
    async with store.engine.connect() as conn:
        cleaned_at = (
            await conn.execute(
                text(
                    "SELECT cleaned_at FROM bot_native_sessions WHERE id = :id"
                ),
                {"id": "long-paths"},
            )
        ).scalar()
    assert cleaned_at is not None

    # Settled states (missing/unsupported) are not overwritten either.
    await a.record_bot_native_cleanup(
        BotNativeCleanupResult(
            id="long-paths", status=BOT_NATIVE_CLEANUP_REMOVED
        ),
        now,
    )
    status, _, _ = await a.bot_native_cleanup_state("long-paths")
    assert status == BOT_NATIVE_CLEANUP_UNSUPPORTED


async def test_bot_retention_policy_normalized() -> None:
    p = BotRetentionPolicy().normalized()
    assert p.batch == 1000 and p.batches == 10
    custom = BotRetentionPolicy(
        body=dt.timedelta(days=1), record=dt.timedelta(days=2), batch=2, batches=5
    ).normalized()
    assert custom.batch == 2 and custom.batches == 5
    assert retention.BOT_NATIVE_CLEANUP_REMOVED == "removed"
    assert retention.BOT_NATIVE_CLEANUP_MISSING == "missing"
    assert retention.BOT_NATIVE_CLEANUP_ERROR == "error"
    assert retention.BOT_NATIVE_CLEANUP_UNSUPPORTED == "unsupported"
    assert bot_clarify.bot_clarify_active(constants.BotClarifyAnalyzing)
    assert not bot_clarify.bot_clarify_active(constants.BotClarifyEnded)