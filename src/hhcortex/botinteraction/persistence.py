from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _mysql_error_number(err: BaseException) -> int | None:
    for attr in ("errno", "number", "code"):
        value = getattr(err, attr, None)
        if isinstance(value, int):
            return value
    orig = getattr(err, "orig", None)
    if isinstance(orig, BaseException) and orig is not err:
        number = _mysql_error_number(orig)
        if number is not None:
            return number
    args = getattr(err, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    return None


async def save_reply(
    svc: Any, item: Any, lease: Any, reply: str, detail: str
) -> tuple[str, str, BaseException | None]:
    """Persist the reply, turning a legacy utf8mb3 table failure into a clear
    terminal reply instead of an orphaned running request."""
    try:
        await svc.store.bot_interactions.save_bot_reply(item, lease, reply, detail)
        return reply, detail, None
    except Exception as err:
        number = _mysql_error_number(err)
        if number is not None:
            logger.info("wecom reply persistence failed id=%s mysql_code=%d", item.id, number)
            if number in (1366, 3988):
                reply = (
                    "AI 回复已生成，但数据库无法保存部分字符。请联系管理员将 Bot 消息表升级为 utf8mb4，然后重新发送请求。"
                )
                detail = f"消息保存失败：MySQL {number}，请升级 bot_interactions 字符集为 utf8mb4"
                try:
                    await svc.store.bot_interactions.save_bot_reply(item, lease, reply, detail)
                    return reply, detail, None
                except Exception as retry_err:
                    return reply, detail, retry_err
        else:
            logger.info("wecom reply persistence failed id=%s error_type=%s", item.id, type(err).__name__)
        return reply, detail, err