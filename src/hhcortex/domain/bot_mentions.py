"""Bot reminder @mention parsing and validation."""

from __future__ import annotations

import json
import re
from dataclasses import replace

from .models import BotMentions, NotificationDelivery
from .user import DomainError

MaxBotMentions = 20

_BOT_MENTION_USER_ID = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
_BOT_MENTION_MOBILE = re.compile(r"^\+?[0-9]{5,20}$")


def bot_mentions_empty(m: BotMentions | None) -> bool:
    if m is None:
        return True
    return not m.user_ids and not m.mobiles and not m.all


def delivery_mentions(item: NotificationDelivery) -> BotMentions:
    chosen_raw = item.mentions or ""
    if chosen_raw != "":
        try:
            data = json.loads(chosen_raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            chosen = BotMentions.from_wire(data)
            return chosen
    return BotMentions()


def normalize_bot_mentions(m: BotMentions) -> BotMentions | None:
    out = replace(m, user_ids=[], mobiles=[])
    for raw in m.user_ids:
        ident = (raw or "").strip()
        if ident == "" or ident in out.user_ids:
            continue
        if ident.lower() == "@all":
            out.all = True
            continue
        if not _BOT_MENTION_USER_ID.match(ident):
            raise DomainError(f"成员 UserID「{ident}」格式无效")
        out.user_ids.append(ident)
    for raw in m.mobiles:
        mobile = (raw or "").strip().replace(" ", "").replace("-", "")
        if mobile == "" or mobile in out.mobiles:
            continue
        if not _BOT_MENTION_MOBILE.match(mobile):
            raise DomainError(f"手机号「{(raw or '').strip()}」格式无效")
        out.mobiles.append(mobile)
    if len(out.user_ids) + len(out.mobiles) > MaxBotMentions:
        raise DomainError(f"最多提醒 {MaxBotMentions} 名成员")
    if bot_mentions_empty(out):
        return None
    return out