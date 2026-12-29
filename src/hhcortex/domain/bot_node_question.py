"""Chat answer hint for approval-node questions."""

from __future__ import annotations

from hhcortex import locale as _locale

from .constants import BotChannelDingTalk


def node_answer_hint(channel: str, chat_type: str, *languages: str) -> str:
    if languages and languages[0] == _locale.ENGLISH:
        hint = "Send “Answer: your answer”"
        if chat_type == "group":
            hint = "Mention the bot and send “Answer: your answer”"
        if channel != BotChannelDingTalk:
            hint += " or reply to this message"
        return hint + ". The node will continue with your answer."
    hint = "发送「回答：你的答案」"
    if chat_type == "group":
        hint = "@我 发送「回答：你的答案」"
    if channel != BotChannelDingTalk:
        hint += "，或引用本条消息回复"
    return "回答方式：" + hint + "。答案会提交给这个节点，节点按流程继续。"


__all__ = ["node_answer_hint"]