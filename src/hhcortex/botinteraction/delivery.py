from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from .. import credcrypt
from ..repo.bot_interactions import (
    BotLeaseLow,
    BotSendOutcome,
    BotSendPolicy,
    BotStateConflict,
)
from .channel import Delivered, NotDelivered, Rejected, SendResult, Unknown
from .util import from_unix_us, random_id

logger = logging.getLogger(__name__)

actionSystemNotice = "system_notice"

sendTimeout = 10.0

SEND_TIMEOUT_SECONDS = sendTimeout


def send_policy(bot: Any) -> BotSendPolicy:
    """Feishu de-duplicates a reply carrying the same uuid for one hour."""
    from ..domain.constants import BotChannelFeishu
    from ..domain.notification import channel_kind

    return BotSendPolicy(idempotent=channel_kind(bot) == BotChannelFeishu)


PushIdempotent = lambda bot: send_policy(bot).idempotent


def push_idempotent(bot: Any) -> bool:
    return send_policy(bot).idempotent


async def reply_route(svc: Any, item: Any) -> Any:
    """Rebuild the routing data persisted with the interaction."""
    from .channel import ReplyRoute

    route = ReplyRoute(request_id=item.request_id or "")
    if item.reply_route:
        if credcrypt.is_sealed(item.reply_route):
            try:
                webhook = await svc.store.users.open_bot_route(item.bot_id, item.id, item.reply_route)
                route.webhook = webhook
            except Exception as err:
                logger.info("bot reply route unavailable id=%s err=%s", item.id, err)
        else:
            route.message_id = item.reply_route
    if item.route_expires_at_us and item.route_expires_at_us > 0:
        route.expires_at = from_unix_us(item.route_expires_at_us)
    return route


def outcome_for(result: SendResult) -> BotSendOutcome:
    out = BotSendOutcome(
        platform_message_id=result.platform_message_id,
        code=result.code,
        detail=result.safe_detail,
    )
    if result.outcome == Delivered:
        out.outcome = "delivered"
    elif result.outcome == NotDelivered:
        out.outcome = "not_delivered"
        if not result.retryable:
            out.outcome = "rejected"
    elif result.outcome == Rejected:
        out.outcome = "rejected"
    else:
        out.outcome = "unknown"
    if out.detail == "":
        out.detail = "回复发送结果：" + out.outcome
    return out


async def deliver(
    svc: Any,
    ctx: Any,
    item_id: str,
    lease: Any,
    policy: BotSendPolicy,
    send: Callable[[Any, Any], Any],
) -> BaseException | None:
    """Run one send attempt of a ready interaction."""
    import asyncio
    import inspect

    try:
        sending = await svc.store.bot_interactions.begin_bot_send(item_id, lease, policy)
    except (BotStateConflict, BotLeaseLow):
        return None
    except Exception as err:
        return err

    async def run_send() -> SendResult:
        result = send(ctx, sending)
        if inspect.isawaitable(result):
            result = await result
        return result

    try:
        async with asyncio.timeout(sendTimeout):
            result = await run_send()
    except TimeoutError:
        from .context import DeadlineExceeded

        result = SendResult(outcome=Unknown, code="timeout", safe_detail=str(DeadlineExceeded("context deadline exceeded")))
    except Exception as err:
        result = SendResult(outcome=Unknown, code="unclassified", safe_detail=str(err))
    try:
        await svc.store.bot_interactions.finish_bot_send(item_id, lease, policy, outcome_for(result))
    except Exception as err:
        logger.info(
            "bot late send receipt id=%s outcome=%s code=%s err=%s",
            item_id,
            result.outcome,
            result.code,
            err,
        )
        return err
    return None


__all__ = [
    "SEND_TIMEOUT_SECONDS",
    "PushIdempotent",
    "actionSystemNotice",
    "deliver",
    "from_unix_us",
    "outcome_for",
    "push_idempotent",
    "random_id",
    "reply_route",
    "sendTimeout",
    "send_policy",
]