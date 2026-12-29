"""Notification delivery service."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import inspect
import logging
import os
import secrets
import urllib.parse
from collections.abc import Callable
from typing import Any

from ..domain import BotTenantLocked, models
from ..domain.bot_mentions import delivery_mentions
from ..domain.notification import is_webhook, wecom_webhook_target
from ..domain.notification_template import NotificationURLMarker
from ..domain.platform_settings import usable_public_url
from ..domain.run_eval import run_accepts_approval, terminal_run_status
from ..repo import NotificationPushResult, NotificationTargetUnverified
from .provider import CLIProvider, NotificationContentLengthError, ProviderError
from .push import (
    PUSH_IDEMPOTENCY_WINDOW_US,
    PushTargetError,
    notification_backoff,
    plain_notification_text,
    push_channel,
)
from .report import ReportGenerator, generate_report

logger = logging.getLogger(__name__)

LOST_CARD_EXPIRED = "该节点已不再等待本次处理"


class NotificationExpiredError(Exception):
    def __init__(self) -> None:
        super().__init__("节点已无需人工处理")


ERR_NOTIFICATION_EXPIRED = "节点已无需人工处理"


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _random_token() -> str:
    return secrets.token_hex(16)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _bi() -> Any:
    """Import the botinteraction package lazily (written by a parallel lane)."""
    from .. import botinteraction as module

    return module


def _bi_name(module: Any, *names: str) -> Any:
    for name in names:
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(f"botinteraction.{names[0]} not found")


def _err_matches(exc: BaseException | None, texts: tuple[str, ...]) -> bool:
    if exc is None:
        return False
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if str(cur) in texts:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


class Service:
    """Notification delivery service backed by the platform store."""

    def __init__(
        self,
        store: Any = None,
        provider: Any = None,
        generate_report: ReportGenerator | None = None,
        interactions: Any = None,
        public_url: str = "",
    ) -> None:
        self.store = store
        self.provider = provider if provider is not None else CLIProvider()
        self.generate_report = generate_report
        self.interactions = interactions
        self.public_url = public_url
        self._task: asyncio.Task[Any] | None = None

    @classmethod
    def new(cls, store: Any) -> Service:
        base = os.environ.get("AGENTFLOW_PUBLIC_URL", "").rstrip("/")
        provider = CLIProvider()
        svc = cls(store=store, provider=provider, public_url=base)
        bi = _bi()
        service_cls = getattr(bi, "Service", None)
        if service_cls is not None:
            svc.interactions = service_cls(store)
            with contextlib.suppress(AttributeError):
                svc.interactions.public_url = svc.public_address
        if svc.interactions is not None:
            verify = provider.verify

            async def push(ctx: Any, bot_id: str, secret: str, target: str, content: str) -> Any:
                try:
                    await svc.provider.send(ctx, bot_id, secret, target, content)
                except Exception as exc:
                    return svc.classify_provider_send(exc)
                return svc.classify_provider_send(None)

            configure = getattr(svc.interactions, "configure_we_com", None) or getattr(
                svc.interactions, "ConfigureWeCom", None
            )
            if configure is not None:
                configure(verify, push)
        return svc

    # ------------------------------------------------------------------
    # address / credentials

    async def public_address(self) -> str:
        if self.store is not None:
            stored = await self.store.platform_settings.platform_settings()
            url = (stored.public_url or "").strip().rstrip("/")
            if url:
                return url
        return (self.public_url or "").strip().rstrip("/")

    def classify_provider_send(self, err: BaseException | None) -> Any:
        bi = _bi()
        send_result = _bi_name(bi, "SendResult", "send_result")
        if err is None:
            return send_result(outcome="delivered")
        if isinstance(err, ProviderError):
            return send_result(outcome="rejected", code=str(err.code), safe_detail=str(err))
        if isinstance(err, NotificationContentLengthError) or str(err) == str(
            NotificationContentLengthError()
        ):
            return send_result(outcome="rejected", code="invalid_content", safe_detail=str(err))
        return send_result(outcome="unknown", code="unconfirmed", safe_detail=str(err))

    async def _secret(self, bot: models.NotificationBot) -> str:
        secret = ""
        with contextlib.suppress(Exception):
            secret = await self.store.users.bot_credential(bot.id)
        if not secret:
            raise NotificationError("机器人凭据不可用，请重新填写 Secret")
        return secret

    # ------------------------------------------------------------------
    # sessions / send

    async def sessions(self, ctx: Any, bot: models.NotificationBot) -> list[models.BotChat]:
        if push_channel(bot):
            return await self._push_targets(bot)
        secret = await self._secret(bot)
        health = "ready"
        err: BaseException | None = None
        chats: list[models.BotChat] = []
        try:
            chats = await self.provider.sessions(ctx, bot.bot_id, secret)
        except Exception as exc:
            err = exc
            health = "error"
            if isinstance(exc, ProviderError) and exc.awaiting_authorization():
                health = "awaiting_authorization"
        try:
            await self.store.notifications.set_notification_bot_health(bot.id, health)
        except Exception:
            if err is None:
                raise
        if err is not None:
            raise err
        return chats

    async def send(
        self,
        ctx: Any,
        bot: models.NotificationBot,
        target_id: str,
        content: str,
        before_send: Callable[[], Any] | None = None,
        delivery: models.NotificationDelivery | None = None,
    ) -> None:
        async with asyncio.timeout(90):
            if not bot.enabled:
                raise NotificationError("机器人已停用")
            chats = await self.sessions(ctx, bot)
            found = any(chat.id == target_id for chat in chats or [])
            if not found:
                raise ProviderError(404, "接收会话当前不可用，请与机器人互动后刷新列表")
            secret = await self._secret(bot)
            if before_send is not None:
                err = await _maybe_await(before_send())
                if err:
                    raise err if isinstance(err, BaseException) else NotificationError(str(err))
            bi = _bi()
            if delivery is not None and self.interactions is not None:
                question = await _maybe_await(self.interactions.node_question(delivery))
                if question:
                    return await self.provider.send(
                        ctx,
                        bot.bot_id,
                        secret,
                        target_id,
                        _bi_name(bi, "with_node_question", "WithNodeQuestion")(content, question, delivery),
                    )
            if (
                delivery is not None
                and bot.interaction_enabled
                and self.interactions is not None
                and delivery.node_id != ""
                and delivery.target_type != ""
                and delivery.event_type in ("waiting", "failed")
            ):
                detail_url = ""
                address = await self.public_address()
                if usable_public_url(address):
                    detail_url = address + "/#/runs/" + urllib.parse.quote(delivery.run_id, safe="")
                return await _maybe_await(
                    self.interactions.queue_notification_card(ctx, bot, delivery, content, detail_url)
                )
            return await self.provider.send(ctx, bot.bot_id, secret, target_id, content)

    async def send_we_com_origin(
        self,
        ctx: Any,
        bot: models.NotificationBot,
        item: models.NotificationDelivery,
        content: str,
        before_send: Callable[[], Any] | None = None,
    ) -> None:
        if not bot.enabled or not bot.interaction_enabled or self.interactions is None:
            raise ProviderError(404, "企业微信 Bot 未开启对话，无法发回发起的会话")
        await _maybe_await(self.interactions.check_we_com_origin_target(bot, item))
        if before_send is not None:
            err = await _maybe_await(before_send())
            if err:
                raise err if isinstance(err, BaseException) else NotificationError(str(err))
        async with asyncio.timeout(90):
            bi = _bi()
            question = await _maybe_await(self.interactions.node_question(item))
            if question:
                return await _maybe_await(
                    self.interactions.send_chat_post(
                        ctx, bot, item, _bi_name(bi, "with_node_question", "WithNodeQuestion")(content, question, item)
                    )
                )
            if item.node_id != "" and item.event_type in ("waiting", "failed"):
                return await _maybe_await(
                    self.interactions.queue_notification_card(ctx, bot, item, content, await self._run_url(item.run_id))
                )
            return await _maybe_await(self.interactions.send_chat_post(ctx, bot, item, content))

    # ------------------------------------------------------------------
    # workers

    @staticmethod
    def bot_workers_enabled() -> bool:
        raw = os.environ.get("AGENTFLOW_BOT_WORKERS_ENABLED", "").strip()
        if raw == "":
            return True
        if raw in ("1", "t", "T", "TRUE", "true", "True"):
            return True
        return raw not in ("0", "f", "F", "FALSE", "false", "False")

    async def start(self, ctx: Any = None) -> asyncio.Task[Any]:
        if not bot_workers_enabled():
            logger.info(
                "bot workers disabled by AGENTFLOW_BOT_WORKERS_ENABLED=false: "
                "conversation receivers and notification delivery are not started"
            )
            return None  # type: ignore[return-value]
        try:
            n = await self.store.notifications.unmigrated_notification_bots()
            if n > 0:
                logger.info(
                    "bot workers: %d Bot configuration(s) lack physical columns (config_version=0); "
                    "run migrations/036_enterprise_im_channels.sql — they do not receive messages until then",
                    n,
                )
        except Exception as exc:
            logger.debug("notification worker startup diagnostics failed: %s", exc)
        if self.interactions is not None:
            start = getattr(self.interactions, "start", None) or getattr(self.interactions, "Start", None)
            if start is not None:
                await _maybe_await(start(ctx))

        async def worker() -> None:
            try:
                while True:
                    await asyncio.sleep(2)
                    for _ in range(10):
                        try:
                            processed, err = await self.process_one(ctx)
                        except Exception:
                            logger.exception("notification worker iteration failed")
                            break
                        if err is not None or not processed:
                            break
            except asyncio.CancelledError:
                return

        self._task = asyncio.ensure_future(worker())
        return self._task

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    # ------------------------------------------------------------------
    # processing

    async def process_one(self, ctx: Any) -> tuple[bool, BaseException | None]:
        token = secrets.token_hex(16)
        now = _utcnow()
        item = await self.store.notifications.claim_notification(now, token)
        if item is None:
            return False, None

        async def finish(status: str, detail: str) -> tuple[bool, None]:
            await self.store.notifications.finish_notification(item, status, detail, now)
            return True, None

        if now - item.created_at > dt.timedelta(hours=24):
            return await finish("expired", "通知已超过有效期")
        try:
            bot = await self.store.notifications.notification_bot(item.bot_id)
        except Exception:
            return await finish("cancelled", "机器人已删除")
        if not bot.enabled:
            return await finish("cancelled", "机器人已停用")
        if bot.project_id != item.project_id:
            return await finish("cancelled", "通知项目不匹配")
        reminder = item.event_type == "waiting_reminder"
        target = bot.target
        if (
            reminder
            and item.origin != "chat"
            and (target is None or target.id != item.target_id or target.type != item.target_type)
        ):
            return await finish("target_unavailable", "当前通知接收会话已变更")
        actionable_waiting = reminder or (item.event_type == "waiting" and item.waiting_policy != "event")
        if item.source_type == "schedule_job":
            job = await self.store.catalog.schedule_job(item.source_id)
            if job is None or job.project_id != item.project_id:
                return await finish("cancelled", "定时任务已删除或项目已变更")
        if item.source_type == "assistant_task" and not await self.store.assistant.assistant_task_exists(
            item.project_id, item.source_id
        ):
            return await finish("cancelled", "AI 助手任务已删除或项目已变更")
        if item.run_id != "":
            run = await self.store.runs.run_state(item.run_id)
            if run is None:
                return await finish("expired", "运行已删除")
            if actionable_waiting and waiting_node_stale(run, item):
                return await finish("expired", "节点已无需人工处理")
        if item.event_type == "waiting" and item.waiting_policy == "event":
            run = await self.store.runs.run_state(item.run_id)
            if run is None or waiting_node_stale(run, item):
                item.content += "\n\n此消息记录进入等待的状态；当前该次等待已结束，无需按旧提醒操作。"
        if item.report_state == "pending":
            await generate_report(self, ctx, item)
            frozen = await self.store.notifications.freeze_notification_report(item)
            if not frozen:
                return True, None
        content = item.content
        link = "请在平台运行记录中查看"
        address = await self.public_address()
        if usable_public_url(address):
            if item.source_type == "schedule_job":
                link = address + "/#/issues"
            elif item.source_type == "assistant_task":
                link = address + "/#/dashboard"
            else:
                link = address + "/#/runs/" + urllib.parse.quote(item.run_id, safe="")
        content = content.replace(NotificationURLMarker, link)
        if item.content_source == "":
            content = content.replace("{{url}}", link)

        async def before_send() -> None:
            if not actionable_waiting:
                return
            run = await self.store.runs.run_state(item.run_id)
            if run is None:
                raise NotificationExpiredError()
            if waiting_node_stale(run, item):
                raise NotificationExpiredError()
            return

        if push_channel(bot):
            processed, err = await self._process_push(ctx, item, bot, content, before_send)
            return processed, err
        err: BaseException | None = None
        try:
            if item.origin == "chat":
                await self.send_we_com_origin(ctx, bot, item, content, before_send)
            else:
                await self.send(ctx, bot, item.target_id, content, before_send, item)
        except Exception as exc:
            err = exc
        if err is not None:
            bi = _bi()
            expired_texts = (ERR_NOTIFICATION_EXPIRED,)
            for name in ("ErrCardExpired", "ERR_CARD_EXPIRED"):
                exc_obj = getattr(bi, name, None)
                if exc_obj is not None and str(exc_obj):
                    expired_texts += (str(exc_obj),)
            if _err_matches(err, expired_texts):
                return await finish("expired", str(err))
            for name, status in (
                ("ErrWeComOriginUnavailable", "target_unavailable"),
                ("ErrCardDeliveryUnknown", "send_unknown"),
            ):
                exc_obj = getattr(bi, name, None)
                if exc_obj is not None and _err_matches(err, (str(exc_obj),)):
                    return await finish(status, str(err))
            status = "pending"
            detail = "发送失败，等待重试"
            if isinstance(err, ProviderError):
                detail = str(err)
                if err.awaiting_authorization():
                    status = "awaiting_authorization"
                elif err.code == 404:
                    status = "target_unavailable"
            if item.attempts >= 5 and status == "pending":
                status = "failed"
                detail = "多次发送失败，请检查通知通道后重试"
            delay_us = notification_backoff(item.attempts) * 1_000_000
            next_at = now + dt.timedelta(microseconds=delay_us)
            await self.store.notifications.finish_notification(item, status, detail, next_at)
            return True, None
        await self.store.notifications.finish_notification(item, "sent", "", None)
        return True, None

    # ------------------------------------------------------------------
    # push channel

    async def _push_targets(self, bot: models.NotificationBot) -> list[models.BotChat]:
        if is_webhook(bot):
            return [wecom_webhook_target()]
        if bot.tenant_state != BotTenantLocked:
            raise NotificationError("企业尚未确认，暂时不能选择通知接收人")
        return await self.store.notifications.bot_push_targets(bot)

    async def _check_push_target(
        self, bot: models.NotificationBot, sender: str, require_verified: bool
    ) -> models.BotUserBinding:
        if bot.tenant_state != BotTenantLocked:
            raise NotificationError("企业尚未确认")
        try:
            binding = await self.store.notifications.bot_push_target(bot, sender)
        except Exception as exc:
            raise NotificationTargetUnverified() from exc
        if require_verified and binding.target_verified_at is None:
            raise NotificationTargetUnverified()
        bi = _bi()
        visible = await _maybe_await(_bi_name(bi, "project_visible", "ProjectVisible")(
            self.store, bot.project_id, binding.user_id
        ))
        if not visible:
            raise NotificationError("接收成员的平台账号已没有该项目的权限")
        return binding

    async def verify_push_target(self, ctx: Any, bot: models.NotificationBot, sender: str) -> models.BotChat:
        if not bot.enabled:
            raise NotificationError("机器人已停用")
        binding = await self._check_push_target(bot, sender, False)
        target = models.BotChat()
        targets = await self.store.notifications.bot_push_targets(bot)
        for candidate in targets:
            if candidate.id == sender:
                target = candidate
        if target.id == "":
            raise NotificationTargetUnverified()
        now = _utcnow()
        content = (
            "平台通知测试\n机器人：" + bot.name + "\n这是一条试发消息，用于确认可以向你发送项目通知，不代表实际任务状态。"
        )
        item = models.NotificationDelivery(
            id="test-" + _random_token(),
            project_id=bot.project_id,
            bot_id=bot.id,
            event_type="test",
            target_id=target.id,
            target_name=target.name,
            target_type=target.type,
            content=content,
            status="sending",
            attempts=1,
            lease_token=_random_token(),
            created_at=now,
            next_attempt_at=now,
            lease_until=now + dt.timedelta(minutes=2),
        )
        await self.store.notifications.create_notification_delivery(item)
        begun, _elapsed, _resumed = await self.store.notifications.begin_notification_push(item)
        bi = _bi()
        outbound = _bi_name(bi, "OutboundMessage", "outbound_message")
        msg = outbound(
            interaction_id=item.id, chat_id=target.id, chat_type="single", text=content, send_key=begun.send_key
        )
        res = await _maybe_await(self.interactions.push(ctx, bot, msg))
        outcome = str(res.outcome)
        finish = NotificationPushResult(status="failed", detail=res.safe_detail, next=now)
        if outcome == "delivered":
            finish = NotificationPushResult(
                status="sent", next=now, platform_message_id=res.platform_message_id
            )
        elif outcome == "unknown":
            finish.status = "send_unknown"
        await self.store.notifications.finish_notification_push(item, finish)
        if outcome != "delivered":
            raise PushTargetError(res)
        await self.store.notifications.mark_bot_push_target_verified(bot, sender, binding.user_id, now)
        target.verified_at = now
        return target

    async def send_webhook_test(self, ctx: Any, bot: models.NotificationBot) -> models.BotChat:
        target = wecom_webhook_target()
        if not bot.enabled:
            raise NotificationError("机器人已停用")
        now = _utcnow()
        content = "### 平台通知测试\n机器人：" + bot.name + "\n这是一条测试通知，不代表实际任务状态。"
        item = models.NotificationDelivery(
            id="test-" + _random_token(),
            project_id=bot.project_id,
            bot_id=bot.id,
            event_type="test",
            target_id=target.id,
            target_name=target.name,
            target_type=target.type,
            content=content,
            status="sending",
            attempts=1,
            lease_token=_random_token(),
            created_at=now,
            next_attempt_at=now,
            lease_until=now + dt.timedelta(minutes=2),
        )
        await self.store.notifications.create_notification_delivery(item)
        begun, _elapsed, _resumed = await self.store.notifications.begin_notification_push(item)
        bi = _bi()
        outbound = _bi_name(bi, "OutboundMessage", "outbound_message")
        msg = outbound(
            interaction_id=item.id,
            chat_id=target.id,
            chat_type=target.type,
            text=plain_notification_text(content),
            markdown=content,
            send_key=begun.send_key,
        )
        res = await _maybe_await(self.interactions.push(ctx, bot, msg))
        outcome = str(res.outcome)
        finish = NotificationPushResult(status="failed", detail=res.safe_detail, next=now)
        if outcome == "delivered":
            finish = NotificationPushResult(status="sent", next=now)
        elif outcome == "unknown":
            finish.status = "send_unknown"
        await self.store.notifications.finish_notification_push(item, finish)
        if outcome != "delivered":
            raise PushTargetError(res)
        return target

    async def _process_push(
        self,
        ctx: Any,
        item: models.NotificationDelivery,
        bot: models.NotificationBot,
        content: str,
        before_send: Callable[[], Any] | None,
    ) -> tuple[bool, BaseException | None]:
        now = _utcnow()

        async def done(res: NotificationPushResult) -> tuple[bool, None]:
            if res.next is None:
                res.next = now
            await self.store.notifications.finish_notification_push(item, res)
            return True, None

        try:
            await self._check_delivery_target(bot, item)
        except Exception as exc:
            return await done(NotificationPushResult(status="target_unavailable", detail=str(exc)))
        if before_send is not None:
            try:
                await _maybe_await(before_send())
            except Exception as exc:
                return await done(NotificationPushResult(status="expired", detail=str(exc)))
        try:
            begun, elapsed_us, resumed = await self.store.notifications.begin_notification_push(item)
        except Exception as exc:
            return True, exc
        bi = _bi()
        idempotent = bool(await _maybe_await(_bi_name(bi, "push_idempotent", "PushIdempotent")(bot)))
        if resumed and (not idempotent or elapsed_us > PUSH_IDEMPOTENCY_WINDOW_US):
            return await done(
                NotificationPushResult(
                    status="send_unknown",
                    detail="上一次发送中断，无法确认是否送达，请核对后确认收到或再次发送",
                )
            )
        outbound = _bi_name(bi, "OutboundMessage", "outbound_message")
        kwargs: dict[str, Any] = {
            "interaction_id": item.id,
            "chat_id": item.target_id,
            "chat_type": "group" if item.target_type == "group" else "single",
            "text": plain_notification_text(content),
            "send_key": begun.send_key,
        }
        if is_webhook(bot):
            kwargs["markdown"] = content
            kwargs["mentions"] = delivery_mentions(item)
        if bot.interaction_enabled and item.node_id != "" and item.event_type in ("waiting", "failed"):
            kwargs["card"] = await _maybe_await(
                self.interactions.push_card_for(item, content, await self._run_url(item.run_id))
            )
        msg = outbound(**kwargs)
        res = await _maybe_await(self.interactions.push(ctx, bot, msg))
        outcome = str(res.outcome)
        retry_at = now + dt.timedelta(microseconds=notification_backoff(item.attempts) * 1_000_000)
        if outcome == "delivered":
            return await done(
                NotificationPushResult(status="sent", platform_message_id=res.platform_message_id)
            )
        if outcome == "not_delivered":
            if item.attempts >= 5:
                if resumed:
                    return await done(
                        NotificationPushResult(
                            status="send_unknown",
                            detail="首次发送结果未知，后续重试未成功，请核对后确认收到或再次发送",
                        )
                    )
                return await done(
                    NotificationPushResult(status="failed", detail="多次发送未成功：" + res.safe_detail)
                )
            return await done(
                NotificationPushResult(
                    status="pending", detail=res.safe_detail, next=retry_at, keep_started=resumed
                )
            )
        if outcome == "rejected":
            if resumed:
                return await done(
                    NotificationPushResult(
                        status="send_unknown",
                        detail="此前发送结果未知，重试请求被拒绝，请核对后确认收到或再次发送",
                    )
                )
            status = "failed"
            if res.code in ("invalid_staff", "target_missing"):
                status = "target_unavailable"
            return await done(NotificationPushResult(status=status, detail=res.safe_detail))
        if idempotent and item.attempts < 5 and elapsed_us < PUSH_IDEMPOTENCY_WINDOW_US:
            return await done(
                NotificationPushResult(
                    status="pending",
                    detail=res.safe_detail + "，将用同一发送 key 重试",
                    next=now + dt.timedelta(seconds=5),
                    keep_started=True,
                )
            )
        return await done(NotificationPushResult(status="send_unknown", detail=res.safe_detail))

    async def _check_delivery_target(
        self, bot: models.NotificationBot, item: models.NotificationDelivery
    ) -> models.BotUserBinding:
        if is_webhook(bot):
            return models.BotUserBinding()
        if item.origin != "chat":
            return await self._check_push_target(bot, item.target_id, True)
        if item.target_type == "group":
            if bot.tenant_state != BotTenantLocked:
                raise NotificationError("企业尚未确认")
            return models.BotUserBinding()
        return await self._check_push_target(bot, item.target_id, False)

    async def _run_url(self, run_id: str) -> str:
        address = await self.public_address()
        if run_id == "" or not usable_public_url(address):
            return ""
        return address + "/#/runs/" + urllib.parse.quote(run_id, safe="")

    # --- Compatibility aliases ---

    PublicAddress = public_address
    Sessions = sessions
    Send = send
    VerifyPushTarget = verify_push_target
    SendWebhookTest = send_webhook_test
    ProcessOne = process_one
    Start = start
    BotWorkersEnabled = staticmethod(bot_workers_enabled)


class NotificationError(Exception):
    """Generic notification service error with a user-facing message."""


def waiting_node_stale(run: models.Run, item: models.NotificationDelivery) -> bool:
    node = (run.nodes or {}).get(item.node_id)
    if item.event_type == "waiting_reminder" and not run_accepts_approval(run):
        return True
    if terminal_run_status(run.status):
        return True
    if node is None:
        return True
    return (
        node.status != "waiting_approval"
        or node.attempt != item.attempt
        or node.rework_count != item.rework_count
    )


def classify_provider_send(err: BaseException | None) -> Any:
    return Service.classify_provider_send(Service(store=None), err)


def random_token() -> str:
    return _random_token()


def bot_workers_enabled() -> bool:
    return Service.bot_workers_enabled()