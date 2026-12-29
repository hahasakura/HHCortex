from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from ..domain.models import NotificationBot
from .channel import (
    ChannelFeishu,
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
from .clarify_card import clarify_action
from .context import Context, ContextCancelled, ctx_cancelled
from .push_card import (
    PushCard,
    PushCardAnswerField,
    draft_action,
    draft_select_action,
    feishu_card_json,
    feishu_card_object,
    push_card_key,
)
from .util import parse_json_object

logger = logging.getLogger(__name__)

FEISHU_BASE_URL = "https://open.feishu.cn"
sendTimeout = 10.0

feishu_retryable = {
    99991400: True,
    99991661: True,
    99991663: True,
    99991664: True,
    99991668: True,
}
feishuRetryable = feishu_retryable


class FeishuAckTimeout(Exception):
    def __init__(self, message: str = "飞书事件入库超时，等待平台重投") -> None:
        super().__init__(message)


errFeishuAckTimeout = FeishuAckTimeout


def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return value
    async def done() -> Any:
        return value

    return done()


def _deref(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


class _AckContext(Context):
    """A context object that also reports its deadline."""

    def __init__(self, parent: Any, seconds: float) -> None:
        super().__init__(parent)
        self._deadline = time.monotonic() + seconds

    def deadline(self) -> float:
        return self._deadline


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


class feishuChannel:
    """Feishu self-built application long connection and reply adapter."""

    def __init__(self) -> None:
        self.base: str = FEISHU_BASE_URL
        self.http: httpx.AsyncClient | None = None
        self.ack_timeout: float = 2.5
        self.ready_wait: float = 15.0
        self.ws_connect: Callable[[str], Awaitable[Any]] | None = None
        self._tokens: dict[str, tuple[str, float]] = {}

    def kind(self) -> str:
        return ChannelFeishu

    Kind = kind

    def _client(self) -> tuple[httpx.AsyncClient, bool]:
        if self.http is not None:
            return self.http, False
        return (
            httpx.AsyncClient(timeout=sendTimeout, follow_redirects=False),
            True,
        )

    async def _post_json(
        self,
        ctx: Any,
        path: str,
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any] | None, BaseException | None]:
        client, own = self._client()
        url = self.base.rstrip("/") + path
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        try:
            resp = await client.post(url, content=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=req_headers)
            data: dict[str, Any] | None
            try:
                parsed = json.loads(resp.content.decode("utf-8")) if resp.content else None
                data = parsed if isinstance(parsed, dict) else None
            except (ValueError, UnicodeDecodeError):
                data = None
            return resp.status_code, data, None
        except BaseException as err:
            if isinstance(err, asyncio.CancelledError):
                raise
            return 0, None, err
        finally:
            if own:
                await client.aclose()

    async def _get_json(
        self, ctx: Any, path: str, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, Any] | None, BaseException | None]:
        client, own = self._client()
        url = self.base.rstrip("/") + path
        try:
            resp = await client.get(url, headers=headers or {})
            try:
                parsed = json.loads(resp.content.decode("utf-8")) if resp.content else None
                data = parsed if isinstance(parsed, dict) else None
            except (ValueError, UnicodeDecodeError):
                data = None
            return resp.status_code, data, None
        except BaseException as err:
            if isinstance(err, asyncio.CancelledError):
                raise
            return 0, None, err
        finally:
            if own:
                await client.aclose()

    async def _token(self, ctx: Any, bot: Any, cred: Credential, *, force: bool = False) -> tuple[str, Exception | None]:
        key = bot.bot_id + "|" + cred.secret
        if not force:
            cached = self._tokens.get(key)
            if cached is not None and time.time() < cached[1]:
                return cached[0], None
        _status, data, err = await self._post_json(
            ctx,
            "/open-apis/auth/v3/tenant_access_token/internal",
            {"app_id": bot.bot_id, "app_secret": cred.secret},
        )
        if err is not None or data is None:
            return "", Exception("飞书开放平台暂不可用，请稍后重试")
        code = data.get("code")
        if not isinstance(code, int) or isinstance(code, bool):
            code = 0
        token = str(data.get("tenant_access_token", "") or "")
        if code != 0 or token == "":
            return "", Exception(f"飞书拒绝了 App ID 或 App Secret（错误码 {code}）")
        expire = data.get("expire")
        ttl = float(expire) if isinstance(expire, (int, float)) and not isinstance(expire, bool) and expire > 0 else 7200.0
        self._tokens[key] = (token, time.time() + max(ttl - 300.0, 1.0))
        return token, None

    async def verify(self, ctx: Any, bot: NotificationBot, cred: Credential) -> Verification:
        token, err = await self._token(ctx, bot, cred)
        if err is not None:
            raise err
        out = Verification()
        _status, data, gerr = await self._get_json(
            ctx,
            "/open-apis/tenant/v2/tenant/query",
            {"Authorization": "Bearer " + token},
        )
        if gerr is None and data is not None and data.get("code") == 0:
            tenant = ((data.get("data") or {}).get("tenant")) if isinstance(data.get("data"), dict) else None
            if isinstance(tenant, dict):
                out.tenant_key = str(tenant.get("tenant_key", "") or "")
                out.tenant_name = str(tenant.get("name", "") or "")
        return out

    Verify = verify

    async def acknowledge(self, ctx: Any, inbound: InboundEvent, sink: Any) -> InboundAck:
        ack_ctx = _AckContext(ctx, self.ack_timeout)
        task = asyncio.ensure_future(_maybe_await(sink(ack_ctx, inbound)))
        done, _pending = await asyncio.wait({task}, timeout=self.ack_timeout)
        if task not in done:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            raise errFeishuAckTimeout()
        return task.result()

    # ------------------------------------------------------------------
    # message API (reply / proactive push)

    def _message_call(
        self,
        ctx: Any,
        bot: NotificationBot,
        cred: Credential,
        path: str,
        body: dict[str, Any],
    ) -> Any:
        async def run() -> SendResult:
            token, err = await self._token(ctx, bot, cred)
            if err is not None:
                return classify_feishu_transport(err)
            status, data, terr = await self._post_json(
            ctx, path, body, {"Authorization": "Bearer " + token}
        )
            if terr is not None or data is None:
                return classify_feishu_transport(terr or RuntimeError("transport"))
            code = data.get("code")
            if not isinstance(code, int) or isinstance(code, bool):
                code = 0 if status == 200 else status
            if code in feishu_retryable and code != 0:
                token2, err2 = await self._token(ctx, bot, cred, force=True)
                if err2 is None:
                    _status2, data2, terr2 = await self._post_json(
                        ctx, path, body, {"Authorization": "Bearer " + token2}
                    )
                    if terr2 is None and data2 is not None:
                        code2 = data2.get("code")
                        if isinstance(code2, int) and not isinstance(code2, bool):
                            if code2 != 0:
                                return classify_feishu_code(code2)
                            out = SendResult(outcome=Delivered)
                            payload = data2.get("data")
                            if isinstance(payload, dict):
                                out.platform_message_id = _deref(payload.get("message_id"))
                            return out
            if code != 0:
                return classify_feishu_code(code)
            out = SendResult(outcome=Delivered)
            payload = data.get("data")
            if isinstance(payload, dict):
                out.platform_message_id = _deref(payload.get("message_id"))
            return out

        return run()

    def build_reply_request(self, msg: OutboundMessage) -> tuple[str, dict[str, Any]] | SendResult:
        if msg.route.message_id == "":
            return SendResult(
                outcome=Rejected,
                code="route_missing",
                safe_detail="缺少飞书原消息标识，无法在原会话回复",
            )
        msg_type = "text"
        content = ""
        if msg.card is not None:
            msg_type = "interactive"
            content = feishu_card_json(msg.card).decode("utf-8")
        else:
            content = json.dumps({"text": msg.text}, ensure_ascii=False, separators=(",", ":"))
        body: dict[str, Any] = {"msg_type": msg_type, "content": content}
        if msg.send_key != "":
            body["uuid"] = msg.send_key
        return "/open-apis/im/v1/messages/" + msg.route.message_id + "/reply", body

    async def reply(
        self, conn: feishuConn, ctx: Any, msg: OutboundMessage
    ) -> SendResult:
        built = self.build_reply_request(msg)
        if isinstance(built, SendResult):
            return built
        path, body = built
        return await self._message_call(ctx, conn.bot, conn.cred, path, body)

    async def push(
        self, ctx: Any, bot: NotificationBot, cred: Credential, msg: OutboundMessage
    ) -> SendResult:
        if (msg.chat_id or "").strip() == "":
            return SendResult(outcome=Rejected, code="target_missing", safe_detail="缺少飞书接收成员")
        msg_type = "text"
        if msg.card is not None:
            msg_type = "interactive"
            content = feishu_card_json(msg.card).decode("utf-8")
        else:
            content = json.dumps({"text": msg.text}, ensure_ascii=False, separators=(",", ":"))
        receive_type = "chat_id" if msg.chat_type == "group" else "open_id"
        body: dict[str, Any] = {
            "receive_id": msg.chat_id,
            "msg_type": msg_type,
            "content": content,
        }
        if msg.send_key != "":
            body["uuid"] = msg.send_key
        path = "/open-apis/im/v1/messages?receive_id_type=" + receive_type
        return await self._message_call(ctx, bot, cred, path, body)

    Push = push

    # ------------------------------------------------------------------
    # long connection

    async def _ws_url(self, ctx: Any, bot: NotificationBot, cred: Credential) -> str:
        _status, data, err = await self._post_json(
            ctx,
            "/callback/ws/endpoint",
            {"AppID": bot.bot_id, "AppSecret": cred.secret},
        )
        if err is not None or data is None or data.get("code") != 0:
            raise RuntimeError("飞书长连接建立失败")
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        url = str(payload.get("URL", "") or payload.get("url", "") or "")
        if url == "":
            raise RuntimeError("飞书长连接建立失败")
        return url

    async def connect(self, ctx: Any, bot: NotificationBot, cred: Credential, sink: Any) -> feishuConn:
        connector = self.ws_connect or _default_ws_connect

        async def establish() -> tuple[Any, str]:
            url = await self._ws_url(ctx, bot, cred)
            ws = await connector(url)
            return ws, url

        try:
            ws, _url = await asyncio.wait_for(establish(), timeout=self.ready_wait)
        except TimeoutError as exc:
            raise RuntimeError("飞书长连接建立超时") from exc
        except ContextCancelled:
            raise
        except Exception as err:
            if ctx_cancelled(ctx):
                raise ContextCancelled("context canceled") from err
            if str(err) == "飞书长连接建立失败":
                raise
            raise RuntimeError("飞书长连接建立失败") from err
        conn = feishuConn(self, bot, cred, ws)
        conn.start(ctx, sink)
        return conn

    Connect = connect


class _FrameStream:
    """Small wrapper around a websocket-like object used by feishuConn."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws

    async def send_json(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        send = getattr(self.ws, "send", None)
        if send is not None:
            result = send(raw)
            if inspect.isawaitable(result):
                await result
            return
        send_str = getattr(self.ws, "send_str", None)
        if send_str is not None:
            result = send_str(raw)
            if inspect.isawaitable(result):
                await result
            return
        self.ws.send(raw)

    async def recv(self) -> Any:
        return await self.ws.recv()

    async def close(self) -> None:
        close = getattr(self.ws, "close", None)
        if close is None:
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception:
            pass


def _decode_frame(raw: Any) -> tuple[dict[str, str], dict[str, Any]]:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        raise ValueError("frame is not an object")
    headers: dict[str, str] = {}
    raw_headers = data.get("headers") or data.get("Headers") or []
    if isinstance(raw_headers, list):
        for h in raw_headers:
            if isinstance(h, dict):
                key = str(h.get("key", h.get("Key", "")) or "").lower()
                if key != "":
                    headers[key] = str(h.get("value", h.get("Value", "")) or "")
    elif isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            headers[str(k).lower()] = str(v)
    payload = data.get("payload", data.get("Payload", data.get("data")))
    if isinstance(payload, str):
        text = payload
        try:
            decoded = json.loads(text)
            payload_obj: Any = decoded
        except ValueError:
            try:
                decoded = json.loads(base64.b64decode(text).decode("utf-8"))
                payload_obj = decoded
            except Exception:
                payload_obj = {}
    elif isinstance(payload, (bytes, bytearray)):
        try:
            payload_obj = json.loads(bytes(payload).decode("utf-8"))
        except Exception:
            payload_obj = {}
    elif isinstance(payload, dict):
        payload_obj = payload
    else:
        payload_obj = {}
    if not isinstance(payload_obj, dict):
        payload_obj = {}
    return headers, payload_obj


class feishuConn:
    def __init__(self, channel: feishuChannel, bot: NotificationBot, cred: Credential, ws: Any) -> None:
        self.channel = channel
        self.bot = bot
        self.cred = cred
        self.ws = _FrameStream(ws)
        self.done = asyncio.Event()
        self.err: BaseException | None = None
        self._ctx: Context | None = None
        self._task: asyncio.Task[Any] | None = None
        self._closed = False

    def Done(self) -> asyncio.Event:
        return self.done

    def _run_ctx(self, ctx: Any) -> Any:
        return _RunContext(ctx, self.ws)

    def start(self, ctx: Any, sink: Any) -> None:
        self._ctx = Context(ctx)

        async def reader() -> None:
            try:
                while True:
                    raw = await self.ws.recv()
                    if raw is None:
                        return
                    try:
                        headers, payload = _decode_frame(raw)
                    except Exception:
                        continue
                    frame_type = headers.get("type", "")
                    if frame_type not in ("event", "card"):
                        continue
                    frame_message_id = headers.get("message_id", "")
                    code = await self._dispatch(ctx, payload, sink)
                    await self._send_ack(frame_message_id, code)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self.err = exc
            finally:
                self.done.set()

        self._task = asyncio.ensure_future(reader())

    async def _dispatch(self, ctx: Any, payload: dict[str, Any], sink: Any) -> int:
        header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
        event_type = str(header.get("event_type", "") or "")
        try:
            if event_type == "card.action.trigger":
                inbound, ok = feishu_card_event(payload)
                if not ok:
                    return 200
                try:
                    await self.channel.acknowledge(ctx, inbound, sink)
                except Exception:
                    return 500
                return 200
            inbound, ok = feishu_event(payload)
            if not ok:
                return 200
            try:
                await self.channel.acknowledge(ctx, inbound, sink)
            except Exception:
                return 500
            return 200
        except Exception:
            return 500

    async def _send_ack(self, frame_message_id: str, code: int) -> None:
        try:
            raw_payload = json.dumps({"code": code}, separators=(",", ":")).encode("utf-8")
            frame = {
                "SeqID": 0,
                "LogID": 0,
                "service": 1,
                "method": 0,
                "headers": [
                    {"key": "type", "value": "response"},
                    {"key": "message_id", "value": frame_message_id},
                ],
                "payload": base64.b64encode(raw_payload).decode("ascii"),
            }
            await self.ws.send_json(frame)
        except Exception:
            pass

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._ctx is not None:
            self._ctx.cancel()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        await self.ws.close()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
        self.done.set()

    Close = close

    async def reply(self, ctx: Any, msg: OutboundMessage) -> SendResult:
        return await self.channel.reply(self, ctx, msg)

    Reply = reply


class _RunContext:
    """Adapter so long-lived tasks see cancellation of their parent context."""

    def __init__(self, parent: Any, ws: _FrameStream) -> None:
        self._parent = parent
        self._ws = ws

    def cancelled(self) -> bool:
        return ctx_cancelled(self._parent)

    def done(self) -> bool:
        return self.cancelled()


def _map_event(ev: Any) -> tuple[InboundEvent, bool]:
    if ev is None or not isinstance(ev, dict):
        return InboundEvent(), False
    header = ev.get("header")
    event = ev.get("event")
    if not isinstance(header, dict) or not isinstance(event, dict):
        return InboundEvent(), False
    message = event.get("message")
    sender = event.get("sender")
    if not isinstance(message, dict) or not isinstance(sender, dict):
        return InboundEvent(), False
    sender_id_obj = sender.get("sender_id")
    if not isinstance(sender_id_obj, dict):
        return InboundEvent(), False
    out = InboundEvent(
        channel=ChannelFeishu,
        app_id=str(header.get("app_id", "") or ""),
        tenant_key=str(header.get("tenant_key", "") or ""),
        event_id=str(header.get("event_id", "") or ""),
        message_id=_deref(message.get("message_id")),
        sender_id=_deref(sender_id_obj.get("open_id")),
        chat_id=_deref(message.get("chat_id")),
        msg_type=_deref(message.get("message_type")),
    )
    chat_type = _deref(message.get("chat_type"))
    if chat_type == "p2p":
        out.chat_type = "single"
    elif chat_type == "group":
        out.chat_type = "group"
    else:
        out.chat_type = chat_type
    if out.msg_type == "text":
        content = parse_json_object(_deref(message.get("content")))
        if isinstance(content.get("text"), str):
            out.text = content["text"]
    mentions = message.get("mentions")
    mentions = mentions if isinstance(mentions, list) else []
    mentioned_bot = False
    for m in mentions:
        if not isinstance(m, dict):
            continue
        if _deref(m.get("mentioned_type")) == "bot":
            mentioned_bot = True
        key = _deref(m.get("key"))
        if key != "":
            out.text = out.text.replace(key, "")
    out.text = out.text.strip()
    if out.chat_type == "group":
        known = any(isinstance(m, dict) and m.get("mentioned_type") is not None for m in mentions)
        out.mentioned = mentioned_bot or (len(mentions) > 0 and not known)
    out.route.message_id = out.message_id
    out.parent_id = _deref(message.get("parent_id"))
    return out, True


def feishu_event(ev: Any) -> tuple[InboundEvent, bool]:
    return _map_event(ev)


feishuEvent = feishu_event


def feishu_card_event(ev: Any) -> tuple[InboundEvent, bool]:
    if ev is None or not isinstance(ev, dict):
        return InboundEvent(), False
    header = ev.get("header")
    event = ev.get("event")
    if not isinstance(header, dict) or not isinstance(event, dict):
        return InboundEvent(), False
    action_obj = event.get("action")
    operator = event.get("operator")
    if not isinstance(action_obj, dict) or not isinstance(operator, dict):
        return InboundEvent(), False
    value = action_obj.get("value")
    value = value if isinstance(value, dict) else {}
    action = value.get("af_action") if isinstance(value.get("af_action"), str) else ""
    delivery = value.get("af_delivery") if isinstance(value.get("af_delivery"), str) else ""
    option = _deref(action_obj.get("option")).strip()
    if draft_action(action):
        delivery = value.get("af_draft") if isinstance(value.get("af_draft"), str) else ""
    elif clarify_action(action):
        delivery = value.get("af_clarify") if isinstance(value.get("af_clarify"), str) else ""
        option = value.get("af_ref") if isinstance(value.get("af_ref"), str) else ""
    if (draft_select_action(action) or clarify_action(action)) and option.strip() == "":
        return InboundEvent(), False
    open_id = _deref(operator.get("open_id"))
    event_id = _deref(header.get("event_id"))
    if not push_card_key(action) or delivery == "" or open_id == "" or event_id == "":
        return InboundEvent(), False
    out = InboundEvent(
        channel=ChannelFeishu,
        app_id=str(header.get("app_id", "") or ""),
        tenant_key=str(header.get("tenant_key", "") or ""),
        event_id=event_id,
        message_id="card:" + event_id,
        sender_id=open_id,
        chat_id=open_id,
        chat_type="single",
        msg_type="card_action",
        action=action,
        delivery_id=delivery,
        option=option.strip(),
    )
    if action == "answer":
        form = action_obj.get("form_value")
        if isinstance(form, dict) and isinstance(form.get(PushCardAnswerField), str):
            out.text = form[PushCardAnswerField].strip()
    context = event.get("context")
    if isinstance(context, dict):
        out.route.message_id = _deref(context.get("open_message_id"))
        out.card_chat_id = _deref(context.get("open_chat_id"))
    if out.tenant_key == "" and operator.get("tenant_key") is not None:
        out.tenant_key = _deref(operator.get("tenant_key"))
    return out, True


feishuCardEvent = feishu_card_event


def feishu_toast(kind: str, text: str) -> dict[str, Any]:
    return {"toast": {"type": kind, "content": text}}


FeishuToast = feishu_toast
feishuToast = feishu_toast


def feishu_card_answer(ack: InboundAck) -> dict[str, Any]:
    kind, text = "info", ack.toast
    if text == "":
        text = "已收到"
    if ack.ignored != "" and ack.card is None:
        kind = "warning"
    resp = feishu_toast(kind, text)
    if ack.card is not None:
        data = feishu_card_object(ack.card) if isinstance(ack.card, PushCard) else ack.card
        resp["card"] = {"type": "raw", "data": data}
    return resp


FeishuCardAnswer = feishu_card_answer
feishuCardAnswer = feishu_card_answer


def classify_feishu_transport(err: BaseException | None) -> SendResult:
    if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError, OSError)) and not isinstance(
        err, httpx.ReadError
    ):
        # Connection failures before any bytes were written are provably absent.
        if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError)):
            return SendResult(
                outcome=NotDelivered,
                code="dial_failed",
                retryable=True,
                safe_detail="无法连接飞书开放平台",
            )
        if isinstance(err, OSError) and "refused" in str(err).lower():
            return SendResult(
                outcome=NotDelivered,
                code="dial_failed",
                retryable=True,
                safe_detail="无法连接飞书开放平台",
            )
    return SendResult(outcome=Unknown, code="transport", safe_detail="飞书回复请求未返回结果")


classifyFeishuTransport = classify_feishu_transport


def classify_feishu_code(code: int) -> SendResult:
    detail = "飞书拒绝了这次回复（错误码 " + str(code) + "）"
    if feishu_retryable.get(code):
        return SendResult(outcome=NotDelivered, code=str(code), retryable=True, safe_detail=detail)
    if str(code).startswith("5") and code < 600:
        return SendResult(outcome=Unknown, code=str(code), safe_detail=detail)
    return SendResult(outcome=Rejected, code=str(code), safe_detail=detail)


classifyFeishuCode = classify_feishu_code


def new_feishu_channel() -> feishuChannel:
    return feishuChannel()


newFeishuChannel = new_feishu_channel

__all__ = [
    "FEISHU_BASE_URL",
    "FeishuAckTimeout",
    "FeishuCardAnswer",
    "FeishuToast",
    "classifyFeishuCode",
    "classifyFeishuTransport",
    "classify_feishu_code",
    "classify_feishu_transport",
    "errFeishuAckTimeout",
    "feishuCardAnswer",
    "feishuCardEvent",
    "feishuChannel",
    "feishuConn",
    "feishuEvent",
    "feishuRetryable",
    "feishuToast",
    "feishu_card_answer",
    "feishu_card_event",
    "feishu_event",
    "feishu_retryable",
    "feishu_toast",
    "newFeishuChannel",
    "new_feishu_channel",
    "sendTimeout",
]