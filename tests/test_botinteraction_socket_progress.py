"""Bot interaction socket, frame-key and progress tests."""

from __future__ import annotations

import asyncio
import json

import pytest
from test_botinteraction_support import FakeWS, auto_ack

from hhcortex.botinteraction import socket as socket_mod
from hhcortex.botinteraction.channel import OutboundMessage
from hhcortex.botinteraction.context import Context, ContextCancelled
from hhcortex.botinteraction.progress import (
    ProgressContext,
    ReportProgress,
    StreamUnavailable,
    report_progress,
)
from hhcortex.botinteraction.socket import (
    Frame,
    Incoming,
    ReplyError,
    SendError,
    SendPhase,
    dial,
    log_frame_keys,
    phaseAwaitAck,
    phaseBeforeWrite,
    sorted_json_keys,
)


def test_sorted_json_keys_cases():
    cases = [
        ('{"b":1,"a":2,"c":{}}', ["a", "b", "c"]),
        ("", []),
        ("not-json", []),
        ("[1,2]", []),
    ]
    for raw, want in cases:
        keys, _ = sorted_json_keys(raw)
        assert keys == want


def test_log_frame_keys_format(caplog):
    caplog.set_level("INFO", logger="hhcortex.botinteraction.socket")
    nested = Frame(
        cmd="aibot_event_callback",
        body=json.dumps(
            {"msgid": "m", "event": {"eventtype": "x", "template_card_event": {"task_id": "t", "event_key": "k"}}}
        ),
    )
    log_frame_keys(nested)
    want = (
        "wecom frame cmd=aibot_event_callback body_keys=[event msgid] "
        "event_keys=[eventtype template_card_event] card_keys=[event_key task_id]"
    )
    assert caplog.records[-1].getMessage() == want

    caplog.clear()
    log_frame_keys(Frame(cmd="ping"))
    assert caplog.records[-1].getMessage() == "wecom frame cmd=ping body_keys=[] event_keys=[] card_keys=[]"


def test_frame_from_json_and_incoming():
    frame = Frame.from_json(
        json.dumps(
            {
                "cmd": "aibot_event_callback",
                "headers": {"req_id": "r1"},
                "body": {
                    "msgid": "m1",
                    "aibotid": "b1",
                    "chatid": "c1",
                    "chattype": "single",
                    "from": {"userid": "u1"},
                    "msgtype": "text",
                    "text": {"content": "hello"},
                    "quote": {"text": {"content": "quoted"}},
                    "event": {
                        "eventtype": "template_card_event",
                        "event_key": "outer",
                        "task_id": "outer-task",
                        "template_card_event": {
                            "event_key": "inner",
                            "task_id": "inner-task",
                            "card_type": "button_interaction",
                            "selected_items": {"selected_item": [{"option_id": "o1"}]},
                        },
                    },
                },
                "errcode": 0,
            }
        )
    )
    assert frame.cmd == "aibot_event_callback"
    assert frame.request_id == "r1"
    incoming = Incoming.from_body(frame.body)
    assert incoming is not None
    assert incoming.message_id == "m1"
    assert incoming.user_id == "u1"
    assert incoming.text_content == "hello"
    assert incoming.quote_content == "quoted"
    assert incoming.card_event_key == "inner"
    assert incoming.card_event_task_id == "inner-task"
    assert incoming.card_type == "button_interaction"
    assert incoming.selected_items == [{"option_id": "o1"}]
    assert Incoming.from_body("not a dict") is None
    with pytest.raises(ValueError):
        Frame.from_json("[]")


async def test_socket_business_reply_duplicate_and_cancel(monkeypatch):
    ws = FakeWS()
    auto_ack(ws, codes={"cvs_test": 400})

    async def connect(url: str) -> FakeWS:
        return ws

    monkeypatch.setattr(socket_mod, "_ws_connect", connect)
    ctx = Context()
    sock = await dial(ctx, "ws://example.invalid", "bot", "secret", lambda *_: None)
    try:
        with pytest.raises(ReplyError) as raised:
            await sock.request(ctx, "cvs_test", "", None)
        assert raised.value.code == 400

        sock.pending["duplicate"] = asyncio.Queue(maxsize=1)
        with pytest.raises(SendError):
            await sock.request(ctx, "cvs_test", "duplicate", None)
        sock.pending.pop("duplicate", None)

        canceled = Context(ctx)
        canceled.cancel()
        with pytest.raises(SendError) as canceled_err:
            await sock.request(canceled, "cvs_test", "", None)
        assert canceled_err.value.phase == phaseBeforeWrite
        assert isinstance(canceled_err.value.err, ContextCancelled)
    finally:
        await sock.close()


async def test_socket_request_phases(monkeypatch):
    ws = FakeWS()

    async def on_send(frame: dict) -> None:
        cmd = frame.get("cmd", "")
        if cmd == "silent":
            return
        if cmd == "drop":
            await ws.close()
            return
        code = 93000 if cmd == "reject" else 0
        await ws.push({"headers": frame.get("headers", {}), "errcode": code})

    ws.on_send = on_send

    async def connect(url: str) -> FakeWS:
        return ws

    monkeypatch.setattr(socket_mod, "_ws_connect", connect)
    ctx = Context()
    sock = await dial(ctx, "ws://example.invalid", "bot", "secret", lambda *_: None)
    try:
        await sock.request(ctx, "ok", "", None)

        with pytest.raises(ReplyError) as rejected:
            await sock.request(ctx, "reject", "", None)
        assert rejected.value.code == 93000

        canceled = Context(ctx)
        canceled.cancel()
        with pytest.raises(SendError) as before_write:
            await sock.request(canceled, "ok", "", None)
        assert before_write.value.phase == phaseBeforeWrite

        waiting = Context(ctx)
        task = asyncio.ensure_future(sock.request(waiting, "silent", "", None))
        await asyncio.sleep(0.1)
        waiting.cancel()
        with pytest.raises(SendError) as await_ack:
            await task
        assert await_ack.value.phase == phaseAwaitAck
        assert isinstance(await_ack.value.err, ContextCancelled)

        with pytest.raises(SendError) as dropped:
            await sock.request(ctx, "drop", "", None)
        assert dropped.value.phase in (SendPhase.PHASE_WRITE, phaseAwaitAck)
    finally:
        await sock.close()


async def test_dial_errors_use_go_messages(monkeypatch):
    async def fail_connect(url: str) -> FakeWS:
        raise OSError("dial failed")

    monkeypatch.setattr(socket_mod, "_ws_connect", fail_connect)
    with pytest.raises(RuntimeError, match="企业微信长连接建立失败"):
        await dial(Context(), "ws://example.invalid", "bot", "secret", lambda *_: None)

    ws = FakeWS()
    auto_ack(ws, codes={"aibot_subscribe": 400})

    async def connect(url: str) -> FakeWS:
        return ws

    monkeypatch.setattr(socket_mod, "_ws_connect", connect)
    with pytest.raises(RuntimeError, match="企业微信长连接认证失败"):
        await dial(Context(), "ws://example.invalid", "bot", "secret", lambda *_: None)


async def test_stream_receipt_and_cancel_finishes_original_stream(monkeypatch):
    ws = FakeWS()
    auto_ack(ws)

    async def connect(url: str) -> FakeWS:
        return ws

    monkeypatch.setattr(socket_mod, "_ws_connect", connect)
    ctx = Context()
    sock = await dial(ctx, "ws://example.invalid", "bot", "secret", lambda *_: None)
    try:
        item = OutboundMessage(interaction_id="original-stream")
        item.id = "original-stream"  # type: ignore[attr-defined]
        item.request_id = "callback"  # type: ignore[attr-defined]
        await sock.stream(ctx, item, "正在处理", False)
        expired = Context(ctx)
        expired.cancel()
        with pytest.raises((SendError, ContextCancelled)):
            await sock.stream(expired, item, "正在处理", False)
        await sock.stream(ctx, item, "本次处理已超时", True)

        responses = [f for f in ws.sent if f.get("cmd") == "aibot_respond_msg"]
        assert len(responses) == 2
        for response in responses:
            assert response["body"]["stream"]["id"] == "original-stream"
        assert responses[-1]["body"]["stream"]["finish"] is True
        assert responses[-1]["body"]["stream"]["content"] == "本次处理已超时"
    finally:
        await sock.close()


def test_report_progress_only_uses_public_status():
    seen: list[str] = []
    ctx = ProgressContext(Context(), seen.append)
    report_progress(ctx, "正在查询")
    ReportProgress(ctx, "正在读取")
    report_progress(None, "ignored")
    assert seen == ["正在查询", "正在读取"]


async def test_stream_unavailable_on_finish_without_request_id():
    class Sock(socket_mod.Socket):
        def __init__(self) -> None:
            super().__init__(object(), Context())

    sock = Sock()
    item = OutboundMessage()
    item.id = "x"  # type: ignore[attr-defined]
    item.request_id = ""  # type: ignore[attr-defined]
    await sock.stream(Context(), item, "x", False)
    with pytest.raises(StreamUnavailable):
        await sock.stream(Context(), item, "x", True)