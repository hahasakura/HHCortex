"""Chat answers to node approval questions."""

from __future__ import annotations

import re
from typing import Any

from . import gin_helpers as gh
from .bot_interaction_records import truncate_runes

BOT_NODE_QUESTION_WINDOW_SECONDS = 7 * 24 * 3600

BOT_NODE_ANSWER_PREFIX = re.compile(r"^(?:回答|答复|answer)\s*(\d{1,2})?\s*[:：]\s*", re.IGNORECASE)


def bot_node_answer_text(text: str) -> tuple[str, int, bool]:
    match = BOT_NODE_ANSWER_PREFIX.match(text or "")
    if match is None:
        return "", 0, False
    pick = 0
    if match.group(1):
        try:
            pick = int(match.group(1), 10)
        except ValueError:
            pick = 0
    return (text[match.end():]).strip(), pick, True


class BotNodeQuestion:
    def __init__(self, delivery: Any, question: str) -> None:
        self.delivery = delivery
        self.question = question


def _channel_kind(bot: Any) -> str:
    try:
        from hhcortex.domain.notification import channel_kind

        return channel_kind(bot)
    except Exception:
        return str(getattr(bot, "channel", "") or "wecom").strip().lower() or "wecom"


def bot_channel_name(bot: Any) -> str:
    kind = _channel_kind(bot)
    if kind == "feishu":
        return "飞书"
    if kind == "dingtalk":
        return "钉钉"
    if kind == "wecom_webhook":
        return "企业微信群机器人"
    return "企业微信"


def bot_delivery_in_chat(delivery: Any, conv: Any, sender: str) -> bool:
    if (
        getattr(delivery, "target_type", "") != getattr(conv, "chat_type", "")
        or getattr(delivery, "event_type", "") != "waiting"
        or getattr(delivery, "node_id", "") == ""
    ):
        return False
    chat_type = getattr(conv, "chat_type", "")
    if chat_type == "group":
        return getattr(delivery, "target_id", "") == getattr(conv, "chat_id", "")
    return getattr(delivery, "target_id", "") in (getattr(conv, "chat_id", ""), sender)


def _node_question(run: Any, node_id: str) -> str:
    try:
        from hhcortex.domain.run import node_run_question

        nodes = getattr(run, "nodes", None) or {}
        node = nodes.get(node_id) if hasattr(nodes, "get") else None
        return node_run_question(node) or ""
    except Exception:
        nodes = getattr(run, "nodes", None) or {}
        node = nodes.get(node_id) if hasattr(nodes, "get") else None
        if node is None:
            return ""
        for attr in ("question", "Question"):
            value = getattr(node, attr, None)
            if callable(value):
                value = value()
            if value:
                return str(value)
        return ""


def _node_of(run: Any, node_id: str) -> Any:
    nodes = getattr(run, "nodes", None) or {}
    if hasattr(nodes, "get"):
        return nodes.get(node_id)
    for node in nodes:
        if getattr(node, "node_id", "") == node_id:
            return node
    return None


def _execution_blocked_reason(issue: Any) -> str:
    method = getattr(issue, "execution_blocked_reason", None) or getattr(issue, "ExecutionBlockedReason", None)
    if callable(method):
        return str(method() or "")
    try:
        from hhcortex.domain.issue import issue_execution_blocked_reason

        return issue_execution_blocked_reason(issue) or ""
    except Exception:
        return ""


def _terminal_run_status(status: str) -> bool:
    try:
        from hhcortex.domain.run_eval import terminal_run_status

        return bool(terminal_run_status(status))
    except Exception:
        return status in ("succeeded", "failed", "cancelled", "canceled", "completed", "passed", "rejected")


def _t(lang: str, zh: str, en: str) -> str:
    return en if str(lang).lower().startswith("en") else zh


def _normalize_lang(languages: tuple[Any, ...]) -> str:
    if not languages:
        return "zh"
    value = languages[0]
    return "en" if str(value).lower().startswith("en") else "zh"


def bot_node_question_stale(run: Any, delivery: Any, *languages: Any) -> str:
    lang = _normalize_lang(languages)
    status = str(getattr(run, "status", "") or "")
    if status == "cancelled" or bool(getattr(run, "cancel_requested", False)):
        return _t(lang, "运行已取消，答案未提交。", "The run was cancelled. The answer was not submitted.")
    if _terminal_run_status(status):
        return _t(lang, "运行已结束，答案未提交。", "The run has ended. The answer was not submitted.")
    node = _node_of(run, getattr(delivery, "node_id", ""))
    if (
        node is None
        or str(getattr(node, "status", "") or "") != "waiting_approval"
        or int(getattr(node, "attempt", 0) or 0) != int(getattr(delivery, "attempt", 0) or 0)
        or int(getattr(node, "rework_count", 0) or 0) != int(getattr(delivery, "rework_count", 0) or 0)
    ):
        return _t(
            lang,
            "这个问题已经回答过，或节点已结束，答案未提交。请在平台查看运行状态。",
            "The node has ended or the question was already answered. Check the current status in HHCortex.",
        )
    return ""


class BotNodeAnswerMixin:
    """Bot approval-answer methods mixed into ``AssistantHandlers``."""

    async def _run_state(self, run_id: str) -> Any:
        store = getattr(self, "store", None) or getattr(self, "repo", None)
        runs = getattr(store, "runs", None) if store is not None else None
        if runs is not None:
            for name in ("run_state", "RunState"):
                method = getattr(runs, name, None)
                if callable(method):
                    try:
                        return await gh.await_maybe(method(run_id))
                    except Exception:
                        return None
        return None

    async def bot_open_node_questions(self, bot: Any, conv: Any, sender: str) -> list[BotNodeQuestion]:
        targets = [getattr(conv, "chat_id", "")]
        if getattr(conv, "chat_type", "") != "group" and sender != getattr(conv, "chat_id", ""):
            targets.append(sender)
        from datetime import UTC, datetime, timedelta

        since = datetime.now(UTC) - timedelta(seconds=BOT_NODE_QUESTION_WINDOW_SECONDS)
        store = getattr(self, "store", None) or getattr(self, "repo", None)
        notifications = getattr(store, "notifications", None) if store is not None else None
        deliveries: list[Any] = []
        for target in targets:
            items: list[Any] = []
            method = None
            if notifications is not None:
                method = getattr(notifications, "chat_waiting_deliveries", None) or getattr(
                    notifications, "ChatWaitingDeliveries", None
                )
            if callable(method):
                try:
                    items = list(
                        await gh.await_maybe(
                            method(
                                getattr(bot, "id", ""),
                                getattr(conv, "chat_type", ""),
                                target,
                                since,
                            )
                        )
                        or []
                    )
                except Exception:
                    items = []
            deliveries.extend(items)
        seen: set[str] = set()
        open_questions: list[BotNodeQuestion] = []
        for delivery in deliveries:
            key = "%s/%s/%d/%d" % (
                getattr(delivery, "run_id", ""),
                getattr(delivery, "node_id", ""),
                int(getattr(delivery, "attempt", 0) or 0),
                int(getattr(delivery, "rework_count", 0) or 0),
            )
            if key in seen:
                continue
            seen.add(key)
            run = await self._run_state(getattr(delivery, "run_id", ""))
            if run is None:
                continue
            ctx = getattr(run, "execution_context", None)
            if getattr(ctx, "project_id", "") != getattr(bot, "project_id", ""):
                continue
            if bot_node_question_stale(run, delivery) != "":
                continue
            question = _node_question(run, getattr(delivery, "node_id", ""))
            if question != "":
                open_questions.append(BotNodeQuestion(delivery, question))
        return open_questions

    async def _delivery_by_platform_message(self, bot_id: str, message_id: str) -> Any:
        store = getattr(self, "store", None) or getattr(self, "repo", None)
        notifications = getattr(store, "notifications", None) if store is not None else None
        if notifications is None:
            return None
        method = getattr(notifications, "notification_delivery_by_platform_message", None) or getattr(
            notifications, "NotificationDeliveryByPlatformMessage", None
        )
        if not callable(method):
            return None
        try:
            return await gh.await_maybe(method(bot_id, message_id))
        except Exception:
            return None

    async def _interaction_by_platform_message(self, bot_id: str, message_id: str) -> Any:
        store = getattr(self, "store", None) or getattr(self, "repo", None)
        if store is None:
            return None
        for obj in (store, getattr(store, "bot_interactions", None), getattr(store, "assistant", None)):
            if obj is None:
                continue
            method = getattr(obj, "bot_interaction_by_platform_message", None) or getattr(
                obj, "BotInteractionByPlatformMessage", None
            )
            if callable(method):
                try:
                    return await gh.await_maybe(method(bot_id, message_id))
                except Exception:
                    return None
        return None

    async def _delivery_by_id(self, delivery_id: str) -> Any:
        store = getattr(self, "store", None) or getattr(self, "repo", None)
        notifications = getattr(store, "notifications", None) if store is not None else None
        if notifications is None:
            return None
        method = getattr(notifications, "notification_delivery", None) or getattr(
            notifications, "NotificationDelivery", None
        )
        if not callable(method):
            return None
        try:
            return await gh.await_maybe(method(delivery_id))
        except Exception:
            return None

    async def bot_quoted_node_question(
        self, bot: Any, conv: Any, item: Any
    ) -> tuple[Any, bool, bool]:
        reply_to = str(getattr(item, "reply_to", "") or "")
        sender = str(getattr(item, "sender_id", "") or "")
        if reply_to != "":
            delivery = await self._delivery_by_platform_message(getattr(bot, "id", ""), reply_to)
            if delivery is None:
                post = await self._interaction_by_platform_message(getattr(bot, "id", ""), reply_to)
                if (
                    post is None
                    or getattr(post, "action", "") != "notification"
                    or not getattr(post, "delivery_id", "")
                ):
                    return None, False, False
                delivery = await self._delivery_by_id(str(getattr(post, "delivery_id", "")))
                if delivery is None:
                    return None, False, False
            quoted = (
                getattr(delivery, "project_id", "") == getattr(bot, "project_id", "")
                and bot_delivery_in_chat(delivery, conv, sender)
            )
            return delivery, quoted, False
        quote = str(getattr(item, "quote", "") or "").strip()
        if quote == "":
            return None, False, False
        try:
            from hhcortex.botinteraction.cards import WeComNodeQuestionRefPrefix
        except Exception:
            WeComNodeQuestionRefPrefix = ""
        line = quote.split("\n", 1)[0]
        if WeComNodeQuestionRefPrefix and line.startswith(WeComNodeQuestionRefPrefix):
            delivery_id = line[len(WeComNodeQuestionRefPrefix):].strip()
            if delivery_id == "" or len(delivery_id) > 64:
                return None, False, True
            delivery = await self._delivery_by_id(delivery_id)
            if (
                delivery is None
                or getattr(delivery, "bot_id", "") != getattr(bot, "id", "")
                or getattr(delivery, "project_id", "") != getattr(bot, "project_id", "")
                or not bot_delivery_in_chat(delivery, conv, sender)
            ):
                return delivery, False, True
            if getattr(delivery, "status", "") in ("sending", "sent", "send_unknown"):
                return delivery, True, False
            return delivery, False, True
        try:
            from hhcortex.domain.bot_node_question import node_answer_hint

            hint = node_answer_hint("wecom", getattr(conv, "chat_type", ""))
        except Exception:
            hint = ""
        if hint and hint in quote:
            return None, False, True
        text = quote[len("问题："):].strip() if quote.startswith("问题：") else quote
        for open_question in await self.bot_open_node_questions(bot, conv, sender):
            prefix = open_question.question[:15]
            if prefix and text.startswith(prefix):
                return None, False, True
        return None, False, False

    async def _bot_execution_user_for_answer(self, bot: Any, sender: str) -> Any:
        method = getattr(self, "bot_execution_user", None)
        if callable(method):
            return await gh.await_maybe(method(bot, sender))
        from .bot_interactions import bot_execution_user

        return await bot_execution_user(getattr(self, "server", None), bot, sender)

    async def _bot_sender_note_for_answer(self, bot: Any, item: Any) -> str:
        method = getattr(self, "bot_sender_note", None)
        if callable(method):
            return str(await gh.await_maybe(method(bot, item)) or "")
        try:
            from .bot_chat_actor import bot_sender_note

            return str(await gh.await_maybe(bot_sender_note(self, bot, item)) or "")
        except Exception:
            return ""

    async def bot_node_answer(
        self, ctx: Any, bot: Any, conv: Any, item: Any
    ) -> tuple[str, bool]:
        try:
            from hhcortex import locale as _locale

            lang = _locale.from_context()
            if _locale.for_message(str(getattr(item, "content", "") or "")) == _locale.ENGLISH:
                lang = _locale.ENGLISH
        except Exception:
            lang = "zh"
        try:
            from .bot_clarify import bot_clarify_text

            text = bot_clarify_text(str(getattr(item, "content", "") or ""))
        except Exception:
            text = str(getattr(item, "content", "") or "").strip()
            while text.startswith("@"):
                if " " not in text:
                    text = ""
                    break
                text = text.split(" ", 1)[1].strip()
        answer, pick, prefixed = bot_node_answer_text(text)
        delivery, quoted, needs_pick = await self.bot_quoted_node_question(bot, conv, item)
        if not quoted and not prefixed and not needs_pick:
            return "", False
        if quoted and not prefixed:
            answer = text
        if not quoted:
            open_questions = await self.bot_open_node_questions(bot, conv, str(getattr(item, "sender_id", "") or ""))
            if len(open_questions) == 0:
                return (
                    _t(
                        lang,
                        "这个会话没有待回答的节点问题，答案未提交。问题可能已经回答、节点已结束或运行已取消，请在平台查看运行状态。",
                        "There are no open node questions in this chat. Check the run in HHCortex for its current status.",
                    ),
                    True,
                )
            if 0 < pick <= len(open_questions):
                delivery = open_questions[pick - 1].delivery
            elif (
                prefixed
                and pick == 0
                and str(getattr(item, "quote", "") or "").strip() == ""
                and len(open_questions) == 1
            ):
                delivery = open_questions[0].delivery
            else:
                return self.bot_node_question_list(open_questions, lang), True
        if answer == "":
            return _t(lang, "请在「回答：」后写上答案。", "Enter your answer after “Answer:”."), True
        return await self.submit_bot_node_answer(ctx, bot, conv, item, delivery, answer), True

    def bot_node_question_list(self, open_questions: list[BotNodeQuestion], *languages: Any) -> str:
        lang = _normalize_lang(languages)
        if lang == "en":
            lines = [f"This chat has {len(open_questions)} open node questions. Send “Answer NUMBER: your answer”:"]
            for index, question in enumerate(open_questions):
                lines.append(
                    f"{index + 1}. {getattr(question.delivery, 'source_name', '')}: "
                    f"{truncate_runes(question.question, 80)}"
                )
            return "\n".join(lines)
        lines = [f"这个会话有 {len(open_questions)} 个待回答的节点问题，请发送「回答 序号：你的答案」："]
        for index, question in enumerate(open_questions):
            lines.append(
                f"{index + 1}. 「{getattr(question.delivery, 'source_name', '')}」："
                f"{truncate_runes(question.question, 80)}"
            )
        return "\n".join(lines)

    async def submit_bot_node_answer(
        self,
        ctx: Any,
        bot: Any,
        conv: Any,
        item: Any,
        delivery: Any,
        answer: str,
    ) -> str:
        try:
            from hhcortex import locale as _locale

            lang = _locale.from_context()
        except Exception:
            lang = "zh"
        sender = str(getattr(item, "sender_id", "") or "")
        try:
            user = await self._bot_execution_user_for_answer(bot, sender)
        except Exception as exc:
            if lang == "en":
                return "The linked platform account cannot submit the answer. Check its identity and project access."
            return "答案未提交：" + str(exc) + "。"
        run = await self._run_state(str(getattr(delivery, "run_id", "") or ""))
        if run is None or getattr(getattr(run, "execution_context", None), "project_id", "") != getattr(
            bot, "project_id", ""
        ):
            return _t(lang, "运行已不存在，答案未提交。", "The run no longer exists. The answer was not submitted.")
        stale = bot_node_question_stale(run, delivery, lang)
        if stale != "":
            return stale
        node_id = str(getattr(delivery, "node_id", "") or "")
        if _node_question(run, node_id) == "":
            source_name = str(getattr(delivery, "source_name", "") or "")
            if lang == "en":
                return (
                    source_name
                    + " is waiting for approval. Use the approval card or open the run in HHCortex."
                )
            return f"「{source_name}」在等待人工确认，没有需要回答的问题。请用卡片按钮或到平台处理。"
        issue_id = str(getattr(getattr(run, "execution_context", None), "issue_id", "") or "")
        store = getattr(self, "store", None) or getattr(self, "repo", None)
        issues = getattr(store, "issues", None) if store is not None else None
        if issues is not None and issue_id:
            issue = None
            method = getattr(issues, "issue", None) or getattr(issues, "Issue", None)
            if callable(method):
                try:
                    issue = await gh.await_maybe(method(issue_id))
                except Exception:
                    issue = None
            if issue is not None:
                blocked = _execution_blocked_reason(issue)
                if blocked != "":
                    return blocked
        reason = (
            bot_channel_name(bot)
            + "回答节点问题，平台账号："
            + str(getattr(user, "login_name", "") or "")
            + "，发送者："
            + await self._bot_sender_note_for_answer(bot, item)
        )
        try:
            from hhcortex.engine.bot_control import NodeExpectation
        except Exception:

            class NodeExpectation:  # type: ignore[no-redef]
                def __init__(self, node_id: str, status: str, attempt: int, rework_count: int) -> None:
                    self.node_id = node_id
                    self.status = status
                    self.attempt = attempt
                    self.rework_count = rework_count

        expected = NodeExpectation(
            node_id,
            "waiting_approval",
            int(getattr(delivery, "attempt", 0) or 0),
            int(getattr(delivery, "rework_count", 0) or 0),
        )
        engine = getattr(self, "engine", None)
        method = getattr(engine, "retry_context", None) or getattr(engine, "RetryContext", None)
        try:
            if not callable(method):
                raise RuntimeError("engine retry unavailable")
            await gh.await_maybe(
                method(
                    ctx,
                    str(getattr(delivery, "run_id", "") or ""),
                    node_id,
                    reason,
                    answer,
                    expected,
                )
            )
        except Exception:
            current = await self._run_state(str(getattr(delivery, "run_id", "") or ""))
            if current is not None:
                stale = bot_node_question_stale(current, delivery, lang)
                if stale != "":
                    return stale
            return _t(
                lang,
                "答案未提交，请在平台查看当前运行状态。",
                "The answer was not submitted. Check the current run status in HHCortex.",
            )
        source_name = str(getattr(delivery, "source_name", "") or "")
        if lang == "en":
            done = f"The answer was submitted to {source_name}. The node will continue with it."
        else:
            done = f"已把答案提交给「{source_name}」，节点会带着答案继续执行。"
        if getattr(conv, "chat_type", "") == "group":
            try:
                from hhcortex.botinteraction.clarify_card import display_name

                name = display_name(user)
            except Exception:
                name = str(getattr(user, "chinese_name", "") or getattr(user, "login_name", "") or "")
            done += _t(lang, "回答人：" + name + "。", " Answered by " + name + ".")
        return done


def register_routes(server: Any) -> None:
    """No dedicated routes; methods are exposed on AssistantHandlers."""
    return


botNodeAnswerText = bot_node_answer_text
botDeliveryInChat = bot_delivery_in_chat
botNodeQuestionStale = bot_node_question_stale
BOT_NODE_QUESTION_WINDOW = BOT_NODE_QUESTION_WINDOW_SECONDS

__all__ = [
    "BOT_NODE_ANSWER_PREFIX",
    "BOT_NODE_QUESTION_WINDOW",
    "BOT_NODE_QUESTION_WINDOW_SECONDS",
    "BotNodeAnswerMixin",
    "BotNodeQuestion",
    "bot_delivery_in_chat",
    "bot_node_answer_text",
    "bot_node_question_stale",
    "register_routes",
]