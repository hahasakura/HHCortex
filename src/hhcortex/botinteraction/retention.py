from __future__ import annotations

import datetime as dt
import logging
import os
from collections.abc import Callable
from typing import Any

from ..repo.bot_interactions import BotRetentionPolicy, BotRetentionResult

logger = logging.getLogger(__name__)

defaultBodyRetentionDays = 90
defaultRecordRetentionDays = 180
retentionBatch = 1000
retentionBatches = 10

NativeLogCleaner = Callable[[Any, list[Any]], list[Any]]


def _days(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw == "":
        return default
    if not _is_int(raw):
        logger.info("bot retention: %s=%r is not a number of days, using %d", name, raw, default)
        return default
    n = int(raw, 10)
    if n < 0 or n > 36500:
        logger.info("bot retention: %s=%r is not a number of days, using %d", name, raw, default)
        return default
    return n


def _is_int(raw: str) -> bool:
    body = raw[1:] if raw[:1] in ("+", "-") else raw
    return bool(body) and all("0" <= c <= "9" for c in body)


def retention_policy_from_env() -> BotRetentionPolicy:
    """Read AGENTFLOW_BOT_BODY_RETENTION_DAYS and
    AGENTFLOW_BOT_RECORD_RETENTION_DAYS. 0 disables that horizon; invalid
    values fall back to the default. A record horizon shorter than the body
    horizon is raised to it."""
    body = _days("AGENTFLOW_BOT_BODY_RETENTION_DAYS", defaultBodyRetentionDays)
    record = _days("AGENTFLOW_BOT_RECORD_RETENTION_DAYS", defaultRecordRetentionDays)
    if body > 0 and record > 0 and record < body:
        logger.info(
            "bot retention: record retention %d days is shorter than body retention %d days, using %d",
            record,
            body,
            body,
        )
        record = body
    return BotRetentionPolicy(
        body=dt.timedelta(days=body),
        record=dt.timedelta(days=record),
        batch=retentionBatch,
        batches=retentionBatches,
    )


RetentionPolicyFromEnv = retention_policy_from_env


async def run_retention(
    svc: Any, ctx: Any, now: dt.datetime, policy: BotRetentionPolicy
) -> tuple[BotRetentionResult, int, BaseException | None]:
    """Apply the policy once: database rows first, then the native logs whose
    body horizon passed."""
    res = BotRetentionResult()
    for purge in (
        svc.store.bot_interactions.purge_bot_interactions,
        svc.store.notifications.purge_bot_notifications,
        svc.store.assistant.purge_bot_chat_records,
    ):
        try:
            part = await purge(now, policy)
        except Exception as err:
            return res, 0, err
        res.add(part)
    if policy.body <= dt.timedelta(0) or svc.native_logs is None:
        return res, 0, None
    batch = policy.batch if policy.batch > 0 else retentionBatch
    try:
        due = await svc.store.assistant.due_bot_native_cleanups(now - policy.body, batch)
    except Exception as err:
        return res, 0, err
    if not due:
        return res, 0, None
    handled = 0
    outs = svc.native_logs(ctx, due)
    if hasattr(outs, "__await__"):
        outs = await outs
    for out in outs:
        try:
            await svc.store.assistant.record_bot_native_cleanup(out, now)
        except Exception as err:
            return res, handled, err
        handled += 1
    return res, handled, None


RunRetention = run_retention


async def retention_tick(svc: Any, ctx: Any, now: dt.datetime) -> None:
    if svc.retention is None:
        return
    res, logs, err = await run_retention(svc, ctx, now, svc.retention)
    if err is not None:
        logger.info("bot retention: cleanup failed: %s", err)
    if res.total() > 0 or logs > 0:
        logger.info(
            "bot retention: interaction bodies=%d interactions=%d notification bodies=%d notifications=%d "
            "drafts expired=%d draft bodies=%d drafts=%d native mappings=%d native logs handled=%d",
            res.interaction_bodies,
            res.interactions,
            res.delivery_bodies,
            res.deliveries,
            res.drafts_expired,
            res.draft_bodies,
            res.drafts,
            res.native_mappings,
            logs,
        )