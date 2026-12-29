from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..domain.bot_node_question import node_answer_hint
from ..domain.constants import (
    BotChannelFeishu,
    BotChannelWeCom,
    BotReady,
    BotRunning,
)
from ..domain.models import BotInteraction
from ..domain.notification import channel_kind, connection_fingerprint, lease_key
from ..domain.notification_template import notification_text
from ..domain.run import node_run_question
from ..repo.bot_interactions import (
    BotLeaseLost,
    BotSendPolicy,
)
from . import cards as _cards
from . import clarify_card as _clarify
from . import delivery as _delivery
from . import inbound as _inbound
from . import persistence as _persistence
from . import push_card as _push_card
from . import retention as _retention
from .channel import (
    ChannelDingTalk,
    ChannelFeishu,
    ChannelNotReady,
    ChannelWeCom,
    ChannelWeComWebhook,
    Credential,
    Delivered,
    InboundAck,
    InboundEvent,
    NotDelivered,
    OutboundMessage,
    PushSender,
    SendResult,
    Unknown,
)
from .channel_dingtalk import new_dingtalk_channel
from .channel_feishu import new_feishu_channel
from .channel_wecom import wecom_event, wecomChannel
from .channel_wecom_webhook import new_wecom_webhook_channel
from .clarify_card import (
    ActionChatPost,
    ActionClarifyPost,
    ClarifyAction,
)
from .context import Context, ContextCancelled, DeadlineExceeded, ctx_cancelled, with_timeout_ctx
from .delivery import actionSystemNotice, send_policy, sendTimeout
from .notification_delivery import (
    check_we_com_origin_target as _check_we_com_origin_target,
)
from .notification_delivery import (
    notification_card_task_matches as _notification_card_task_matches,
)
from .notification_delivery import (
    notification_send_rejection,
)
from .push_card import (
    DraftAction,
    PushCard,
    PushCardAction,
    validate_public_url,
)
from .sqlite_guard import guard_store
from .util import DefaultMessageError, random_id, utc_now
from .wecom_card import send_wecom_card, wecom_card_answer

logger = logging.getLogger(__name__)

Generate = Callable[..., Any]
Action = Callable[..., Any]
NativeLogCleaner = Callable[..., Any]


class ErrCardActionDeferred(DefaultMessageError):
    _default_message = "等待账号确认或项目授权"


ErrCardActionDeferredValue = ErrCardActionDeferred


@dataclass
class _Connection:
    bot: Any
    cancel: Callable[[], None]
    done: asyncio.Event = field(default_factory=asyncio.Event)
    conn: Any = None
    task: asyncio.Task[Any] | None = None


def new_conversation_command(content: str) -> bool:
    text = (content or "").strip()
    if text.startswith("@"):
        if " " in text:
            _prefix, _sep, rest = text.partition(" ")
            text = rest.strip()
        if "\n" in text:
            _prefix, _sep, rest = text.partition("\n")
            text = rest.strip()
    return text == "/new" or text == "开启新会话" or text == "新会话"


NewConversationCommand = new_conversation_command


def _is_card_conn(conn: Any) -> bool:
    return callable(getattr(conn, "send_card", None)) and callable(getattr(conn, "update_action_card", None))


def _is_progress_conn(conn: Any) -> bool:
    return callable(getattr(conn, "progress_turn", None))


def _conn_done_event(conn: Any) -> asyncio.Event | None:
    done = getattr(conn, "done", None)
    if callable(done):
        try:
            done = done()
        except Exception:
            return None
    if isinstance(done, asyncio.Event):
        return done
    if hasattr(done, "is_set"):
        return done
    return None


async def _cancel_and_wait(task: asyncio.Task[Any] | None, timeout: float = 5.0) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await asyncio.wait_for(task, timeout=timeout)
    except (TimeoutError, asyncio.CancelledError, Exception):
        pass


async def _sleep_cancelled(seconds: float, ctx: Any, done: Any = None) -> bool:
    """Sleep up to *seconds*; returns False when cancelled or *done* set."""
    deadline = asyncio.get_running_loop().time() + max(seconds, 0.0)
    while True:
        if ctx_cancelled(ctx):
            return False
        if done is not None and done.is_set():
            return False
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return True
        await asyncio.sleep(min(remaining, 0.02))


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class Service:
    """Bot interaction service."""

    def __init__(self, store: Any = None) -> None:
        endpoint = (os.environ.get("AGENTFLOW_WECOM_WS_URL", "") or "").strip()
        if endpoint == "":
            endpoint = "wss://openws.work.weixin.qq.com"
        self.store = guard_store(store) if store is not None else store
        self.generate: Generate | None = None
        self.action: Action | None = None
        self.url: str = endpoint
        self.channel_kind: Callable[[Any], str] | None = None
        self.retention = _retention.retention_policy_from_env()
        self.native_logs: NativeLogCleaner | None = None
        self.public_url: Any = ""
        self._running: dict[str, _Connection] = {}
        self.channels: dict[str, Any] = {}
        self.done = asyncio.Event()
        self._started = False
        self._loop_task: asyncio.Task[Any] | None = None
        self._mu = asyncio.Lock()
        self.channels[ChannelWeCom] = wecomChannel(self)
        self.channels[ChannelFeishu] = new_feishu_channel()
        self.channels[ChannelDingTalk] = new_dingtalk_channel()
        self.channels[ChannelWeComWebhook] = new_wecom_webhook_channel()

    # ------------------------------------------------------------------
    # channel plumbing

    def configure_we_com(self, verify: Any, push: Any) -> None:
        self.channels[ChannelWeCom] = wecomChannel(self, verify=verify, push=push)

    ConfigureWeCom = configure_we_com

    def register_channel(self, c: Any) -> None:
        self.channels[c.kind()] = c

    RegisterChannel = register_channel

    def channel(self, bot: Any) -> Any:
        kind = channel_kind(bot)
        if self.channel_kind is not None:
            kind = self.channel_kind(bot)
        channel = self.channels.get(kind)
        if channel is None:
            raise ChannelNotReady()
        return channel

    Channel = channel

    def get_channel(self, bot: Any) -> Any:
        return self.channel(bot)

    # ------------------------------------------------------------------
    # public URL

    async def public_url_value(self) -> str:
        raw = self.public_url
        if raw is None:
            return ""
        if callable(raw):
            raw = await _maybe_await(raw())
        if not isinstance(raw, str):
            return ""
        return validate_public_url(raw)

    PublicURLValue = public_url_value

    # ------------------------------------------------------------------
    # lifecycle

    async def start(self, ctx: Any = None) -> asyncio.Task[Any]:
        if not self._started:
            self._started = True
            if ctx is None:
                ctx = Context()
            self._loop_task = asyncio.ensure_future(self._start_loop(ctx))
        return self._loop_task

    Start = start

    async def _start_loop(self, ctx: Any) -> None:
        next_cleanup: Any = None
        try:
            while not ctx_cancelled(ctx):
                now = utc_now()
                if next_cleanup is None or now >= next_cleanup:
                    try:
                        await self.store.users.delete_expired_bot_binding_challenges(now)
                        next_cleanup = now + __import__("datetime").timedelta(hours=1)
                    except Exception as err:
                        logger.info("bot bindings: expired request cleanup failed: %s", err)
                        next_cleanup = now + __import__("datetime").timedelta(minutes=1)
                    try:
                        await _retention.retention_tick(self, ctx, now)
                    except Exception:
                        logger.exception("bot retention tick failed")
                try:
                    await self.reconcile(ctx)
                except Exception:
                    logger.exception("bot reconcile failed")
                await _sleep_cancelled(3.0, ctx)
        finally:
            connections = list(self._running.values())
            for c in connections:
                c.cancel()
            for c in connections:
                await _cancel_and_wait(c.task)
                if c.task is None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(c.done.wait(), timeout=5.0)
            self.done.set()

    async def reconcile(self, ctx: Any) -> None:
        try:
            bots = await self.store.notifications.interactive_notification_bots()
        except Exception:
            logger.info("bot interactions: list unavailable")
            return
        wanted = {b.id: b for b in bots}
        for bot_id, c in list(self._running.items()):
            bot = wanted.get(bot_id)
            if bot is None or connection_fingerprint(bot) != connection_fingerprint(c.bot):
                c.cancel()
            if c.done.is_set():
                self._running.pop(bot_id, None)
        for bot_id, bot in wanted.items():
            if bot_id in self._running:
                continue
            child = Context(ctx)
            c = _Connection(bot=bot, cancel=child.cancel)
            self._running[bot_id] = c
            c.task = asyncio.ensure_future(self._run_connection(child, c))

    Reconcile = reconcile

    async def _run_connection(self, ctx: Context, c: _Connection) -> None:
        try:
            await self.run(ctx, c)
        except Exception:
            logger.exception("bot connection worker failed")
        finally:
            c.done.set()

    async def run(self, ctx: Any, c: _Connection) -> None:
        owner = random_id()
        try:
            lease, claimed = await self.store.bot_interactions.claim_bot_connection(
                lease_key(c.bot), owner
            )
        except Exception:
            return
        if not claimed:
            return
        try:
            run_ctx = Context(ctx)
            policy = send_policy(c.bot)
            try:
                await self.store.bot_interactions.recover_bot_interactions(
                    c.bot.id, lease, policy
                )
            except Exception:
                return

            async def renew() -> None:
                while not ctx_cancelled(run_ctx):
                    ok_sleep = await _sleep_cancelled(10.0, run_ctx)
                    if not ok_sleep:
                        return
                    try:
                        ok = await self.store.bot_interactions.renew_bot_connection(lease, "", "")
                    except Exception:
                        ok = False
                    if not ok:
                        run_ctx.cancel()
                        return

            renew_task = asyncio.ensure_future(renew())
            try:
                try:
                    channel = self.channel(c.bot)
                except ChannelNotReady:
                    await self._state(lease, "error", "该渠道尚未接入")
                    while not ctx_cancelled(run_ctx):
                        await asyncio.sleep(0.02)
                    return
                sink = lambda sink_ctx, ev: self.accept(sink_ctx, c.bot, ev)
                backoff = 1.0
                while not ctx_cancelled(run_ctx):
                    try:
                        secret = await self.store.users.bot_credential(c.bot.id)
                    except Exception:
                        await self._state(lease, "error", "机器人凭据不可用")
                        return
                    conn = None
                    process_err: BaseException | None = None
                    try:
                        conn = await channel.connect(
                            run_ctx, c.bot, Credential(secret=secret), sink
                        )
                        c.conn = conn
                        await self._state(lease, "connected", "")
                        try:
                            await self.process(run_ctx, c.bot, lease, conn, policy)
                        except BaseException as err:
                            process_err = err
                        with contextlib.suppress(Exception):
                            await conn.close()
                        c.conn = None
                        backoff = 1.0
                        if isinstance(process_err, BotLeaseLost):
                            return
                        if isinstance(process_err, ContextCancelled) and ctx_cancelled(run_ctx):
                            return
                    except Exception as err:
                        if isinstance(err, BotLeaseLost):
                            return
                        if isinstance(err, ContextCancelled) and ctx_cancelled(run_ctx):
                            return
                    if ctx_cancelled(run_ctx):
                        return
                    await self._state(lease, "reconnecting", "连接中断，正在重连")
                    if not await _sleep_cancelled(backoff, run_ctx):
                        return
                    if backoff < 30.0:
                        backoff *= 2.0
            finally:
                run_ctx.cancel()
                await _cancel_and_wait(renew_task)
        finally:
            with contextlib.suppress(Exception):
                await self.store.bot_interactions.release_bot_connection(lease)

    Run = run

    async def _state(self, lease: Any, state: str, detail: str) -> None:
        with contextlib.suppress(Exception):
            await self.store.bot_interactions.renew_bot_connection(lease, state, detail)

    # ------------------------------------------------------------------
    # interaction processing

    async def process(
        self, ctx: Any, bot: Any, lease: Any, conn: Any, policy: BotSendPolicy
    ) -> None:
        done = _conn_done_event(conn)
        while True:
            if ctx_cancelled(ctx):
                raise ContextCancelled("context canceled")
            if done is not None and done.is_set():
                raise RuntimeError("连接中断")
            if not await _sleep_cancelled(0.3, ctx, done):
                if ctx_cancelled(ctx):
                    raise ContextCancelled("context canceled")
                raise RuntimeError("连接中断")
            item = await self.store.bot_interactions.claim_bot_interaction(bot.id, lease, policy)
            if item is None:
                continue
            try:
                current = await self.store.notifications.notification_bot(bot.id)
            except Exception as err:
                raise BotLeaseLost() from err
            conv = await self.store.bot_interactions.bot_conversation(item.conversation_id)
            if item.action == "notification":
                await self.process_card(ctx, current, item, lease, conn, conv, policy)
                continue
            if item.status == BotRunning:
                await self.run_turn(ctx, current, item, lease, conn, conv)
            if (
                _is_card_conn(conn)
                and item.action != ""
                and item.action != "notification_details"
                and item.card_task_id != ""
                and item.last_error != ErrCardActionDeferred._default_message
            ):
                try:
                    await conn.update_action_card(ctx, item, item.reply, True)
                except Exception as err:
                    code = getattr(err, "code", 0)
                    logger.info("wecom action card update failed action=%s code=%s", item.action, code)

            async def send(
                send_ctx: Any,
                sending: Any,
                current: Any = current,
                conv: Any = conv,
            ) -> SendResult:
                if sending.action in (ActionChatPost, "notification_details"):
                    rejection = await notification_send_rejection(self, current, sending, conv)
                    if rejection is not None:
                        return rejection
                card: PushCard | None = None
                if channel_kind(current) == BotChannelFeishu:
                    if sending.action == "":
                        card = await _push_card.draft_card_for(
                            self, sending, await self.public_url_value()
                        )
                    if card is None:
                        card = await _clarify.clarify_card_for(self, sending)
                if sending.send_route == "push":
                    return await self.push(
                        send_ctx,
                        current,
                        OutboundMessage(
                            interaction_id=sending.id,
                            chat_id=sending.sender_id,
                            chat_type="single",
                            text=sending.reply,
                            send_key=sending.send_key,
                        ),
                    )
                if sending.send_route == "push_chat":
                    if channel_kind(current) == BotChannelWeCom:
                        res = await _maybe_await(
                            conn.reply(
                                send_ctx,
                                OutboundMessage(
                                    interaction_id=sending.id,
                                    action=sending.action,
                                    chat_id=conv.chat_id,
                                    chat_type=conv.chat_type,
                                    text=sending.reply,
                                    send_key=sending.send_key,
                                ),
                            )
                        )
                        if res.outcome == Delivered:
                            await send_wecom_card(
                                send_ctx, conn, conv.chat_id,
                                await _clarify.clarify_card_for(self, sending),
                            )
                        return res
                    msg = OutboundMessage(
                        interaction_id=sending.id,
                        chat_id=sending.sender_id,
                        chat_type="single",
                        text=sending.reply,
                        send_key=sending.send_key,
                        card=card,
                    )
                    if conv.chat_type == "group":
                        msg.chat_id, msg.chat_type = conv.chat_id, "group"
                    return await self.push(send_ctx, current, msg)
                route = await _delivery.reply_route(self, sending)
                out = OutboundMessage(
                    interaction_id=sending.id,
                    action=sending.action,
                    chat_id=conv.chat_id,
                    chat_type=conv.chat_type,
                    text=sending.reply,
                    send_key=sending.send_key,
                    route=route,
                    card=card,
                )
                res = await _maybe_await(conn.reply(send_ctx, out))
                if (
                    res.outcome == Delivered
                    and channel_kind(current) == BotChannelWeCom
                    and sending.action == ""
                ):
                    follow = await _push_card.draft_card_for(
                        self, sending, await self.public_url_value()
                    )
                    if follow is None:
                        follow = await _clarify.clarify_card_for(self, sending)
                    await send_wecom_card(send_ctx, conn, conv.chat_id, follow)
                return res

            err = await _delivery.deliver(self, ctx, item.id, lease, policy, send)
            if err is not None:
                raise err

    Process = process

    async def run_turn(
        self, ctx: Any, bot: Any, item: BotInteraction, lease: Any, conn: Any, conv: Any
    ) -> None:
        reply, detail = "", ""
        err: BaseException | None = None
        if item.action in ("notification_details", ActionClarifyPost, ActionChatPost):
            reply = item.content
        elif item.created_at is not None and (utc_now() - item.created_at).total_seconds() > 600:
            reply = "这条消息等待处理的时间较长，已停止自动执行。请重新发送当前请求。"
        elif item.action == actionSystemNotice:
            reply = item.content
        elif new_conversation_command(item.content):
            try:
                await self.store.bot_interactions.new_bot_conversation(item, lease)
            except BotLeaseLost:
                raise
            except Exception as exc:
                err = exc
            reply = "已开启新会话。当前聊天将从新的上下文开始，历史记录保留。"
        elif item.content == _inbound.unsupportedMessageText:
            reply = item.content
        else:
            turn_ctx, timeout_task = with_timeout_ctx(ctx, 120.0)
            stop_progress: Callable[[], None] | None = None
            if _is_progress_conn(conn) and item.action == "":
                turn_ctx, stop_progress = conn.progress_turn(turn_ctx, item)
            try:
                if item.action != "":
                    if self.action is None:
                        err = RuntimeError("操作服务未就绪")
                    else:
                        try:
                            result = await _maybe_await(self.action(turn_ctx, bot, item, conv))
                            if isinstance(result, tuple) and len(result) == 2:
                                reply, act_err = result
                                err = act_err
                            elif isinstance(result, BaseException):
                                err = result
                            else:
                                reply = result or ""
                        except Exception as exc:
                            err = exc
                else:
                    history: list[Any] = []
                    try:
                        history = await self.store.bot_interactions.bot_history(conv.session_id)
                    except Exception as exc:
                        err = exc
                    if err is None:
                        if self.generate is None:
                            err = RuntimeError("助手服务未就绪")
                        else:
                            try:
                                result = await _maybe_await(self.generate(turn_ctx, bot, conv, history, item))
                                if isinstance(result, tuple) and len(result) == 2:
                                    reply, gen_err = result
                                    err = gen_err
                                elif isinstance(result, BaseException):
                                    err = result
                                else:
                                    reply = result or ""
                            except Exception as exc:
                                err = exc
            finally:
                if stop_progress is not None:
                    stop_progress()
                timeout_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await timeout_task
                turn_ctx.cancel()
        if isinstance(err, ErrCardActionDeferred):
            detail = ErrCardActionDeferred._default_message
        elif err is not None:
            detail = "本次处理失败"
            reply = "本次处理未完成，请稍后重试或到平台查看状态。"
            if isinstance(err, (DeadlineExceeded, TimeoutError)) or str(err) == "context deadline exceeded":
                detail = "模型回复提交超时"
                reply = (
                    "本次处理已超时，未能提交最终回复。请重新发送请求；若涉及修改操作，"
                    "请先在平台核对状态，避免重复执行。"
                )
        if (reply or "").strip() == "":
            detail = "助手未提交回复"
            reply = "本次没有得到有效回复，请稍后重试。"
        reply = notification_text(reply, 16000)
        reply, detail, save_err = await _persistence.save_reply(self, item, lease, reply, detail)
        if save_err is not None:
            raise save_err
        item.reply, item.last_error, item.status = reply, detail, BotReady

    RunTurn = run_turn

    async def process_card(
        self,
        ctx: Any,
        bot: Any,
        item: BotInteraction,
        lease: Any,
        conn: Any,
        conv: Any,
        policy: BotSendPolicy,
    ) -> None:
        try:
            delivery = await self.store.notifications.notification_delivery(item.delivery_id)
        except Exception:
            delivery = None
        if delivery is None or len(await _cards.actions_for_delivery(self.store, delivery)) == 0:
            await self.store.bot_interactions.expire_bot_card(item.id)
            return
        try:
            card = json.loads(item.quote or "")
        except ValueError as exc:
            raise ValueError("通知卡片无效") from exc
        if not isinstance(card, dict):
            raise ValueError("通知卡片无效")
        if item.status != BotReady:
            await self.store.bot_interactions.save_bot_reply(item, lease, "", "")
        if not _is_card_conn(conn):
            await self.store.bot_interactions.fail_bot_reply(
                item.id, lease, "当前渠道暂不支持交互卡片"
            )
            return
        task_id = item.delivery_id + "_" + random_id()[:12]
        card["task_id"] = task_id
        await self.store.bot_interactions.set_bot_card_task_id(item.id, lease, task_id)

        async def send(send_ctx: Any, sending: Any) -> SendResult:
            rejection = await notification_send_rejection(self, bot, sending, conv)
            if rejection is not None:
                return rejection
            return await _maybe_await(conn.send_card(send_ctx, conv.chat_id, card))

        err = await _delivery.deliver(self, ctx, item.id, lease, policy, send)
        if err is not None:
            raise err

    ProcessCard = process_card

    # ------------------------------------------------------------------
    # incoming WeCom frames

    async def wecom_frame(
        self,
        ctx: Any,
        bot: Any,
        f: Any,
        ws: Any,
        sink: Callable[[Any, InboundEvent], Any],
    ) -> None:
        ev, ok = wecom_event(bot, f)
        if not ok:
            return
        if ev.action != "" and ev.chat_type == "single":
            try:
                delivery = await self.store.notifications.notification_delivery(ev.delivery_id)
            except Exception:
                delivery = None
            if (
                delivery is not None
                and delivery.bot_id == bot.id
                and delivery.project_id == bot.project_id
                and delivery.target_type == "single"
                and await self.notification_card_task_matches(
                    bot.id, delivery, ev.card_task_id
                )
            ):
                ev.chat_id = delivery.target_id
        try:
            ack = await _maybe_await(sink(ctx, ev))
        except Exception:
            logger.exception("wecom inbound sink failed action=%s", ev.action)
            return
        if ack is None:
            ack = InboundAck()
        if (
            isinstance(ack, InboundAck)
            and ev.action != ""
            and (DraftAction(ev.action) or ClarifyAction(ev.action))
        ):
            await wecom_card_answer(ctx, ws, ev, ack)
        if not ack.accepted:
            return
        if ev.action == "":
            item = BotInteraction(id=ack.interaction_id, request_id=ev.route.request_id)
            state = ws.stream_state(item.id)

            async def hello() -> None:
                with contextlib.suppress(Exception):
                    await ws.stream_with_state(ctx, item, "已收到，正在处理…", False, state)

            asyncio.ensure_future(hello())

    WeComFrame = wecom_frame

    async def receive(self, ctx: Any, bot: Any, f: Any, ws: Any) -> None:
        async def sink(sink_ctx: Any, ev: InboundEvent) -> InboundAck:
            return await self.accept(sink_ctx, bot, ev)

        await self.wecom_frame(ctx, bot, f, ws, sink)

    receive_frames = receive

    async def accept(self, ctx: Any, connected: Any, ev: InboundEvent) -> InboundAck:
        return await _inbound.accept(self, ctx, connected, ev)

    Accept = accept

    def ignore(self, ev: InboundEvent, reason: str) -> InboundAck:
        return _inbound.ignore(ev, reason)

    Ignore = ignore

    # ------------------------------------------------------------------
    # proactive push

    async def push(self, ctx: Any, bot: Any, msg: OutboundMessage) -> SendResult:
        try:
            channel = self.channel(bot)
        except Exception:
            return SendResult(
                outcome=NotDelivered,
                code="channel_not_ready",
                safe_detail="该渠道的主动发送未开放",
            )
        if not isinstance(channel, PushSender) and not callable(getattr(channel, "push", None)):
            return SendResult(
                outcome=NotDelivered,
                code="channel_not_ready",
                safe_detail="该渠道的主动发送未开放",
            )
        try:
            secret = await self.store.users.bot_credential(bot.id)
        except Exception:
            secret = ""
        if secret == "":
            return SendResult(
                outcome=NotDelivered,
                code="credential_unavailable",
                safe_detail="机器人凭据不可用，请重新填写 Secret",
            )
        try:
            async with asyncio.timeout(sendTimeout):
                return await _maybe_await(
                    channel.push(ctx, bot, Credential(secret=secret), msg)
                )
        except TimeoutError:
            return SendResult(
                outcome=Unknown,
                code="timeout",
                safe_detail="请求超时，发送结果未知",
            )

    Push = push

    # ------------------------------------------------------------------
    # cards, clarification and notification helpers

    async def push_card_for(
        self, item: Any, content: str, details_url: str = ""
    ) -> PushCard | None:
        actions = await _cards.actions_for_delivery(self.store, item)
        if len(actions) == 0:
            return None
        run = await self.store.runs.run_state(item.run_id)
        if run is None:
            return None
        reason, required = _cards.card_reason(run, item, content)
        issue = _cards.notification_card_issue(content)
        workflow_name = run.workflow_snapshot.name if run.workflow_snapshot is not None else ""
        title = issue
        if title == "未关联需求":
            title = workflow_name
        card = PushCard(
            delivery_id=item.id,
            title=_cards.card_text(title, 60),
            tag={"waiting": "待人工确认", "failed": "执行失败"}.get(item.event_type, ""),
            reason=_cards.card_text(reason, 300),
            required=_cards.card_text(required, 120),
            details_url=details_url,
        )
        card.rows = [
            ("需求", _cards.card_text(issue, 60)),
            ("节点", _cards.card_text(item.source_name, 60)),
            ("LOOP", _cards.card_text(workflow_name, 60)),
        ]
        node = run.nodes.get(item.node_id)
        question = node_run_question(node) if node is not None else ""
        if question != "" and item.event_type == "waiting":
            card.tag, card.required, card.required_label = (
                "需要补充信息",
                _cards.card_text(question, 300),
                "问题",
            )
            try:
                bot = await self.store.notifications.notification_bot(item.bot_id)
            except Exception:
                bot = None
            if bot is not None:
                kind = channel_kind(bot)
                card.hint = node_answer_hint(kind, item.target_type)
                if kind == BotChannelFeishu:
                    card.hint = "在下方填写答案并提交，答案会提交给这个节点，节点按流程继续。"
        buttons, _menu = _cards.notification_card_actions(actions)
        for b in buttons:
            key = b.get("key", "")
            text = b.get("text", "")
            style = b.get("style", 1)
            if key == "reject":
                target = _cards.card_rework_target(run, item.node_id)
                if target != "":
                    card.rows.append(("返工到", _cards.card_text(target, 60)))
            card.actions.append(PushCardAction(key=key, text=text, danger=style == 4))
        return card

    PushCardFor = push_card_for

    async def draft_card_for(self, item: Any, public_url: str | None = None) -> PushCard | None:
        if public_url is None:
            public_url = await self.public_url_value()
        return await _push_card.draft_card_for(self, item, public_url)

    DraftCardFor = draft_card_for

    async def draft_card_by_id(self, draft: Any) -> PushCard:
        return await _push_card.draft_card_by_id(self, draft)

    DraftCardByID = draft_card_by_id

    async def clarify_card_for(self, item: BotInteraction) -> PushCard | None:
        return await _clarify.clarify_card_for(self, item)

    ClarifyCardFor = clarify_card_for

    async def node_question(self, item: Any) -> str:
        return await _cards.node_question(self, item)

    NodeQuestion = node_question

    async def queue_notification_card(
        self, ctx: Any, bot: Any, delivery: Any, content: str, details_url: str = ""
    ) -> None:
        await _cards.queue_notification_card(self, ctx, bot, delivery, content, details_url)

    QueueNotificationCard = queue_notification_card

    async def check_we_com_origin_target(self, bot: Any, delivery: Any) -> None:
        await _check_we_com_origin_target(bot, delivery, self.store)

    CheckWeComOriginTarget = check_we_com_origin_target

    async def send_chat_post(
        self, ctx: Any, bot: Any, delivery: Any, text: str
    ) -> None:
        await _clarify.send_chat_post(self, ctx, bot, delivery, text)

    SendChatPost = send_chat_post

    async def notification_card_task_matches(
        self, bot_id: str, delivery: Any, task_id: str
    ) -> bool:
        return await _notification_card_task_matches(self, bot_id, delivery, task_id)

    notificationCardTaskMatches = notification_card_task_matches

    async def notification_card_task(self, bot: Any, item: Any, conv: Any) -> tuple[Any, Exception | None]:
        return await _cards.notification_card_task(self, bot, item, conv)

    NotificationCardTask = notification_card_task

    async def reply_route(self, item: Any) -> Any:
        return await _delivery.reply_route(self, item)

    ReplyRoute = reply_route

    async def wait_sent(self, ctx: Any, item_id: str, what: str) -> tuple[Any, Exception | None]:
        return await _cards.wait_sent(self, ctx, item_id, what)

    WaitSent = wait_sent

    async def save_reply(
        self, item: Any, lease: Any, reply: str, detail: str
    ) -> tuple[str, str, BaseException | None]:
        return await _persistence.save_reply(self, item, lease, reply, detail)

    SaveReply = save_reply


def New(store: Any) -> Service:
    return Service(store)


new = New

__all__ = [
    "Action",
    "ErrCardActionDeferred",
    "Generate",
    "NativeLogCleaner",
    "New",
    "NewConversationCommand",
    "Service",
    "new",
    "new_conversation_command",
]