"""Room and message decode and contract tests."""

from __future__ import annotations

import datetime as dt
import os

import pytest
from sqlalchemy import text

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.repo.rooms import (
    RoomsRepo,
    decode_chat_message,
    decode_chat_messages_reversed,
)


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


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


def test_decode_chat_message_backfills_id_and_room_id() -> None:
    item = decode_chat_message("m1", "r1", b'{"text":"hi"}')
    assert item is not None and item.id == "m1" and item.room_id == "r1"

    item = decode_chat_message("m1", "r1", b'{"id":"keep","roomId":"room"}')
    assert item is not None and item.id == "keep" and item.room_id == "room"

    item = decode_chat_message("m1", "", b"{")
    assert item is None


def test_decode_chat_messages_reversed_flips_order_and_skips_bad_rows() -> None:
    rows = [
        {"id": "new", "room_id": "r", "payload": b"{}"},
        {"id": "bad", "room_id": "r", "payload": b"not json"},
        {"id": "old", "room_id": "r", "payload": b"{}"},
    ]
    got = decode_chat_messages_reversed(rows)
    assert [(item.id, item.room_id) for item in got] == [("old", "r"), ("new", "r")]
    assert decode_chat_messages_reversed([]) == []


async def _cleanup(store: repo.MysqlStore, room_ids: list[str]) -> None:
    async with store.engine.begin() as conn:
        for room_id in room_ids:
            await conn.execute(
                text("DELETE FROM chat_messages WHERE room_id = :id"), {"id": room_id}
            )
            await conn.execute(
                text("DELETE FROM chat_rooms WHERE id = :id"), {"id": room_id}
            )


def _stamp(value: dt.datetime) -> str:
    """Bind a DATETIME the way the repositories do."""
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


async def test_room_views_filters_signals_and_fallbacks(
    store: repo.MysqlStore,
) -> None:
    rooms = RoomsRepo(store.engine)
    room_id = repo.rand_text()
    base = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0) - dt.timedelta(
        hours=1
    )
    room = models.ChatRoom(
        id=room_id, project_id="platform", name="Coverage", created_by=7, created_at=base
    )
    await rooms.put_room(room)
    try:
        # The second write keeps creation time and backfills the omitted owner.
        await rooms.put_room(models.ChatRoom(id=room_id, name="Updated"))
        stored = await rooms.room(room_id)
        assert stored is not None
        assert stored.name == "Updated"
        assert stored.project_id == "platform"
        assert stored.created_by == 7
        assert stored.created_at == base

        assert [item.id for item in await rooms.rooms("platform")] == [room_id]
        assert [item.id for item in await rooms.rooms("")] == [room_id]
        assert await rooms.room("missing-room") is None
        assert await rooms.rooms("no-such-project") == []

        messages = [
            models.ChatMessage(
                id="m1", room_id=room_id, kind=constants.ChatKindText, body="main",
                created_at=base,
            ),
            models.ChatMessage(
                id="m2", room_id=room_id, kind=constants.ChatKindDispatch,
                run_id="run-live", body="dispatch", created_at=base + dt.timedelta(minutes=1),
            ),
            models.ChatMessage(
                id="m3", room_id=room_id, kind=constants.ChatKindApproval,
                node_id="gate", body="approve", created_at=base + dt.timedelta(minutes=2),
            ),
            models.ChatMessage(
                id="m4", room_id=room_id, kind=constants.ChatKindText, thread_id="thread-a",
                body="thread",
                attachments=[models.AssistantAttachment(id="attachment-a")],
                created_at=base + dt.timedelta(minutes=3),
            ),
            models.ChatMessage(
                id="m5", room_id=room_id, kind=constants.ChatKindDispatch,
                run_id="run-done", run_final="succeeded", lane=2,
                created_at=base + dt.timedelta(minutes=4),
            ),
        ]
        for message in messages:
            await rooms.put_message(message)

        assert await rooms.messages("", 2) == []
        page = await rooms.messages(room_id, 2)
        assert [item.id for item in page] == ["m4", "m5"]
        assert [item.id for item in await rooms.messages(room_id, -1)] == [
            "m1", "m2", "m3", "m4", "m5",
        ]
        assert [item.id for item in await rooms.messages(room_id, 500)] == [
            "m1", "m2", "m3", "m4", "m5",
        ]
        # m4 belongs to thread-a, so the main timeline holds the other four.
        assert [item.id for item in await rooms.timeline_messages(room_id, "", 0)] == [
            "m1", "m2", "m3", "m5",
        ]
        assert [item.id for item in await rooms.timeline_messages(room_id, "thread-a", 10)] == [
            "m4"
        ]
        assert await rooms.timeline_messages("", "", 10) == []

        dispatch = await rooms.dispatch_message(room_id, "run-live")
        assert dispatch is not None and dispatch.id == "m2"
        assert await rooms.dispatch_message("", "run-live") is None
        assert await rooms.dispatch_message(room_id, "missing") is None

        assert [item.id for item in await rooms.dispatch_messages(room_id)] == ["m2", "m5"]

        found = await rooms.message(room_id, "m3")
        assert found is not None and found.kind == constants.ChatKindApproval
        assert await rooms.message("other-room", "m3") is None
        again = await rooms.message(room_id, "m2")
        assert again is not None and again.id == "m2"

        attached = await rooms.message_with_attachment(room_id, "attachment-a")
        assert attached is not None and attached.id == "m4"
        assert await rooms.message_with_attachment(room_id, "%") is None

        assert await rooms.thread_message_counts(room_id) == {"thread-a": 1}

        signals = await rooms.room_signals([room_id])
        assert signals[room_id].pending_approvals == 1
        assert signals[room_id].live_runs == 1
        assert signals[room_id].lanes == 2
        assert signals[room_id].to_wire() == {
            "pendingApprovals": 1,
            "liveRuns": 1,
            "lanes": 2,
        }
        assert await rooms.room_signals([]) == {}

        # A room whose payload is broken is skipped; a payload without the
        # identity columns falls back to the row columns. MySQL JSON columns
        # reject malformed JSON at insert time, so the corrupted-row case is
        # only exercised on SQLite.
        async with store.engine.begin() as conn:
            if store.engine.dialect.name != "mysql":
                await conn.execute(
                    text(
                        "INSERT INTO chat_rooms (id, project_id, name, payload, created_at, "
                        "updated_at) VALUES (:id, 'platform', 'fallback', :payload, :now, :now)"
                    ),
                    {"id": room_id + "-bad", "payload": "{", "now": _stamp(base)},
                )
            await conn.execute(
                text(
                    "INSERT INTO chat_rooms (id, project_id, name, payload, created_at, "
                    "updated_at) VALUES (:id, 'platform', 'fallback', :payload, :now, :now)"
                ),
                {"id": room_id + "-fallback", "payload": "{}", "now": _stamp(base)},
            )
        listed = await rooms.rooms("platform")
        assert room_id + "-bad" not in [item.id for item in listed]
        fallback = [item for item in listed if item.id == room_id + "-fallback"]
        assert len(fallback) == 1
        assert fallback[0].project_id == "platform"
        assert fallback[0].name == "fallback"
        assert await rooms.room(room_id + "-bad") is None
    finally:
        await _cleanup(
            store, [room_id, room_id + "-bad", room_id + "-fallback"]
        )


async def test_message_attachment_scan_and_in_use(store: repo.MysqlStore) -> None:
    rooms = RoomsRepo(store.engine)
    room_id = repo.rand_text()
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
    await rooms.put_room(models.ChatRoom(id=room_id, project_id="platform", created_at=now))
    try:
        await rooms.put_message(
            models.ChatMessage(
                id="with-attachment",
                room_id=room_id,
                kind=constants.ChatKindText,
                attachments=[models.AssistantAttachment(id="att-1")],
                created_at=now,
            )
        )
        await rooms.put_message(
            models.ChatMessage(
                id="plain", room_id=room_id, kind=constants.ChatKindText, created_at=now
            )
        )
        # Ids with LIKE wildcards are rejected before the scan.
        for unsafe in ("att%", "att_1", "att\\1"):
            assert await rooms.message_with_attachment(room_id, unsafe) is None
        assert await rooms.message_with_attachment(room_id, "") is None

        found = await rooms.message_with_attachment(room_id, "att-1")
        assert found is not None and found.id == "with-attachment"
        assert await rooms.message_with_attachment(room_id, "att-2") is None

        assert await rooms.room_attachments_in_use(["att-1", "att-2"]) == {"att-1": True}
        assert await rooms.room_attachments_in_use([]) == {}
    finally:
        await _cleanup(store, [room_id])