"""Shared fakes and helpers for the bot interaction test suite.

Not a test module itself: it only defines helpers used by the
``test_botinteraction_*.py`` files.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from hhcortex.botinteraction.channel import (
    Channel,
    Delivered,
    InboundAck,
    InboundEvent,
    OutboundMessage,
    SendResult,
    Verification,
)


class FakeWS:
    """In-memory websocket with a pushable inbound queue and send hook."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.on_send: Any = None

    async def send(self, raw: str) -> None:
        frame = json.loads(raw)
        self.sent.append(frame)
        if self.on_send is not None:
            result = self.on_send(frame)
            if asyncio.iscoroutine(result):
                await result

    async def recv(self) -> Any:
        item = await self.queue.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def push(self, value: Any) -> None:
        if isinstance(value, str):
            await self.queue.put(value)
        else:
            await self.queue.put(json.dumps(value, ensure_ascii=False))

    async def push_error(self, err: BaseException) -> None:
        await self.queue.put(err)

    async def close(self) -> None:
        self.closed = True
        await self.queue.put(ConnectionError("closed"))


def auto_ack(ws: FakeWS, codes: dict[str, int] | None = None, skip: set[str] | None = None) -> None:
    codes = codes or {}
    skip = skip or set()

    async def on_send(frame: dict[str, Any]) -> None:
        cmd = frame.get("cmd", "")
        if cmd in skip:
            return
        await ws.push({"headers": frame.get("headers", {}), "errcode": codes.get(cmd, 0)})

    ws.on_send = on_send


async def eventually(predicate: Any, timeout: float = 5.0, interval: float = 0.02) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition not reached")


class FakeChannel(Channel):
    """Controllable channel used to drive the common service lifecycle."""

    def __init__(self, kind: str = "fake") -> None:
        self._kind = kind
        self.conns: asyncio.Queue[FakeConn] = asyncio.Queue()
        self.outcome: Any = lambda msg: SendResult(outcome=Delivered)

    def kind(self) -> str:
        return self._kind

    async def verify(self, ctx: Any, bot: Any, cred: Any) -> Verification:
        return Verification()

    async def connect(self, ctx: Any, bot: Any, cred: Any, sink: Any) -> FakeConn:
        conn = FakeConn(channel=self, sink=sink, ctx=ctx, secret=cred.secret)
        self.conns.put_nowait(conn)
        return conn

    def set_outcome(self, fn: Any) -> None:
        self.outcome = fn


class FakeConn:
    def __init__(self, *, channel: FakeChannel, sink: Any = None, ctx: Any = None, secret: str = "") -> None:
        self.channel = channel
        self.sink = sink
        self.ctx = ctx
        self.secret = secret
        self.done_event = asyncio.Event()
        self.replies: asyncio.Queue[OutboundMessage] = asyncio.Queue()
        self.closed = False

    def done(self) -> asyncio.Event:
        return self.done_event

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.done_event.set()

    async def reply(self, ctx: Any, msg: OutboundMessage) -> SendResult:
        await self.replies.put(msg)
        return self.channel.outcome(msg)

    async def push(self, ev: InboundEvent) -> InboundAck:
        ack = self.sink(self.ctx, ev)
        if asyncio.iscoroutine(ack):
            ack = await ack
        return ack


async def wait_conn(channel: FakeChannel, timeout: float = 10.0) -> FakeConn:
    return await asyncio.wait_for(channel.conns.get(), timeout=timeout)


async def wait_reply(conn: FakeConn, timeout: float = 6.0) -> OutboundMessage:
    return await asyncio.wait_for(conn.replies.get(), timeout=timeout)


def make_event(msg_id: str, text: str, **kwargs: Any) -> InboundEvent:
    values: dict[str, Any] = {
        "channel": "fake",
        "app_id": "app-fake",
        "event_id": "evt-" + msg_id,
        "message_id": msg_id,
        "sender_id": "u1",
        "chat_id": "u1",
        "chat_type": "single",
        "msg_type": "text",
        "text": text,
    }
    values.update(kwargs)
    return InboundEvent(**values)