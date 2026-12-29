from __future__ import annotations

import asyncio
import datetime as dt
import errno
import inspect
import json
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from ..domain.models import NotificationBot
from .channel import (
    ChannelDingTalk,
    Credential,
    Delivered,
    InboundAck,
    InboundEvent,
    NotDelivered,
    OutboundMessage,
    Rejected,
    SendResult,
    Unknown,
    Verification,
)
from .context import Context, ContextCancelled, ctx_cancelled
from .inbound import push_card_action_label
from .push_card import (
    PushCardKeys,
    classify_ding_talk_card,
    dingtalk_card_delivery,
    dingtalk_card_params,
    dingtalk_card_track,
    push_card_key,
)
from .util import from_unix_ms, random_id, truncate_bytes, utc_now

logger = logging.getLogger(__name__)

dingtalkDefaultAPI = "https://api.dingtalk.com"
dingtalkUserAgent = "hhcortex-dingtalk-stream/1"
dingtalkMaxResponse = 64 << 10

BotMessageCallbackTopic = "/v1.0/im/bot/messages/get"
CardInstanceCallbackTopic = "/v1.0/card/instances/callback"

sendTimeout = 10.0

_DINGTALK_SYSTEM_TOPICS = ("ping", "disconnect")
_DINGTALK_OPEN_SUBSCRIPTIONS = [
    {"type": "SYSTEM", "topic": "ping"},
    {"type": "SYSTEM", "topic": "disconnect"},
    {"type": "CALLBACK", "topic": BotMessageCallbackTopic},
    {"type": "CALLBACK", "topic": CardInstanceCallbackTopic},
]


class DingTalkAckTimeout(Exception):
    def __init__(self, message: str = "钉钉事件入库超时，等待平台重投") -> None:
        super().__init__(message)


errDingTalkAckTimeout = DingTalkAckTimeout


class DingTalkPlatformError(Exception):
    pass


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _as_naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def official_dingtalk_webhook(u: Any) -> bool:
    """Accept only the official https session reply endpoint."""
    if u is None:
        return False
    return (
        getattr(u, "scheme", "") == "https"
        and getattr(u, "netloc", "") == "oapi.dingtalk.com"
        and getattr(u, "path", "") == "/robot/sendBySession"
        and getattr(u, "username", None) is None
        and getattr(u, "fragment", "") == ""
    )


officialDingTalkWebhook = official_dingtalk_webhook


def _parse_url(raw: str) -> Any:
    try:
        return urlsplit(raw)
    except ValueError:
        return None


async def _default_ws_connect(url: str) -> Any:
    from websockets.asyncio.client import connect

    kwargs: dict[str, Any] = {
        "max_size": 1 << 20,
        "open_timeout": 10,
        "close_timeout": 1,
    }
    try:
        params = inspect.signature(connect).parameters
    except (TypeError, ValueError):
        params = {}
    if "proxy" in params:
        kwargs["proxy"] = None
    return await connect(url, **kwargs)


_ws_connect: Callable[[str], Awaitable[Any]] = _default_ws_connect


def set_ws_connect(fn: Callable[[str], Awaitable[Any]]) -> None:
    """Test seam for injecting a DingTalk Stream websocket dialer."""
    global _ws_connect
    _ws_connect = fn


setDingTalkWSConnect = set_ws_connect


def _decode_object(data: bytes | bytearray | str) -> dict[str, Any] | None:
    if isinstance(data, (bytes, bytearray)):
        try:
            data = bytes(data).decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(data, str):
        try:
            parsed = json.loads(data)
        except ValueError:
            return None
    else:
        parsed = data
    return parsed if isinstance(parsed, dict) else None


def _header_value(headers: Any, key: str) -> str:
    if not isinstance(headers, dict):
        return ""
    if key in headers:
        return str(headers.get(key) or "")
    folded = key.lower()
    for k, v in headers.items():
        if str(k).lower() == folded:
            return str(v or "")
    return ""


def _decode_data_frame(raw: bytes | bytearray | str) -> dict[str, Any] | None:
    frame = _decode_object(raw)
    if frame is None:
        return None
    headers = frame.get("headers")
    if not isinstance(headers, dict):
        return None
    return frame


def _frame_topic(frame: dict[str, Any]) -> str:
    return _header_value(frame.get("headers"), "topic")


def _frame_message_id(frame: dict[str, Any]) -> str:
    return _header_value(frame.get("headers"), "messageId")


def _frame_data(frame: dict[str, Any]) -> str:
    data = frame.get("data")
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data).decode("utf-8", errors="replace")
    if isinstance(data, str):
        return data
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _response(
    code: int,
    message_id: str = "",
    *,
    data: str | None = None,
    content_type: str = "",
    message: str = "",
) -> dict[str, Any]:
    headers: dict[str, str] = {}
    if message_id != "":
        headers["messageId"] = message_id
    if content_type != "":
        headers["contentType"] = content_type
    out: dict[str, Any] = {"code": code, "headers": headers}
    if message != "":
        out["message"] = message
    if data is not None:
        out["data"] = data
    return out


class dingtalkChannel:
    """DingTalk enterprise internal application Stream and session webhook adapter."""

    def __init__(self) -> None:
        self.api: str = dingtalkDefaultAPI
        self.http: Any = None
        self.allow_insecure_stream: bool = False
        self.keep_alive: float = 60.0
        self.pong_wait: float = 10.0
        self.ack_timeout: float = 2.5
        self.handshake_timeout: float = 10.0
        self.max_in_flight: int = 8
        self.webhook_allowed: Callable[[Any], bool] | None = official_dingtalk_webhook
        self.ws_connect: Callable[[str], Awaitable[Any]] | None = None

    def kind(self) -> str:
        return ChannelDingTalk

    Kind = kind

    def _client(self) -> tuple[Any, bool]:
        if self.http is not None:
            return self.http, False
        return (
            httpx.AsyncClient(
                timeout=sendTimeout,
                follow_redirects=False,
            ),
            True,
        )

    async def post_json(
        self, ctx: Any, target: str, body: Any
    ) -> tuple[int, bytes, BaseException | None]:
        try:
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as err:
            return 0, b"", err
        client, own = self._client()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": dingtalkUserAgent,
        }
        try:
            resp = await client.post(target, content=raw, headers=headers)
            data = bytes(resp.content or b"")
            if len(data) > dingtalkMaxResponse:
                data = data[:dingtalkMaxResponse]
            return int(resp.status_code), data, None
        except asyncio.CancelledError:
            raise
        except BaseException as err:
            return 0, b"", err
        finally:
            if own:
                try:
                    await client.aclose()
                except Exception:
                    pass

    postJSON = post_json

    async def verify(self, ctx: Any, bot: NotificationBot, cred: Credential) -> Verification:
        status, data, err = await self.post_json(
            ctx,
            self.api.rstrip("/") + "/v1.0/oauth2/accessToken",
            {"appKey": bot.bot_id, "appSecret": cred.secret},
        )
        if err is not None:
            raise DingTalkPlatformError("钉钉开放平台暂不可用，请稍后重试")
        parsed = _decode_object(data) or {}
        token = str(parsed.get("accessToken", "") or "")
        if status != 200 or token == "":
            code = str(parsed.get("code", "") or "")
            if code == "":
                code = str(status)
            raise DingTalkPlatformError(
                "钉钉拒绝了 Client ID 或 Client Secret（"
                + truncate_bytes(code, 64)
                + "）"
            )
        return Verification()

    Verify = verify

    async def open_connection(self, ctx: Any, bot: NotificationBot, cred: Credential) -> dict[str, Any]:
        status, data, err = await self.post_json(
            ctx,
            self.api.rstrip("/") + "/v1.0/gateway/connections/open",
            {
                "clientId": bot.bot_id,
                "clientSecret": cred.secret,
                "userAgent": dingtalkUserAgent,
                "subscriptions": _DINGTALK_OPEN_SUBSCRIPTIONS,
            },
        )
        if err is not None:
            raise DingTalkPlatformError("钉钉 Stream 接入点暂不可用")
        if status != 200:
            raise DingTalkPlatformError("钉钉拒绝建立 Stream 连接（HTTP " + str(status) + "）")
        parsed = _decode_object(data)
        if (
            parsed is None
            or str(parsed.get("endpoint", "") or "") == ""
            or str(parsed.get("ticket", "") or "") == ""
        ):
            raise DingTalkPlatformError("钉钉 Stream 接入点响应无效")
        endpoint = str(parsed.get("endpoint", "") or "")
        u = _parse_url(endpoint)
        if (
            u is None
            or (u.scheme != "wss" and not (self.allow_insecure_stream and u.scheme == "ws"))
            or u.netloc == ""
        ):
            raise DingTalkPlatformError("钉钉 Stream 接入点地址无效")
        return parsed

    openConnection = open_connection

    async def connect(self, ctx: Any, bot: NotificationBot, cred: Credential, sink: Any) -> dingtalkConn:
        endpoint = await self.open_connection(ctx, bot, cred)
        raw_endpoint = str(endpoint.get("endpoint", "") or "")
        u = _parse_url(raw_endpoint)
        assert u is not None
        query = dict(parse_qsl(u.query, keep_blank_values=True))
        query["ticket"] = str(endpoint.get("ticket", "") or "")
        target = urlunsplit((u.scheme, u.netloc, u.path, urlencode(query), u.fragment))
        connector = self.ws_connect or _ws_connect
        ws: Any
        try:
            ws = await asyncio.wait_for(connector(target), timeout=self.handshake_timeout)
        except asyncio.CancelledError:
            raise
        except BaseException as err:
            raise DingTalkPlatformError("钉钉 Stream 连接建立失败") from err
        conn_ctx = Context(ctx)
        conn = dingtalkConn(self, bot, ws, sink, conn_ctx)
        conn.start()
        return conn

    Connect = connect

    # ------------------------------------------------------------------
    # session webhook replies

    async def reply_webhook(self, ctx: Any, msg: OutboundMessage) -> SendResult:
        raw = msg.route.webhook
        if raw == "":
            return SendResult(
                outcome=Rejected,
                code="route_missing",
                safe_detail="缺少钉钉会话回复地址，无法在原会话回复",
            )
        u = _parse_url(raw)
        if u is None or self.webhook_allowed is None or not self.webhook_allowed(u):
            return SendResult(
                outcome=Rejected,
                code="route_untrusted",
                safe_detail="钉钉会话回复地址无效",
            )
        expires = _as_naive_utc(msg.route.expires_at)
        if expires is not None and not (utc_now() + dt.timedelta(seconds=sendTimeout) < expires):
            return SendResult(
                outcome=Rejected,
                code="route_expired",
                safe_detail="会话回复授权已过期",
            )
        status, data, err = await self.post_json(
            ctx,
            raw,
            {"msgtype": "text", "text": {"content": msg.text}},
        )
        if err is not None:
            return classify_dingtalk_transport(err)
        return classify_dingtalk_response(status, data)

    replyWebhook = reply_webhook

    # ------------------------------------------------------------------
    # proactive push

    async def access_token(
        self, ctx: Any, bot: NotificationBot, cred: Credential
    ) -> tuple[str, SendResult | None]:
        key = dingtalk_token_key(bot)
        cached = _dingtalk_tokens.get(bot.id)
        if cached is not None and cached["key"] == key and time.time() < cached["expires"]:
            return cached["value"], None
        status, data, err = await self.post_json(
            ctx,
            self.api.rstrip("/") + "/v1.0/oauth2/accessToken",
            {"appKey": bot.bot_id, "appSecret": cred.secret},
        )
        if err is not None:
            return "", SendResult(
                outcome=NotDelivered,
                code="token_unavailable",
                retryable=True,
                safe_detail="无法获取钉钉访问凭证，稍后重试",
            )
        parsed = _decode_object(data) or {}
        token = str(parsed.get("accessToken", "") or "")
        if status != 200 or token == "":
            if status >= 500 or status == 429:
                return "", SendResult(
                    outcome=NotDelivered,
                    code="token_unavailable",
                    retryable=True,
                    safe_detail="无法获取钉钉访问凭证，稍后重试",
                )
            return "", SendResult(
                outcome=Rejected,
                code="credential_invalid",
                safe_detail="钉钉拒绝了 Client ID 或 Client Secret",
            )
        expire_raw = parsed.get("expireIn")
        try:
            expire_in = int(expire_raw) if isinstance(expire_raw, (int, float)) and not isinstance(expire_raw, bool) else 0
        except (TypeError, ValueError):
            expire_in = 0
        ttl = float(expire_in)
        if ttl <= 0 or ttl > 2 * 3600:
            ttl = 2 * 3600.0
        _dingtalk_tokens[bot.id] = {
            "key": key,
            "value": token,
            "expires": time.time() + ttl - 300.0,
        }
        return token, None

    accessToken = access_token

    async def deliver_card(
        self, ctx: Any, bot: NotificationBot, token: str, msg: OutboundMessage
    ) -> SendResult:
        card = msg.card
        title_i18n = {
            "ZH_CN": _card_text(card.tag + "：" + card.title, 60)
        }
        body: dict[str, Any] = {
            "cardTemplateId": (bot.card_template_id or "").strip(),
            "outTrackId": dingtalk_card_track(msg),
            "callbackType": "STREAM",
            "cardData": {"cardParamMap": dingtalk_card_params(card)},
            "openSpaceId": "dtv1.card//IM_ROBOT." + msg.chat_id,
            "imRobotOpenSpaceModel": {
                "supportForward": False,
                "lastMessageI18n": title_i18n,
            },
            "imRobotOpenDeliverModel": {
                "spaceType": "IM_ROBOT",
                "robotCode": bot.bot_id,
            },
            "userIdType": 1,
        }
        if msg.chat_type == "group":
            body.pop("imRobotOpenSpaceModel", None)
            body.pop("imRobotOpenDeliverModel", None)
            body["openSpaceId"] = "dtv1.card//IM_GROUP." + msg.chat_id
            body["imGroupOpenSpaceModel"] = {
                "supportForward": False,
                "lastMessageI18n": title_i18n,
            }
            body["imGroupOpenDeliverModel"] = {"robotCode": bot.bot_id}
        try:
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            return SendResult(outcome=NotDelivered, code="request", safe_detail="钉钉请求无法构造")
        status, data, err = await self.post_authorized_json(
            ctx, self.api.rstrip("/") + "/v1.0/card/instances/createAndDeliver", raw, token
        )
        if err is not None:
            return classify_dingtalk_transport(err)
        return classify_ding_talk_card(status, data)

    deliverCard = deliver_card

    async def post_authorized_json(
        self, ctx: Any, target: str, raw: bytes, token: str
    ) -> tuple[int, bytes, BaseException | None]:
        client, own = self._client()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": dingtalkUserAgent,
            "x-acs-dingtalk-access-token": token,
        }
        try:
            resp = await client.post(target, content=raw, headers=headers)
            data = bytes(resp.content or b"")
            if len(data) > dingtalkMaxResponse:
                data = data[:dingtalkMaxResponse]
            return int(resp.status_code), data, None
        except asyncio.CancelledError:
            raise
        except BaseException as err:
            return 0, b"", err
        finally:
            if own:
                try:
                    await client.aclose()
                except Exception:
                    pass

    async def push(
        self, ctx: Any, bot: NotificationBot, cred: Credential, msg: OutboundMessage
    ) -> SendResult:
        if (msg.chat_id or "").strip() == "":
            return SendResult(
                outcome=Rejected,
                code="target_missing",
                safe_detail="缺少钉钉接收成员",
            )
        token, failed = await self.access_token(ctx, bot, cred)
        if failed is not None:
            return failed
        if msg.card is not None and (bot.card_template_id or "").strip() != "":
            out = await self.deliver_card(ctx, bot, token, msg)
            if out.code == "token_invalid":
                forget_dingtalk_token(bot)
            return out
        param = json.dumps({"content": msg.text}, ensure_ascii=False, separators=(",", ":"))
        endpoint = "/v1.0/robot/oToMessages/batchSend"
        if msg.chat_type == "group":
            endpoint = "/v1.0/robot/groupMessages/send"
            payload: dict[str, Any] = {
                "robotCode": bot.bot_id,
                "openConversationId": msg.chat_id,
                "msgKey": "sampleText",
                "msgParam": param,
            }
        else:
            payload = {
                "robotCode": bot.bot_id,
                "userIds": [msg.chat_id],
                "msgKey": "sampleText",
                "msgParam": param,
            }
        try:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            return SendResult(outcome=NotDelivered, code="request", safe_detail="钉钉请求无法构造")
        status, data, err = await self.post_authorized_json(
            ctx, self.api.rstrip("/") + endpoint, raw, token
        )
        if err is not None:
            return classify_dingtalk_transport(err)
        out = classify_dingtalk_push(status, data, msg.chat_id)
        if out.code == "token_invalid":
            forget_dingtalk_token(bot)
        return out

    Push = push


def _card_text(text: str, limit: int) -> str:
    from .cards import card_text

    return card_text(text, limit)


class _ConnContext:
    """View of a parent context for event handlers."""

    def __init__(self, parent: Any) -> None:
        self._parent = parent

    def cancelled(self) -> bool:
        return ctx_cancelled(self._parent)

    def done(self) -> bool:
        return self.cancelled()

    def error(self) -> BaseException:
        return ContextCancelled("context canceled")


class dingtalkConn:
    """One DingTalk Stream connection with bounded callback handling."""

    def __init__(
        self,
        channel: dingtalkChannel,
        bot: NotificationBot,
        ws: Any,
        sink: Any,
        ctx: Any,
    ) -> None:
        self.channel = channel
        self.bot = bot
        self.ws = ws
        self.sink = sink
        self.ctx = ctx if isinstance(ctx, Context) else Context(ctx)
        self.done = asyncio.Event()
        self.write_mu = asyncio.Lock()
        self.slots = asyncio.Semaphore(max(1, channel.max_in_flight))
        self._handlers: set[asyncio.Task[Any]] = set()
        self._tasks: list[asyncio.Task[Any]] = []
        self._stopped = False
        self._close_started = False

    def Done(self) -> asyncio.Event:
        return self.done

    def start(self) -> None:
        self._tasks.append(asyncio.ensure_future(self._watch_parent()))
        self._tasks.append(asyncio.ensure_future(self._keepalive()))
        self._tasks.append(asyncio.ensure_future(self._read_loop()))

    async def _watch_parent(self) -> None:
        parent = self.ctx._parent if isinstance(self.ctx, Context) else None
        while not self.done.is_set():
            if ctx_cancelled(parent):
                self.stop()
                return
            await asyncio.sleep(0.05)

    async def _close_ws(self) -> None:
        close = getattr(self.ws, "close", None)
        if close is None:
            return
        try:
            await _maybe_await(close())
        except Exception:
            pass

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.ctx.cancel()
        if not self._close_started:
            self._close_started = True
            try:
                asyncio.get_running_loop().create_task(self._close_ws())
            except RuntimeError:
                pass
        for task in self._tasks:
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        for task in list(self._handlers):
            if not task.done():
                task.cancel()
        # The reader task may be cancelled before it ever starts, so it cannot
        # be relied on to set ``done``; a finalizer awaits the stopped tasks.
        try:
            asyncio.get_running_loop().create_task(self._finalize_done())
        except RuntimeError:
            self.done.set()

    async def _finalize_done(self) -> None:
        pending = [t for t in self._tasks if t is not asyncio.current_task() and not t.done()]
        if pending:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True), timeout=1.0
                )
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
        self.done.set()

    async def close(self) -> None:
        self.stop()
        try:
            await asyncio.wait_for(self.done.wait(), timeout=5.0)
        except TimeoutError:
            pass

    Close = close

    async def _keepalive(self) -> None:
        try:
            while not self.done.is_set() and not ctx_cancelled(self.ctx):
                try:
                    await asyncio.wait_for(self.ctx.wait(), timeout=self.channel.keep_alive)
                    return
                except TimeoutError:
                    pass
                except asyncio.CancelledError:
                    return
                if self.done.is_set() or ctx_cancelled(self.ctx):
                    return
                ping = getattr(self.ws, "ping", None)
                if ping is None:
                    continue
                try:
                    result = ping()
                    if inspect.isawaitable(result):
                        pong = await asyncio.wait_for(result, timeout=self.channel.pong_wait)
                        if pong is False:
                            raise TimeoutError("pong timeout")
                except TimeoutError:
                    self.stop()
                    return
                except asyncio.CancelledError:
                    return
                except Exception:
                    self.stop()
                    return
        except asyncio.CancelledError:
            return

    async def _read_loop(self) -> None:
        try:
            while not self.done.is_set() and not ctx_cancelled(self.ctx):
                try:
                    raw = await self.ws.recv()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return
                if raw is None:
                    return
                if isinstance(raw, (bytes, bytearray)):
                    try:
                        text = bytes(raw).decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                elif isinstance(raw, str):
                    text = raw
                else:
                    continue
                keep = await self.handle_frame(text)
                if not keep:
                    return
        except asyncio.CancelledError:
            pass
        finally:
            self._stopped = True
            self.ctx.cancel()
            try:
                await self._close_ws()
            except Exception:
                pass
            handlers = [t for t in self._handlers if not t.done()]
            for task in handlers:
                task.cancel()
            if handlers:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*handlers, return_exceptions=True),
                        timeout=self.channel.ack_timeout + 0.2,
                    )
                except (TimeoutError, asyncio.CancelledError, Exception):
                    pass
            for task in self._tasks:
                if task is not asyncio.current_task() and not task.done():
                    task.cancel()
            self.done.set()

    async def handle_frame(self, data: bytes | str) -> bool:
        frame = _decode_data_frame(data)
        if frame is None:
            logger.warning("dingtalk stream frame ignored: undecodable")
            return True
        frame_type = str(frame.get("type", "") or "")
        topic = _frame_topic(frame)
        message_id = _frame_message_id(frame)
        if frame_type == "SYSTEM" and topic == "ping":
            pong = _response(200, message_id, data=_frame_data(frame))
            return await self._write(pong)
        if frame_type == "SYSTEM" and topic == "disconnect":
            return False
        if frame_type == "CALLBACK" and topic in (
            BotMessageCallbackTopic,
            CardInstanceCallbackTopic,
        ):
            await self.slots.acquire()
            if ctx_cancelled(self.ctx):
                self.slots.release()
                return False
            task = asyncio.ensure_future(self._run_callback(frame, topic == CardInstanceCallbackTopic))
            self._handlers.add(task)
            task.add_done_callback(self._handlers.discard)
            return True
        resp = _response(
            404,
            message_id,
            content_type="application/json",
        )
        return await self._write(resp)

    async def _run_callback(self, frame: dict[str, Any], is_card: bool) -> None:
        try:
            if is_card:
                resp = await self.handle_card_callback(frame)
            else:
                resp = await self.handle_callback(frame)
            await self._write(resp)
        except Exception:
            pass
        finally:
            self.slots.release()

    async def handle_callback(self, frame: dict[str, Any]) -> dict[str, Any]:
        message_id = _frame_message_id(frame)
        ev, reason = dingtalk_event(
            self.bot,
            _frame_data(frame),
            message_id,
            self.channel.webhook_allowed,
        )
        if reason != "":
            logger.info("dingtalk inbound ignored reason=%s", reason)
            return _response(200, message_id, content_type="application/json")
        try:
            await self.acknowledge(ev)
        except Exception:
            return _response(
                500,
                message_id,
                content_type="application/json",
                message="persist_failed",
            )
        return _response(200, message_id, content_type="application/json")

    handleCallback = handle_callback

    async def handle_card_callback(self, frame: dict[str, Any]) -> dict[str, Any]:
        message_id = _frame_message_id(frame)
        status = "已收到，处理结果会以消息发给你"
        params: dict[str, str] = {}
        ev, reason = dingtalk_card_event(self.bot, _frame_data(frame), message_id)
        if reason != "":
            logger.info("dingtalk card callback ignored reason=%s", reason)
            status = "这张卡片已失效，请到平台查看运行状态"
        else:
            try:
                ack = await self.acknowledge_ack(ev)
            except Exception:
                status = "暂时无法处理，请稍后再点一次"
            else:
                if ack.ignored != "" and ack.toast != "":
                    status = ack.toast
                else:
                    status = (
                        "已提交「" + push_card_action_label(ev.action) + "」，处理结果会以消息发给你"
                    )
                    card_status = ""
                    if ack.card is not None:
                        card_status = getattr(ack.card, "status", "") or ""
                        if isinstance(ack.card, dict):
                            card_status = str(ack.card.get("status", "") or "")
                    if card_status != "":
                        status = card_status
                    elif ack.toast != "" and ack.accepted:
                        status = ack.toast
                    for key in PushCardKeys:
                        params["show_" + key] = "false"
        params["status"] = status
        payload = {
            "response": {
                "cardData": {"cardParamMap": params},
                "cardUpdateOptions": {"updateCardDataByKey": True},
            }
        }
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return _response(200, message_id, data=data, content_type="application/json")

    handleCardCallback = handle_card_callback

    async def acknowledge(self, ev: InboundEvent) -> None:
        await self.acknowledge_ack(ev)

    Acknowledge = acknowledge

    async def acknowledge_ack(self, ev: InboundEvent) -> InboundAck:
        ack_ctx = Context(self.ctx)
        task = asyncio.ensure_future(_maybe_await(self.sink(_ConnContext(ack_ctx), ev)))

        async def wait_sink() -> InboundAck:
            try:
                result = await task
                return result if isinstance(result, InboundAck) else InboundAck()
            finally:
                ack_ctx.cancel()

        try:
            return await asyncio.wait_for(wait_sink(), timeout=self.channel.ack_timeout)
        except TimeoutError as exc:
            if not task.done():
                task.cancel()
            raise DingTalkAckTimeout() from exc
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            raise

    acknowledgeAck = acknowledge_ack

    async def _write(self, resp: dict[str, Any]) -> bool:
        raw = json.dumps(resp, ensure_ascii=False, separators=(",", ":"))
        async with self.write_mu:
            try:
                send = self.ws.send
                await _maybe_await(send(raw))
                return True
            except Exception:
                return False

    async def reply(self, ctx: Any, msg: OutboundMessage) -> SendResult:
        return await self.channel.reply_webhook(ctx, msg)

    Reply = reply


def dingtalk_event(
    bot: Any,
    raw: bytes | str,
    frame_id: str,
    webhook_allowed: Callable[[Any], bool] | None,
) -> tuple[InboundEvent, str]:
    """Map one bot callback to the channel-neutral event. A non-empty reason
    means the callback is acknowledged and dropped."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw_text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return InboundEvent(), "undecodable"
    elif isinstance(raw, str):
        raw_text = raw
    else:
        return InboundEvent(), "undecodable"
    m = _decode_object(raw_text)
    if m is None:
        return InboundEvent(), "undecodable"
    staff_id = str(m.get("senderStaffId", "") or "")
    if staff_id == "":
        return InboundEvent(), "missing_staff_id"
    sender_corp = str(m.get("senderCorpId", "") or "")
    chatbot_corp = str(m.get("chatbotCorpId", "") or "")
    if sender_corp != "" and chatbot_corp != "" and sender_corp != chatbot_corp:
        return InboundEvent(), "sender_corp_mismatch"
    app_id = bot.bot_id
    robot_code = str(m.get("robotCode", "") or "")
    if robot_code != "":
        app_id = robot_code
    sender_nick = str(m.get("senderNick", "") or "").strip()
    sender_name = sender_nick[:191]
    ev = InboundEvent(
        channel=ChannelDingTalk,
        app_id=app_id,
        tenant_key=chatbot_corp,
        event_id=frame_id,
        message_id=str(m.get("msgId", "") or ""),
        sender_id=staff_id,
        sender_name=sender_name,
        chat_id=str(m.get("conversationId", "") or ""),
        msg_type=str(m.get("msgtype", "") or ""),
    )
    conv_type = str(m.get("conversationType", "") or "")
    if conv_type == "1":
        ev.chat_type = "single"
    elif conv_type == "2":
        ev.chat_type = "group"
        is_in_at = m.get("isInAtList") is True
        ev.mentioned = is_in_at or ('"isInAtList"' not in raw_text)
    else:
        ev.chat_type = conv_type
    if ev.msg_type == "text":
        text = m.get("text")
        if isinstance(text, dict):
            ev.text = str(text.get("content", "") or "").strip()
    webhook = str(m.get("sessionWebhook", "") or "")
    if webhook != "":
        u = _parse_url(webhook)
        if u is None or webhook_allowed is None or not webhook_allowed(u):
            return InboundEvent(), "untrusted_webhook"
        ev.route.webhook = webhook
        expires_raw = m.get("sessionWebhookExpiredTime")
        if isinstance(expires_raw, (int, float)) and not isinstance(expires_raw, bool) and expires_raw > 0:
            ev.route.expires_at = from_unix_ms(int(expires_raw))
    return ev, ""


dingtalkEvent = dingtalk_event


def dingtalk_card_event(bot: Any, raw: bytes | str, frame_id: str) -> tuple[InboundEvent, str]:
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw_text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return InboundEvent(), "undecodable"
    elif isinstance(raw, str):
        raw_text = raw
    else:
        return InboundEvent(), "undecodable"
    req = _decode_object(raw_text)
    if req is None:
        return InboundEvent(), "undecodable"
    content = _decode_object(str(req.get("content", "") or "")) or {}
    private = content.get("cardPrivateData")
    private = private if isinstance(private, dict) else {}
    params = private.get("params")
    params = params if isinstance(params, dict) else {}
    action_raw = params.get("action")
    action = action_raw if isinstance(action_raw, str) else ""
    if action == "":
        ids = private.get("actionIds")
        if isinstance(ids, list) and len(ids) > 0 and isinstance(ids[0], str):
            action = ids[0]
    action = action.strip()
    if not push_card_key(action):
        return InboundEvent(), "unknown_action"
    out_track_id = str(req.get("outTrackId", "") or "")
    user_id = str(req.get("userId", "") or "")
    if out_track_id == "" or user_id == "" or frame_id == "":
        return InboundEvent(), "missing_identity"
    ev = InboundEvent(
        channel=ChannelDingTalk,
        app_id=bot.bot_id,
        tenant_key=str(req.get("corpId", "") or ""),
        event_id=frame_id,
        message_id="card:" + frame_id,
        sender_id=user_id,
        chat_id=user_id,
        chat_type="single",
        msg_type="card_action",
        action=action,
        delivery_id=dingtalk_card_delivery(out_track_id),
    )
    return ev, ""


dingtalkCardEvent = dingtalk_card_event


def _is_dial_failure(err: BaseException | None) -> bool:
    if err is None:
        return False
    if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError, socket.gaierror)):
        return True
    if isinstance(err, OSError):
        return err.errno in (
            errno.ECONNREFUSED,
            errno.ENETUNREACH,
            errno.EHOSTUNREACH,
            errno.EADDRNOTAVAIL,
        )
    return False


def classify_dingtalk_transport(err: BaseException | None) -> SendResult:
    if _is_dial_failure(err):
        return SendResult(
            outcome=NotDelivered,
            code="dial_failed",
            retryable=True,
            safe_detail="无法连接钉钉开放平台",
        )
    return SendResult(
        outcome=Unknown,
        code="transport",
        safe_detail="钉钉回复请求未返回结果",
    )


classifyDingTalkTransport = classify_dingtalk_transport

dingtalkRetryable = {130101: True}
dingtalk_retryable = dingtalkRetryable


def classify_dingtalk_response(status: int, data: bytes | str) -> SendResult:
    if status == 429:
        return SendResult(
            outcome=NotDelivered,
            code="429",
            retryable=True,
            safe_detail="钉钉限流，稍后重试",
        )
    if status >= 500:
        return SendResult(
            outcome=Unknown,
            code=str(status),
            safe_detail="钉钉返回服务端错误，送达结果未知",
        )
    if status != 200:
        code_s = str(status)
        return SendResult(
            outcome=Rejected,
            code=code_s,
            safe_detail="钉钉拒绝了这次回复（HTTP " + code_s + "）",
        )
    parsed = _decode_object(data)
    if parsed is None:
        return SendResult(
            outcome=Unknown,
            code="unparsed",
            safe_detail="钉钉回复响应无法识别，送达结果未知",
        )
    errcode = parsed.get("errcode")
    if not isinstance(errcode, int) or isinstance(errcode, bool):
        return SendResult(
            outcome=Unknown,
            code="unparsed",
            safe_detail="钉钉回复响应无法识别，送达结果未知",
        )
    if errcode == 0:
        return SendResult(outcome=Delivered)
    detail = "钉钉拒绝了这次回复（错误码 " + str(errcode) + "）"
    if dingtalkRetryable.get(errcode):
        return SendResult(
            outcome=NotDelivered,
            code=str(errcode),
            retryable=True,
            safe_detail=detail,
        )
    if errcode == -1:
        return SendResult(
            outcome=Unknown,
            code="-1",
            safe_detail="钉钉系统繁忙，送达结果未知",
        )
    return SendResult(outcome=Rejected, code=str(errcode), safe_detail=detail)


classifyDingTalkResponse = classify_dingtalk_response

# ----------------------------------------------------------------------
# DingTalk proactive push token cache and response mapping

_dingtalk_tokens: dict[str, dict[str, Any]] = {}


def dingtalk_token_key(bot: Any) -> str:
    return bot.id + "|" + bot.bot_id + "|" + str(bot.credential_version)


dingtalkTokenKey = dingtalk_token_key


def forget_dingtalk_token(bot: Any) -> None:
    _dingtalk_tokens.pop(bot.id, None)


forgetDingTalkToken = forget_dingtalk_token


def classify_dingtalk_push(status: int, data: bytes | str, staff_id: str) -> SendResult:
    parsed = _decode_object(data) or {}
    code = parsed.get("code")
    code_s = code if isinstance(code, str) else ""
    if status == 429:
        return SendResult(
            outcome=NotDelivered,
            code="429",
            retryable=True,
            safe_detail="钉钉限流，稍后重试",
        )
    if status >= 500:
        return SendResult(
            outcome=Unknown,
            code=str(status),
            safe_detail="钉钉返回服务端错误，送达结果未知",
        )
    if status == 401 or (status >= 400 and "accesstoken" in code_s.lower()):
        return SendResult(
            outcome=NotDelivered,
            code="token_invalid",
            retryable=True,
            safe_detail="钉钉访问凭证已失效，稍后重试",
        )
    if status != 200:
        if code_s == "":
            code_s = str(status)
        truncated = truncate_bytes(code_s, 64)
        return SendResult(
            outcome=Rejected,
            code=truncated,
            safe_detail="钉钉拒绝了这次发送（" + truncated + "）",
        )
    invalid = parsed.get("invalidStaffIdList")
    if isinstance(invalid, list) and staff_id in invalid:
        return SendResult(
            outcome=Rejected,
            code="invalid_staff",
            safe_detail="钉钉不接受该成员：成员不在应用可见范围内或已离职",
        )
    flow = parsed.get("flowControlledStaffIdList")
    if isinstance(flow, list) and staff_id in flow:
        return SendResult(
            outcome=NotDelivered,
            code="flow_controlled",
            retryable=True,
            safe_detail="钉钉对该成员限流，稍后重试",
        )
    process_query_key = parsed.get("processQueryKey")
    if not isinstance(process_query_key, str) or process_query_key == "":
        return SendResult(
            outcome=Unknown,
            code="unparsed",
            safe_detail="钉钉发送响应无法识别，送达结果未知",
        )
    return SendResult(
        outcome=Delivered,
        platform_message_id=truncate_bytes(process_query_key, 191),
    )


classifyDingTalkPush = classify_dingtalk_push


def new_dingtalk_channel() -> dingtalkChannel:
    return dingtalkChannel()


newDingTalkChannel = new_dingtalk_channel

__all__ = [
    "BotMessageCallbackTopic",
    "CardInstanceCallbackTopic",
    "DingTalkAckTimeout",
    "DingTalkPlatformError",
    "classifyDingTalkPush",
    "classifyDingTalkResponse",
    "classifyDingTalkTransport",
    "classify_dingtalk_push",
    "classify_dingtalk_response",
    "classify_dingtalk_transport",
    "dingtalkCardEvent",
    "dingtalkChannel",
    "dingtalkConn",
    "dingtalkDefaultAPI",
    "dingtalkEvent",
    "dingtalkMaxResponse",
    "dingtalkRetryable",
    "dingtalkTokenKey",
    "dingtalkUserAgent",
    "dingtalk_card_event",
    "dingtalk_event",
    "dingtalk_retryable",
    "dingtalk_token_key",
    "errDingTalkAckTimeout",
    "forgetDingTalkToken",
    "forget_dingtalk_token",
    "newDingTalkChannel",
    "new_dingtalk_channel",
    "officialDingTalkWebhook",
    "official_dingtalk_webhook",
    "random_id",
    "sendTimeout",
    "setDingTalkWSConnect",
    "set_ws_connect",
]