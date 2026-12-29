"""The Open API is served by an in-process httpx.MockTransport; long-connection
frames are pushed through a fake websocket, so nothing reaches Feishu.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import httpx
import pytest

from hhcortex.botinteraction.channel import (
    ChannelFeishu,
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
from hhcortex.botinteraction.channel_feishu import (
    FeishuAckTimeout,
    classify_feishu_transport,
    feishu_event,
    new_feishu_channel,
)
from hhcortex.botinteraction.channel_feishu import (
    feishuConn as _feishu_conn,
)
from hhcortex.domain.models import NotificationBot


def feishu_event_json(
    event_id: str,
    app_id: str,
    tenant: str,
    message_id: str,
    chat_type: str,
    msg_type: str,
    content: str,
) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id,
            "event_type": "im.message.receive_v1",
            "app_id": app_id,
            "tenant_key": tenant,
            "create_time": "1794970000000",
            "token": "",
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": "ou_sender", "union_id": "on_x", "user_id": "u_x"},
                "sender_type": "user",
                "tenant_key": tenant,
            },
            "message": {
                "message_id": message_id,
                "chat_id": "oc_chat",
                "chat_type": chat_type,
                "message_type": msg_type,
                "content": content,
                "create_time": "1794970000000",
            },
        },
    }


def test_feishu_event_mapping():
    got, ok = feishu_event(
        feishu_event_json(
            "evt-1", "cli_app", "tenant-1", "om_1", "p2p", "text", '{"text":"项目状态"}'
        )
    )
    assert ok
    assert got.channel == ChannelFeishu
    assert got.app_id == "cli_app"
    assert got.tenant_key == "tenant-1"
    assert got.event_id == "evt-1"
    assert got.message_id == "om_1"
    assert got.sender_id == "ou_sender"
    assert got.chat_type == "single"
    assert got.msg_type == "text"
    assert got.text == "项目状态"
    assert got.route.message_id == "om_1"

    got, _ = feishu_event(
        feishu_event_json(
            "evt-2", "cli_app", "tenant-1", "om_2", "group", "image", '{"image_key":"img"}'
        )
    )
    assert got.chat_type == "group"
    assert got.msg_type == "image"
    assert got.text == ""

    assert not feishu_event({})[1]


class FakeFeishuOpenAPI:
    """Serves the token, tenant and reply endpoints over an httpx MockTransport."""

    def __init__(self) -> None:
        self.token_code = 0
        self.reply_code = 0
        self.reply_http = 0
        self.uuids: list[str] = []
        self.texts: list[str] = []
        self.reply_paths: list[str] = []
        self.auth_headers: list[str | None] = []
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            if self.token_code != 0:
                return httpx.Response(
                    200, json={"code": self.token_code, "msg": "invalid app secret"}
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "ok",
                    "tenant_access_token": "t-token",
                    "expire": 7200,
                },
            )
        if path == "/open-apis/tenant/v2/tenant/query":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"tenant": {"name": "测试企业", "tenant_key": "tenant-1"}},
                },
            )
        if path.startswith("/open-apis/im/v1/messages/") and path.endswith("/reply"):
            self.reply_paths.append(path)
            auth = request.headers.get("authorization")
            self.auth_headers.append(auth)
            body = json.loads(request.content.decode("utf-8"))
            content = json.loads(body.get("content", "{}"))
            self.uuids.append(str(body.get("uuid", "")))
            self.texts.append(str(content.get("text", "")))
            if self.reply_http != 0:
                code = self.reply_code
                if code != 0:
                    return httpx.Response(
                        self.reply_http, json={"code": code, "msg": "fail"}
                    )
                return httpx.Response(self.reply_http, json={})
            if self.reply_code != 0:
                return httpx.Response(
                    200, json={"code": self.reply_code, "msg": "fail"}
                )
            return httpx.Response(
                200, json={"code": 0, "data": {"message_id": "om_reply"}}
            )
        return httpx.Response(404, json={"code": 404})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


async def test_feishu_verify_and_reply_classification():
    api = FakeFeishuOpenAPI()
    client = api.client()
    try:
        ch = new_feishu_channel()
        ch.base = "https://feishu.test"
        ch.http = client
        bot = NotificationBot(id="cfg", channel=ChannelFeishu, bot_id="cli_app")
        verified = await ch.verify(None, bot, Credential(secret="s"))
        assert verified.tenant_key == "tenant-1"
        assert verified.tenant_name == "测试企业"

        api.token_code = 10014
        with pytest.raises(Exception) as raised:
            await ch.verify(None, bot, Credential(secret="bad"))
        assert "10014" in str(raised.value)
        api.token_code = 0

        conn = _feishu_conn(ch, bot, Credential(secret="s"), FakeWS())
        msg = OutboundMessage(
            interaction_id="i",
            text="答复",
            send_key="send-key-for-test",
            route=ReplyRoute(message_id="om_1"),
        )
        got = await conn.reply(None, msg)
        assert got.outcome == Delivered
        assert got.platform_message_id == "om_reply"
        assert api.uuids[0] == msg.send_key
        assert api.texts[0] == "答复"
        assert api.reply_paths[0].endswith("/reply")
        assert api.auth_headers[0] == "Bearer t-token"

        wanted = {
            99991400: NotDelivered,
            99991663: NotDelivered,
            230002: Rejected,
            230011: Rejected,
        }
        for code, want in wanted.items():
            api.reply_code = code
            got = await conn.reply(None, msg)
            assert got.outcome == want, (code, got)
            assert "错误码" in got.safe_detail, (code, got)

        api.reply_code = 0
        api.reply_http = 0
        got = await conn.reply(None, OutboundMessage(text="x"))
        assert got.outcome == Rejected
        assert got.code == "route_missing"

        # A transport failure after the request may have been written is unknown.
        ch.http = httpx.AsyncClient(
            transport=httpx.MockTransport(_raise_transport)
        )
        try:
            got = await conn.reply(None, msg)
        finally:
            await ch.http.aclose()
        assert got.outcome in (NotDelivered, Unknown)
        ch.http = client
        got = classify_feishu_transport(Exception("read: connection reset"))
        assert got.outcome == Unknown
    finally:
        await client.aclose()


def _raise_transport(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


class FakeWS:
    """Minimal websocket for feishuConn: inbound frames in, ack frames out."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self) -> Any:
        item = await self.queue.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def push_frame(
        self,
        payload: str,
        *,
        frame_type: str = "event",
        message_id: str = "frame-1",
        base64_payload: bool = False,
    ) -> None:
        if base64_payload:
            payload = base64.b64encode(payload.encode("utf-8")).decode("ascii")
        frame = {
            "SeqID": 1,
            "LogID": 1,
            "Service": 1,
            "Method": 0,
            "headers": [
                {"key": "type", "value": frame_type},
                {"key": "message_id", "value": message_id},
                {"key": "sum", "value": "1"},
                {"key": "seq", "value": "0"},
                {"key": "trace_id", "value": "trace"},
            ],
            "payload": payload,
        }
        await self.queue.put(json.dumps(frame, ensure_ascii=False))

    async def close(self) -> None:
        self.closed = True
        await self.queue.put(ConnectionError("closed"))


def _decode_ack(frame: dict[str, Any]) -> tuple[str, int]:
    headers = {}
    for h in frame.get("headers", []):
        headers[str(h.get("key", "")).lower()] = h.get("value")
    payload = json.loads(base64.b64decode(frame["payload"]).decode("utf-8"))
    return str(headers.get("message_id", "")), int(payload.get("code", 0))


async def _wait_ack(ws: FakeWS, count: int, timeout: float = 5.0) -> tuple[str, int]:
    deadline = asyncio.get_running_loop().time() + timeout
    while len(ws.sent) < count:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise AssertionError("no ack")
        await asyncio.sleep(0.01)
    return _decode_ack(ws.sent[count - 1])


async def test_feishu_connect_acknowledges_by_persistence_outcome():
    api = FakeFeishuOpenAPI()
    client = api.client()
    ch = new_feishu_channel()
    ch.base = "https://feishu.test"
    ch.http = client
    ws = FakeWS()
    targets: list[str] = []

    async def connect_ws(url: str) -> FakeWS:
        targets.append(url)
        return ws

    ch.ws_connect = connect_ws
    bot = NotificationBot(id="cfg", channel=ChannelFeishu, bot_id="cli_app")
    got: list[InboundEvent] = []
    state = {"fail": False}

    async def sink(ctx: Any, ev: InboundEvent) -> InboundAck:
        assert callable(getattr(ctx, "deadline", None))
        assert ctx.deadline() > time.monotonic()
        got.append(ev)
        if state["fail"]:
            raise Exception("database unavailable")  # noqa: TRY002 - simulate storage failure
        return InboundAck(accepted=True)

    try:
        # Endpoint path calls the bootstrap API.
        original_handler = api.handler

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/callback/ws/endpoint":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "URL": "ws://feishu.test/ws?device_id=d1&service_id=1",
                            "ClientConfig": {"PingInterval": 120},
                        },
                    },
                )
            return original_handler(request)

        api_handler = handler
        await client.aclose()
        client = httpx.AsyncClient(transport=httpx.MockTransport(api_handler))
        ch.http = client
        conn = await ch.connect(None, bot, Credential(secret="s"), sink)
        assert targets and targets[0] == "ws://feishu.test/ws?device_id=d1&service_id=1"

        await ws.push_frame(
            json.dumps(
                feishu_event_json(
                    "evt-1", "cli_app", "tenant-1", "om_1", "p2p", "text", '{"text":"你好"}'
                ),
                ensure_ascii=False,
            ),
            message_id="frame-1",
        )
        message_id, code = await _wait_ack(ws, 1)
        assert message_id == "frame-1"
        assert code == 200

        state["fail"] = True
        await ws.push_frame(
            json.dumps(
                feishu_event_json(
                    "evt-2", "cli_app", "tenant-1", "om_2", "p2p", "text", '{"text":"再来"}'
                ),
                ensure_ascii=False,
            ),
            message_id="frame-2",
            base64_payload=True,
        )
        message_id, code = await _wait_ack(ws, 2)
        assert message_id == "frame-2"
        assert code == 500

        assert len(got) == 2
        assert got[0].message_id == "om_1"
        assert got[0].text == "你好"
        assert got[0].tenant_key == "tenant-1"

        await conn.close()
        await asyncio.wait_for(conn.done.wait(), timeout=5)
        assert ws.closed
    finally:
        await client.aclose()


async def test_feishu_connect_fails_when_bootstrap_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 403, "msg": "forbidden"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        ch = new_feishu_channel()
        ch.base = "https://feishu.test"
        ch.http = client
        ch.ready_wait = 3.0
        start = time.monotonic()
        with pytest.raises(RuntimeError):
            await ch.connect(
                None,
                NotificationBot(bot_id="cli_app"),
                Credential(secret="s"),
                None,
            )
        assert time.monotonic() - start < 3.0
    finally:
        await client.aclose()


async def test_feishu_ack_bounded_when_persistence_blocks():
    ch = new_feishu_channel()
    ch.ack_timeout = 0.2
    release = asyncio.Event()

    async def blocked(ctx: Any, ev: InboundEvent) -> InboundAck:
        await release.wait()
        return InboundAck(accepted=True)

    try:
        start = time.monotonic()
        with pytest.raises(FeishuAckTimeout):
            await ch.acknowledge(
                None, InboundEvent(message_id="om_1"), blocked
            )
        assert time.monotonic() - start < 1.0
    finally:
        release.set()

    async def quick(ctx: Any, ev: InboundEvent) -> InboundAck:
        return InboundAck()

    assert await ch.acknowledge(None, InboundEvent(), quick) == InboundAck()


def test_feishu_group_mention_mapping():
    def raw(mentions: list[dict[str, Any]] | None) -> dict[str, Any]:
        return {
            "schema": "2.0",
            "header": {
                "event_id": "evt-g",
                "event_type": "im.message.receive_v1",
                "app_id": "cli_app",
                "tenant_key": "tk",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": "ou_sender"},
                    "sender_type": "user",
                },
                "message": {
                    "message_id": "om_g",
                    "chat_id": "oc_group",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": '{"text":"@_user_1 帮我建个需求 @_user_2"}',
                    "mentions": mentions,
                },
            },
        }

    def parse(mentions: list[dict[str, Any]] | None) -> InboundEvent:
        got, ok = feishu_event(raw(mentions))
        assert ok
        return got

    got = parse(
        [
            {"key": "@_user_1", "name": "HHCortex", "mentioned_type": "bot"},
            {"key": "@_user_2", "name": "张三", "mentioned_type": "user"},
        ]
    )
    assert got.mentioned
    assert got.text == "帮我建个需求"
    assert got.chat_type == "group"
    assert got.chat_id == "oc_group"

    assert not parse([{"key": "@_user_1", "name": "张三", "mentioned_type": "user"}]).mentioned
    assert not parse(None).mentioned
    assert parse([{"key": "@_user_1", "name": "HHCortex"}]).mentioned