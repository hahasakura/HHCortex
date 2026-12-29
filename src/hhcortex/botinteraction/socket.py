from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from .context import Context, ContextCancelled, ctx_cancelled
from .progress import StreamMixin
from .util import parse_json_object, random_id, utc_now

logger = logging.getLogger(__name__)

MAX_READ_LIMIT = 1 << 20
REQUEST_TIMEOUT = 10.0
PING_INTERVAL = 25.0


class ReplyError(Exception):
    def __init__(self, code: int = 0) -> None:
        super().__init__("企业微信拒绝了这次回复，请检查接收会话和 Bot 授权")
        self.code = code


class SendPhase(IntEnum):
    PHASE_BEFORE_WRITE = 0
    PHASE_WRITE = 1
    PHASE_AWAIT_ACK = 2


phaseBeforeWrite = SendPhase.PHASE_BEFORE_WRITE
phaseWrite = SendPhase.PHASE_WRITE
phaseAwaitAck = SendPhase.PHASE_AWAIT_ACK


class SendError(Exception):
    def __init__(self, phase: SendPhase, err: BaseException | str) -> None:
        self.phase = phase
        self.err = err if isinstance(err, BaseException) else Exception(err)
        super().__init__(str(err))


sendError = SendError


@dataclass
class Frame:
    cmd: str = ""
    headers: Any = field(default_factory=dict)
    body: Any = None
    code: int = 0

    @property
    def request_id(self) -> str:
        if isinstance(self.headers, dict):
            return str(self.headers.get("req_id", "") or "")
        return ""

    @property
    def body_text(self) -> str:
        if self.body is None:
            return ""
        if isinstance(self.body, str):
            return self.body
        return json.dumps(self.body, ensure_ascii=False)

    @property
    def body_object(self) -> dict[str, Any]:
        if isinstance(self.body, dict):
            return self.body
        if isinstance(self.body, str):
            return parse_json_object(self.body)
        return {}

    @classmethod
    def from_json(cls, raw: str | bytes) -> Frame:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("frame is not a JSON object")
        headers = data.get("headers")
        return cls(
            cmd=str(data.get("cmd", "") or ""),
            headers=headers if isinstance(headers, dict) else {},
            body=data.get("body"),
            code=int(data.get("errcode", 0) or 0),
        )


@dataclass
class Incoming:
    message_id: str = ""
    bot_id: str = ""
    chat_id: str = ""
    chat_type: str = ""
    user_id: str = ""
    msg_type: str = ""
    text_content: str = ""
    voice_content: str = ""
    quote_content: str = ""
    event_type: str = ""
    event_key: str = ""
    event_task_id: str = ""
    card_event_key: str = ""
    card_event_task_id: str = ""
    card_type: str = ""
    selected_items: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_body(cls, body: Any) -> Incoming | None:
        if not isinstance(body, dict):
            return None
        from_obj = body.get("from")
        user_id = ""
        if isinstance(from_obj, dict):
            user_id = str(from_obj.get("userid", "") or "")
        text = body.get("text")
        text_content = str(text.get("content", "") or "") if isinstance(text, dict) else ""
        voice = body.get("voice")
        voice_content = str(voice.get("content", "") or "") if isinstance(voice, dict) else ""
        quote = body.get("quote")
        quote_content = ""
        if isinstance(quote, dict) and isinstance(quote.get("text"), dict):
            quote_content = str(quote["text"].get("content", "") or "")
        event = body.get("event") if isinstance(body.get("event"), dict) else {}
        card = event.get("template_card_event") if isinstance(event.get("template_card_event"), dict) else {}
        selected_items: list[dict[str, Any]] = []
        selected = card.get("selected_items")
        if isinstance(selected, dict):
            raw_items = selected.get("selected_item")
            if isinstance(raw_items, list):
                selected_items = [item for item in raw_items if isinstance(item, dict)]
        return cls(
            message_id=str(body.get("msgid", "") or ""),
            bot_id=str(body.get("aibotid", "") or ""),
            chat_id=str(body.get("chatid", "") or ""),
            chat_type=str(body.get("chattype", "") or ""),
            user_id=user_id,
            msg_type=str(body.get("msgtype", "") or ""),
            text_content=text_content,
            voice_content=voice_content,
            quote_content=quote_content,
            event_type=str(event.get("eventtype", "") or ""),
            event_key=str(event.get("event_key", "") or ""),
            event_task_id=str(event.get("task_id", "") or ""),
            card_event_key=str(card.get("event_key", "") or ""),
            card_event_task_id=str(card.get("task_id", "") or ""),
            card_type=str(card.get("card_type", "") or ""),
            selected_items=selected_items,
        )


def sorted_json_keys(raw: Any) -> tuple[list[str], dict[str, Any] | None]:
    fields = raw if isinstance(raw, dict) else None
    if fields is None and isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            fields = parsed
    keys = sorted(fields.keys()) if fields else []
    return keys, fields


def _keys_text(keys: list[str]) -> str:
    return "[" + " ".join(keys) + "]"


def log_frame_keys(f: Frame) -> None:
    keys, body = sorted_json_keys(f.body)
    event_raw = body.get("event") if isinstance(body, dict) else None
    event_keys, event = sorted_json_keys(event_raw)
    card_raw = event.get("template_card_event") if isinstance(event, dict) else None
    card_keys, _ = sorted_json_keys(card_raw)
    logger.info(
        "wecom frame cmd=%s body_keys=%s event_keys=%s card_keys=%s",
        f.cmd,
        _keys_text(keys),
        _keys_text(event_keys),
        _keys_text(card_keys),
    )


async def _default_ws_connect(url: str) -> Any:
    from websockets.asyncio.client import connect

    kwargs: dict[str, Any] = {
        "max_size": MAX_READ_LIMIT,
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
    """Test seam for injecting a websocket dialer."""
    global _ws_connect
    _ws_connect = fn


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class Socket(StreamMixin):
    def __init__(self, conn: Any, cancel_ctx: Context) -> None:
        self.streams: dict[str, Any] = {}
        self.conn = conn
        self.write_mu = asyncio.Lock()
        self.mu = asyncio.Lock()
        self.pending: dict[str, asyncio.Queue[int]] = {}
        self.done = asyncio.Event()
        self.cancel_ctx = cancel_ctx
        self.reader_task: asyncio.Task[Any] | None = None
        self.ping_task: asyncio.Task[Any] | None = None
        self.closed = False

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.cancel_ctx.cancel()
        await self._close_conn()

    async def _close_conn(self) -> None:
        conn_close = getattr(self.conn, "close", None)
        if conn_close is None:
            return
        try:
            result = conn_close()
            if inspect.isawaitable(result):
                await result
        except Exception:
            pass

    async def request(self, ctx: Any, cmd: str, req_id: str = "", body: Any = None) -> None:
        if ctx_cancelled(ctx):
            raise SendError(phaseBeforeWrite, ContextCancelled("context canceled"))
        if req_id == "":
            req_id = random_id()
        ack: asyncio.Queue[int] = asyncio.Queue(maxsize=1)
        async with self.mu:
            if req_id in self.pending:
                raise SendError(phaseBeforeWrite, "相同回复仍在等待回执")
            self.pending[req_id] = ack
        try:
            payload: dict[str, Any] = {"cmd": cmd, "headers": {"req_id": req_id}}
            if body is not None:
                payload["body"] = body
            async with self.write_mu:
                try:
                    send = self.conn.send
                    result = send(
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    )
                    await _maybe_await(result)
                except Exception as exc:
                    raise SendError(phaseWrite, "企业微信回复连接中断") from exc
            deadline = asyncio.get_running_loop().time() + REQUEST_TIMEOUT
            while True:
                if ctx_cancelled(ctx):
                    raise SendError(phaseAwaitAck, ContextCancelled("context canceled"))
                if self.done.is_set():
                    raise SendError(phaseAwaitAck, "企业微信连接已关闭")
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise SendError(phaseAwaitAck, "企业微信回复回执超时")
                try:
                    code = await asyncio.wait_for(ack.get(), timeout=min(remaining, 0.05))
                except TimeoutError:
                    continue
                if code != 0:
                    raise ReplyError(code)
                return
        finally:
            async with self.mu:
                self.pending.pop(req_id, None)

    async def send(self, ctx: Any, chat_id: str, text: str) -> None:
        await self.request(
            ctx,
            "aibot_send_msg",
            "",
            {"chatid": chat_id, "msgtype": "markdown", "markdown": {"content": text}},
        )


def _start_reader(
    s: Socket, on_frame: Callable[[Socket, Frame], Any], socket_ctx: Context
) -> asyncio.Task[Any]:
    async def reader() -> None:
        try:
            while True:
                try:
                    raw = await s.conn.recv()
                except Exception:
                    return
                try:
                    f = Frame.from_json(raw)
                except Exception:
                    return
                async with s.mu:
                    ack = s.pending.get(f.request_id)
                if f.cmd != "" and f.cmd != "aibot_msg_callback":
                    log_frame_keys(f)
                if f.cmd in ("aibot_msg_callback", "aibot_event_callback"):
                    try:
                        result = on_frame(s, f)
                        if inspect.isawaitable(result):
                            await result
                    except Exception:
                        logger.exception("wecom frame handler failed cmd=%s", f.cmd)
                elif ack is not None:
                    try:
                        ack.put_nowait(f.code)
                    except asyncio.QueueFull:
                        pass
        finally:
            s.done.set()
            socket_ctx.cancel()
            await s._close_conn()

    return asyncio.ensure_future(reader())


async def _ping_loop(s: Socket, socket_ctx: Context) -> None:
    while not s.done.is_set() and not ctx_cancelled(socket_ctx):
        try:
            await asyncio.wait_for(socket_ctx.wait(), timeout=PING_INTERVAL)
            return
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            return
        if s.done.is_set() or ctx_cancelled(socket_ctx):
            return
        try:
            await s.request(socket_ctx, "ping", "", None)
        except Exception:
            await s.close()
            return


async def dial(
    ctx: Any,
    url: str,
    bot_id: str,
    secret: str,
    on_frame: Callable[[Socket, Frame], Any],
) -> Socket:
    try:
        conn = await _ws_connect(url)
    except Exception as exc:
        raise RuntimeError("企业微信长连接建立失败") from exc
    socket_ctx = Context(ctx)
    s = Socket(conn, socket_ctx)
    s.reader_task = _start_reader(s, on_frame, socket_ctx)
    try:
        await s.request(ctx, "aibot_subscribe", "", {"bot_id": bot_id, "secret": secret})
    except Exception as exc:
        await s.close()
        raise RuntimeError("企业微信长连接认证失败") from exc
    s.ping_task = asyncio.ensure_future(_ping_loop(s, socket_ctx))
    return s


__all__ = [
    "Frame",
    "Incoming",
    "ReplyError",
    "SendError",
    "SendPhase",
    "Socket",
    "dial",
    "log_frame_keys",
    "phaseAwaitAck",
    "phaseBeforeWrite",
    "phaseWrite",
    "random_id",
    "sendError",
    "sorted_json_keys",
    "utc_now",
]