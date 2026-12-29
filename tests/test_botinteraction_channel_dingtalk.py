"""The open API is served by an in-process httpx.MockTransport and the Stream
websocket is a fake injected through ``channel.ws_connect``; nothing reaches
DingTalk.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from hhcortex.botinteraction.channel import (
    ChannelDingTalk,
    Credential,
    Delivered,
    InboundAck,
    InboundEvent,
    NotDelivered,
    OutboundMessage,
    Rejected,
    ReplyRoute,
    Unknown,
)
from hhcortex.botinteraction.channel_dingtalk import (
    BotMessageCallbackTopic,
    classify_dingtalk_transport,
    dingtalk_event,
    new_dingtalk_channel,
    official_dingtalk_webhook,
)
from hhcortex.botinteraction.context import Context
from hhcortex.domain.models import NotificationBot

dingtalkWebhook = "https://oapi.dingtalk.com/robot/sendBySession?session=s1"


def dingtalk_callback_json(
    msg_id: str,
    conv_type: str,
    msg_type: str,
    text: str,
    extra: dict[str, Any] | None = None,
) -> str:
    m: dict[str, Any] = {
        "conversationId": "cid-1",
        "chatbotCorpId": "ding-corp",
        "senderCorpId": "ding-corp",
        "msgId": msg_id,
        "senderStaffId": "staff-1",
        "senderId": "$:LWCP_v1:$x",
        "conversationType": conv_type,
        "sessionWebhook": dingtalkWebhook,
        "sessionWebhookExpiredTime": 1_900_000_000_000,
        "msgtype": msg_type,
    }
    if msg_type == "text":
        m["text"] = {"content": text}
    for k, v in (extra or {}).items():
        if v is None:
            m.pop(k, None)
        else:
            m[k] = v
    return json.dumps(m, ensure_ascii=False)


dingtalkBot = NotificationBot(id="cfg-dt", channel=ChannelDingTalk, bot_id="ding-app")


def test_dingtalk_event_mapping():
    base = NotificationBot(id="cfg", channel=ChannelDingTalk, bot_id="ding-app")
    ev, reason = dingtalk_event(
        base,
        dingtalk_callback_json("msg-1", "1", "text", "  项目状态 "),
        "frame-1",
        official_dingtalk_webhook,
    )
    assert reason == ""
    assert ev.app_id == "ding-app"
    assert ev.tenant_key == "ding-corp"
    assert ev.message_id == "msg-1"
    assert ev.event_id == "frame-1"
    assert ev.sender_id == "staff-1"
    assert ev.chat_id == "cid-1"
    assert ev.chat_type == "single"
    assert ev.msg_type == "text"
    assert ev.text == "项目状态"
    assert ev.route.webhook == dingtalkWebhook
    expected = dt.datetime.fromtimestamp(1_900_000_000, tz=dt.UTC).replace(tzinfo=None)
    assert ev.route.expires_at == expected

    ev, _ = dingtalk_event(
        base, dingtalk_callback_json("m", "2", "text", "@bot hi"), "f", official_dingtalk_webhook
    )
    assert ev.chat_type == "group"
    assert ev.mentioned

    ev, _ = dingtalk_event(
        base,
        dingtalk_callback_json("m", "2", "text", "hi", {"isInAtList": False}),
        "f",
        official_dingtalk_webhook,
    )
    assert not ev.mentioned

    ev, _ = dingtalk_event(
        base,
        dingtalk_callback_json("m", "2", "text", "hi", {"isInAtList": True}),
        "f",
        official_dingtalk_webhook,
    )
    assert ev.mentioned

    ev, _ = dingtalk_event(
        base,
        dingtalk_callback_json("m", "1", "picture", ""),
        "f",
        official_dingtalk_webhook,
    )
    assert ev.msg_type == "picture"
    assert ev.text == ""

    ev, _ = dingtalk_event(
        base,
        dingtalk_callback_json("m", "1", "text", "x", {"robotCode": "other-app"}),
        "f",
        official_dingtalk_webhook,
    )
    assert ev.app_id == "other-app"

    for name, extra in {
        "missing_staff_id": {"senderStaffId": None},
        "sender_corp_mismatch": {"senderCorpId": "other-corp"},
        "untrusted_webhook": {
            "sessionWebhook": "https://evil.example/robot/sendBySession?session=s"
        },
    }.items():
        _, reason = dingtalk_event(
            base,
            dingtalk_callback_json("m", "1", "text", "x", extra),
            "f",
            official_dingtalk_webhook,
        )
        assert reason == name, (name, reason)

    _, reason = dingtalk_event(base, "{", "f", official_dingtalk_webhook)
    assert reason == "undecodable"

    for raw in [
        "http://oapi.dingtalk.com/robot/sendBySession?session=s",
        "https://oapi.dingtalk.com.evil/robot/sendBySession",
        "https://oapi.dingtalk.com/robot/send?access_token=x",
        "https://u:p@oapi.dingtalk.com/robot/sendBySession",
    ]:
        assert not official_dingtalk_webhook(urlsplit(raw)), raw


class FakeDingTalkAPI:
    """Plays the open API origin over an httpx MockTransport."""

    def __init__(self) -> None:
        self.base = "https://dingtalk.test"
        self.endpoint_ok = True
        self.ws_url = "ws://dingtalk.test/stream"
        self.webhook_response: tuple[int, str] = (200, '{"errcode":0,"errmsg":"ok"}')
        self.webhook_headers: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/oauth2/accessToken":
            body = json.loads(request.content.decode("utf-8"))
            if body.get("appKey") != "ding-app" or body.get("appSecret") != "secret":
                return httpx.Response(
                    400, json={"code": "invalidClientIdOrSecret", "message": "x"}
                )
            return httpx.Response(200, json={"accessToken": "tok", "expireIn": 7200})
        if path == "/v1.0/gateway/connections/open":
            body = json.loads(request.content.decode("utf-8"))
            topics = [
                str(s.get("type", "")) + ":" + str(s.get("topic", ""))
                for s in body.get("subscriptions", [])
            ]
            if (
                not self.endpoint_ok
                or body.get("clientId") != "ding-app"
                or body.get("clientSecret") != "secret"
                or not any(t == "CALLBACK:" + BotMessageCallbackTopic for t in topics)
            ):
                return httpx.Response(401)
            return httpx.Response(
                200, json={"endpoint": self.ws_url, "ticket": "ticket-1"}
            )
        if path == "/robot/sendBySession":
            body = json.loads(request.content.decode("utf-8"))
            self.requests.append(body)
            status, text = self.webhook_response
            headers = dict(self.webhook_headers)
            return httpx.Response(status, content=text.encode("utf-8"), headers=headers)
        return httpx.Response(404)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


class FakeDingTalkWS:
    """One side of a DingTalk Stream websocket, driven by the test."""

    def __init__(self, *, ping_result: Any = True) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.acks: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.ping_result = ping_result
        self.pings = 0

    async def send(self, raw: str) -> None:
        frame = json.loads(raw)
        self.sent.append(frame)
        await self.acks.put(frame)

    async def recv(self) -> Any:
        item = await self.queue.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        await self.queue.put(ConnectionError("closed"))

    async def ping(self) -> Any:
        self.pings += 1
        return self.ping_result

    async def send_frame(
        self, frame_type: str, topic: str, message_id: str, data: str
    ) -> None:
        frame = {
            "specVersion": "1.0",
            "type": frame_type,
            "time": int(time.time() * 1000),
            "headers": {
                "topic": topic,
                "messageId": message_id,
                "contentType": "application/json",
            },
            "data": data,
        }
        await self.queue.put(json.dumps(frame, ensure_ascii=False))

    async def push_raw(self, raw: str) -> None:
        await self.queue.put(raw)

    async def ack(self, timeout: float = 5.0) -> dict[str, Any]:
        return await asyncio.wait_for(self.acks.get(), timeout=timeout)


class DingTalkFixture:
    def __init__(self) -> None:
        self.api = FakeDingTalkAPI()
        self.client = self.api.client()
        self.channel = new_dingtalk_channel()
        self.channel.api = self.api.base
        self.channel.http = self.client
        self.channel.allow_insecure_stream = True
        self.channel.keep_alive = 0.2
        self.channel.pong_wait = 0.3
        self.channel.ack_timeout = 0.3
        self.channel.webhook_allowed = (
            lambda u: u.hostname == "dingtalk.test" and u.path == "/robot/sendBySession"
        )
        self.ws: FakeDingTalkWS | None = None
        self.targets: list[str] = []
        self.channel.ws_connect = self._connect

    async def _connect(self, target: str) -> FakeDingTalkWS:
        self.targets.append(target)
        if self.ws is None:
            self.ws = FakeDingTalkWS()
        return self.ws

    def webhook_url(self) -> str:
        return "https://dingtalk.test/robot/sendBySession?session=s1"

    async def close(self) -> None:
        await self.client.aclose()


async def test_dingtalk_verify():
    f = DingTalkFixture()
    try:
        ch = f.channel
        await ch.verify(None, dingtalkBot, Credential(secret="secret"))
        with pytest.raises(Exception) as raised:
            await ch.verify(None, dingtalkBot, Credential(secret="bad"))
        assert "invalidClientIdOrSecret" in str(raised.value)
    finally:
        await f.close()


async def test_dingtalk_stream_ping_callback_and_ack():
    f = DingTalkFixture()
    f.channel.webhook_allowed = official_dingtalk_webhook
    got: list[InboundEvent] = []
    mode = {"value": "ok"}

    async def sink(ctx: Any, ev: InboundEvent) -> InboundAck:
        m = mode["value"]
        got.append(ev)
        if m == "fail":
            raise Exception("database unavailable")  # noqa: TRY002 - simulate storage failure
        if m == "block":
            await asyncio.sleep(2)
        return InboundAck(accepted=True)

    conn = None
    try:
        conn = await f.channel.connect(
            Context(), dingtalkBot, Credential(secret="secret"), sink
        )
        ws = f.ws
        assert ws is not None
        assert f.targets and "ticket=ticket-1" in f.targets[0]

        await ws.send_frame("SYSTEM", "ping", "ping-1", '{"opaque":"42"}')
        ack = await ws.ack()
        assert ack["code"] == 200
        assert ack["headers"]["messageId"] == "ping-1"
        assert ack["data"] == '{"opaque":"42"}'

        await ws.send_frame(
            "CALLBACK",
            BotMessageCallbackTopic,
            "frame-1",
            dingtalk_callback_json("msg-1", "1", "text", "你好"),
        )
        ack = await ws.ack()
        assert ack["code"] == 200
        assert ack["headers"]["messageId"] == "frame-1"

        mode["value"] = "fail"
        await ws.send_frame(
            "CALLBACK",
            BotMessageCallbackTopic,
            "frame-2",
            dingtalk_callback_json("msg-2", "1", "text", "再来"),
        )
        ack = await ws.ack()
        assert ack["code"] == 500
        assert ack["headers"]["messageId"] == "frame-2"

        mode["value"] = "block"
        start = time.monotonic()
        await ws.send_frame(
            "CALLBACK",
            BotMessageCallbackTopic,
            "frame-3",
            dingtalk_callback_json("msg-3", "1", "text", "慢"),
        )
        ack = await ws.ack()
        assert ack["code"] == 500
        assert time.monotonic() - start <= 1.0

        await ws.send_frame(
            "CALLBACK",
            BotMessageCallbackTopic,
            "frame-4",
            dingtalk_callback_json("msg-4", "1", "text", "x", {"senderStaffId": None}),
        )
        ack = await ws.ack()
        assert ack["code"] == 200

        await ws.send_frame("EVENT", "chat_update", "frame-5", "{}")
        ack = await ws.ack()
        assert ack["code"] == 404
        assert ack["headers"]["messageId"] == "frame-5"

        assert len(got) == 3
        assert got[0].message_id == "msg-1"
        assert got[0].text == "你好"
        assert got[0].route.webhook == dingtalkWebhook
    finally:
        if conn is not None:
            await conn.close()
        await f.close()


async def test_dingtalk_stream_lifecycle():
    async def sink(ctx: Any, ev: InboundEvent) -> InboundAck:
        return InboundAck(accepted=True)

    # server disconnect frame
    f = DingTalkFixture()
    try:
        conn = await f.channel.connect(
            Context(), dingtalkBot, Credential(secret="secret"), sink
        )
        ws = f.ws
        assert ws is not None
        await ws.send_frame("SYSTEM", "disconnect", "d-1", "{}")
        await asyncio.wait_for(conn.done.wait(), timeout=2)
    finally:
        await f.close()

    # server stops answering pings
    f = DingTalkFixture()
    try:
        f.ws = FakeDingTalkWS(ping_result=False)
        conn = await f.channel.connect(
            Context(), dingtalkBot, Credential(secret="secret"), sink
        )
        ws = f.ws
        await asyncio.wait_for(conn.done.wait(), timeout=2)
        # A late frame after the timeout must be harmless.
        await ws.push_raw('{"type":"SYSTEM","headers":{"topic":"ping","messageId":"late"}}')
        await asyncio.sleep(0.2)
    finally:
        await f.close()

    # pongs keep the connection alive
    f = DingTalkFixture()
    try:
        f.ws = FakeDingTalkWS(ping_result=True)
        conn = await f.channel.connect(
            Context(), dingtalkBot, Credential(secret="secret"), sink
        )
        await asyncio.sleep(0.8)
        assert not conn.done.is_set()
        await conn.close()
    finally:
        await f.close()

    # context cancel
    f = DingTalkFixture()
    try:
        ctx = Context()
        conn = await f.channel.connect(
            ctx, dingtalkBot, Credential(secret="secret"), sink
        )
        ws = f.ws
        ctx.cancel()
        await asyncio.wait_for(conn.done.wait(), timeout=2)
        deadline = asyncio.get_running_loop().time() + 2
        while not ws.closed and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert ws.closed
    finally:
        await f.close()

    # close with a blocked handler and frames in flight
    f = DingTalkFixture()
    release = asyncio.Event()

    async def blocked(ctx: Any, ev: InboundEvent) -> InboundAck:
        await release.wait()
        return InboundAck()

    try:
        conn = await f.channel.connect(
            Context(), dingtalkBot, Credential(secret="secret"), blocked
        )
        ws = f.ws
        for i in range(20):
            await ws.send_frame(
                "CALLBACK",
                BotMessageCallbackTopic,
                f"f-{i}",
                dingtalk_callback_json(f"m-{i}", "1", "text", "x"),
            )
        await asyncio.sleep(0.05)
        start = time.monotonic()
        await conn.close()
        assert conn.done.is_set()
        assert time.monotonic() - start <= 2.0
        await ws.push_raw("{}")
    finally:
        release.set()
        await f.close()

    # rejected endpoint and bad scheme
    f = DingTalkFixture()
    try:
        f.api.endpoint_ok = False
        with pytest.raises(Exception) as raised:
            await f.channel.connect(
                Context(), dingtalkBot, Credential(secret="secret"), sink
            )
        assert "401" in str(raised.value)
        f.api.endpoint_ok = True
        ch = new_dingtalk_channel()
        ch.api = f.api.base
        ch.http = f.client
        ch.allow_insecure_stream = False
        with pytest.raises(Exception) as raised:
            await ch.connect(
                Context(), dingtalkBot, Credential(secret="secret"), sink
            )
        assert "地址无效" in str(raised.value)
    finally:
        await f.close()


async def test_dingtalk_reply_classification():
    f = DingTalkFixture()
    try:
        ch = f.channel
        msg = OutboundMessage(
            interaction_id="i",
            text="答复",
            route=ReplyRoute(
                webhook=f.webhook_url(),
                expires_at=dt.datetime.now(dt.UTC).replace(tzinfo=None)
                + dt.timedelta(hours=1),
            ),
        )
        got = await ch.reply_webhook(Context(), msg)
        assert got.outcome == Delivered
        body = f.api.requests[0]
        assert body["msgtype"] == "text"
        assert body["text"]["content"] == "答复"

        cases = [
            ("rate limited errcode", 200, '{"errcode":130101,"errmsg":"send too fast"}', NotDelivered),
            ("busy", 200, '{"errcode":-1,"errmsg":"busy"}', Unknown),
            ("other errcode", 200, '{"errcode":300001,"errmsg":"session expired"}', Rejected),
            ("unparsed 200", 200, "<html>", Unknown),
            ("server error", 502, "", Unknown),
            ("too many requests", 429, "", NotDelivered),
            ("forbidden", 403, "", Rejected),
            ("redirect is not followed", 302, "", Rejected),
        ]
        for name, status, body_text, want in cases:
            f.api.webhook_response = (status, body_text)
            f.api.webhook_headers = (
                {"Location": "https://evil.example/"} if status == 302 else {}
            )
            got = await ch.reply_webhook(Context(), msg)
            assert got.outcome == want, (name, got)
            assert got.safe_detail != "", (name, got)

        for name, m in {
            "route_missing": OutboundMessage(text="x"),
            "route_untrusted": OutboundMessage(
                text="x", route=ReplyRoute(webhook="https://evil.example/robot/sendBySession")
            ),
            "route_expired": OutboundMessage(
                text="x",
                route=ReplyRoute(
                    webhook=f.webhook_url(),
                    expires_at=dt.datetime.now(dt.UTC).replace(tzinfo=None)
                    + dt.timedelta(seconds=5),
                ),
            ),
        }.items():
            got = await ch.reply_webhook(Context(), m)
            assert got.outcome == Rejected, (name, got)
            assert got.code == name, (name, got)

        # Transport: refused connection sent nothing; a reset after the request
        # may have been delivered.
        def refused(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        refused_client = httpx.AsyncClient(transport=httpx.MockTransport(refused))
        try:
            dead = new_dingtalk_channel()
            dead.http = refused_client
            dead.webhook_allowed = lambda _u: True
            got = await dead.reply_webhook(
                Context(),
                OutboundMessage(
                    text="x",
                    route=ReplyRoute(webhook="https://dingtalk.test/robot/sendBySession"),
                ),
            )
            assert got.outcome == NotDelivered
        finally:
            await refused_client.aclose()

        got = classify_dingtalk_transport(ConnectionResetError("read: connection reset by peer"))
        assert got.outcome == Unknown
    finally:
        await f.close()