from __future__ import annotations

import dataclasses
from typing import Any

from ..domain.constants import (
    BotTerminalNotificationExpired,
    BotTerminalTargetUnavailable,
    NotificationOriginChat,
)
from ..domain.models import NotificationDelivery
from ..domain.notification import identity_scope
from ..repo.bot_interactions import BotInteractionNotFoundError, bot_message_id
from .channel import Rejected, SendResult
from .util import DefaultMessageError, parse_json_object


class WeComOriginUnavailable(DefaultMessageError):
    _default_message = "发起成员已解除原平台账号绑定或该账号已没有该项目的权限，未发回私聊"


ErrWeComOriginUnavailable = WeComOriginUnavailable


async def project_visible(store: Any, project_id: str, user_id: int) -> bool:
    """The read permission required to receive a notification."""
    user = await store.users.user(user_id)
    if user is None:
        return False
    project = await store.projects.project(project_id)
    if project is None:
        return False
    if project.owner_id == user.id or await store.users.is_platform_admin(user.login_name):
        return True
    for member in project.members or []:
        if member.user_id == user.id:
            return True
    return False


ProjectVisible = project_visible


async def check_we_com_origin_target(
    bot: Any, delivery: NotificationDelivery, store: Any = None
) -> None:
    if delivery.origin != NotificationOriginChat or delivery.target_type == "group":
        return
    if store is None:
        raise ValueError("store is required")
    binding = await store.users.bot_user_binding(identity_scope(bot), delivery.target_id)
    if (
        binding is None
        or binding.user_id == 0
        or (delivery.origin_user_id != 0 and binding.user_id != delivery.origin_user_id)
        or not await project_visible(store, delivery.project_id, binding.user_id)
    ):
        raise WeComOriginUnavailable()


def notification_interaction_id(bot_id: str, action: str, delivery: NotificationDelivery) -> str:
    """Shares an interaction on automatic recovery and allocates a new one after
    an explicit notification resend."""
    key = action.replace("_", "-") + ":" + delivery.id
    if delivery.delivery_generation > 0:
        key += ":" + str(delivery.delivery_generation)
    return bot_message_id(bot_id, key)


def notificationInteractionID(bot_id: str, action: str, delivery: NotificationDelivery) -> str:
    return notification_interaction_id(bot_id, action, delivery)


async def notification_card_task_matches(
    svc: Any, bot_id: str, delivery: NotificationDelivery, task_id: str
) -> bool:
    if task_id == "":
        return False
    target = notification_interaction_id(bot_id, "notification", delivery)
    try:
        card = await svc.store.bot_interactions.bot_interaction(target)
    except BotInteractionNotFoundError:
        if delivery.status == "sent" and delivery.delivery_generation > 0:
            # Previously sent cards predate generation-scoped interaction IDs.
            legacy = dataclasses.replace(delivery, delivery_generation=0)
            target = notification_interaction_id(bot_id, "notification", legacy)
            try:
                card = await svc.store.bot_interactions.bot_interaction(target)
            except Exception:
                return False
    except Exception:
        return False
    return card.card_task_id == task_id


async def notification_send_rejection(
    svc: Any, bot: Any, item: Any, conv: Any
) -> SendResult | None:
    """Runs on the live worker immediately before sending a queued notification.
    Its target and generation may have changed in the queue."""
    from .cards import actions_for_delivery

    try:
        delivery = await svc.store.notifications.notification_delivery(item.delivery_id)
    except Exception:
        delivery = None
    if (
        delivery is None
        or delivery.bot_id != bot.id
        or delivery.project_id != bot.project_id
        or delivery.target_id != conv.chat_id
        or delivery.target_type != conv.chat_type
        or item.id != notification_interaction_id(bot.id, item.action, delivery)
    ):
        return SendResult(outcome=Rejected, code=BotTerminalNotificationExpired, safe_detail="通知已失效")
    try:
        await svc.check_we_com_origin_target(bot, delivery)
    except Exception as err:
        return SendResult(outcome=Rejected, code=BotTerminalTargetUnavailable, safe_detail=str(err))
    if item.action == "notification_details" and len(await actions_for_delivery(svc.store, delivery)) == 0:
        from .cards import ErrCardExpired

        return SendResult(
            outcome=Rejected,
            code=BotTerminalNotificationExpired,
            safe_detail=str(ErrCardExpired()),
        )
    return None


__all__ = [
    "ErrWeComOriginUnavailable",
    "ProjectVisible",
    "WeComOriginUnavailable",
    "check_we_com_origin_target",
    "notificationInteractionID",
    "notification_card_task_matches",
    "notification_interaction_id",
    "notification_send_rejection",
    "parse_json_object",
    "project_visible",
]