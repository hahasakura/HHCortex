from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from .channel import (
    ChannelNotReady,
    Credential,
    Delivered,
    InboundSink,
    NotDelivered,
    Rejected,
    SendResult,
    Unknown,
    Verification,
)
from .util import truncate_utf8

wecomWebhookMarkdownLimit = 4096
wecomWebhookTextLimit = 2048

WEComWebhookKeyPattern = re.compile(r"^[A-Za-z0-9-]{16,128}$")
wecomWebhookKeyPattern = WEComWebhookKeyPattern


class WeComWebhookURLError(Exception):
    def __init__(
        self,
        message: str = "请填写企业微信群机器人的 Webhook 地址（https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…）或其中的 key",
    ) -> None:
        super().__init__(message)


errWeComWebhookURL = WeComWebhookURLError
ErrWeComWebhookURL = WeComWebhookURLError


def wecom_webhook_key(raw: str) -> str:
    key = (raw or "").strip()
    if "://" in key:
        try:
            parsed = urlparse(key)
        except ValueError as exc:
            raise WeComWebhookURLError() from exc
        if (
            parsed.scheme != "https"
            or parsed.hostname != "qyapi.weixin.qq.com"
            or parsed.netloc != "qyapi.weixin.qq.com"
            or parsed.path != "/cgi-bin/webhook/send"
        ):
            raise WeComWebhookURLError()
        values = parse_qs(parsed.query, keep_blank_values=True).get("key", [])
        key = values[0] if values else ""
    if not WEComWebhookKeyPattern.match(key):
        raise WeComWebhookURLError()
    return key


WeComWebhookKey = wecom_webhook_key


def wecom_webhook_body(msg: Any) -> dict[str, Any]:
    m = msg.mentions
    user_ids = list(getattr(m, "user_ids", []) or [])
    mobiles = list(getattr(m, "mobiles", []) or [])
    all_ = bool(getattr(m, "all", False))
    if len(mobiles) == 0 and not all_:
        content = msg.markdown or msg.text
        line = ""
        for uid in user_ids:
            line += "<@" + uid + ">"
        if line != "":
            content = truncate_utf8(content, wecomWebhookMarkdownLimit - len(line.encode("utf-8")) - 1) + "\n" + line
        else:
            content = truncate_utf8(content, wecomWebhookMarkdownLimit)
        return {"msgtype": "markdown", "markdown": {"content": content}}
    text: dict[str, Any] = {"content": truncate_utf8(msg.text, wecomWebhookTextLimit)}
    users = list(user_ids)
    if all_:
        users.append("@all")
    if len(users) > 0:
        text["mentioned_list"] = users
    if len(mobiles) > 0:
        text["mentioned_mobile_list"] = mobiles
    return {"msgtype": "text", "text": text}


WeComWebhookBody = wecom_webhook_body


def classify_wecom_webhook(status: int, data: bytes | str) -> SendResult:
    out: dict[str, Any] = {}
    try:
        parsed = json.loads(data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else data)
        if isinstance(parsed, dict):
            out = parsed
    except (ValueError, UnicodeDecodeError):
        pass
    code = out.get("errcode")
    if not isinstance(code, int) or isinstance(code, bool):
        code = None
    if status == 429:
        return SendResult(outcome=NotDelivered, code="429", retryable=True, safe_detail="企业微信限流，稍后重试")
    if status >= 500:
        return SendResult(outcome=Unknown, code=str(status), safe_detail="企业微信返回服务端错误，送达结果未知")
    if status != 200:
        return SendResult(
            outcome=Rejected,
            code=str(status),
            safe_detail=f"企业微信拒绝了这次发送（HTTP {status}）",
        )
    if code is None:
        return SendResult(outcome=Unknown, code="unparsed", safe_detail="企业微信 Webhook 响应无法识别，送达结果未知")
    if code == 0:
        return SendResult(outcome=Delivered)
    if code == 45009:
        return SendResult(
            outcome=NotDelivered,
            code="45009",
            retryable=True,
            safe_detail="超过企业微信群机器人发送频率（每分钟 20 条），稍后重试",
        )
    if code == 93000:
        return SendResult(
            outcome=Rejected,
            code="credential_invalid",
            safe_detail="Webhook 地址无效或机器人已被移出群聊，请重新填写",
        )
    if code == -1:
        return SendResult(outcome=Unknown, code="-1", safe_detail="企业微信系统繁忙，送达结果未知")
    return SendResult(
        outcome=Rejected,
        code=str(code),
        safe_detail=f"企业微信拒绝了这次发送（{code}）",
    )


ClassifyWeComWebhook = classify_wecom_webhook


class wecom_webhook_channel:
    def __init__(self, api: str = "https://qyapi.weixin.qq.com", http: httpx.AsyncClient | None = None) -> None:
        self.api = api
        self.http = http
        self.timeout = 15.0

    def kind(self) -> str:
        return "wecom_webhook"

    Kind = kind

    async def verify(self, ctx: Any, bot: Any, cred: Credential) -> Verification:
        wecom_webhook_key(cred.secret)
        return Verification()

    Verify = verify

    async def connect(self, ctx: Any, bot: Any, cred: Credential, sink: InboundSink) -> Any:
        raise ChannelNotReady("channel_not_ready")

    Connect = connect

    def _client(self) -> tuple[httpx.AsyncClient, bool]:
        if self.http is not None:
            return self.http, False
        return httpx.AsyncClient(timeout=self.timeout, follow_redirects=False), True

    async def push(self, ctx: Any, bot: Any, cred: Credential, msg: Any) -> SendResult:
        try:
            key = wecom_webhook_key(cred.secret)
        except WeComWebhookURLError:
            return SendResult(
                outcome=Rejected, code="credential_invalid", safe_detail="Webhook 地址无效，请重新填写"
            )
        try:
            raw = json.dumps(wecom_webhook_body(msg), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            url = self.api + "/cgi-bin/webhook/send?key=" + _query_escape(key)
        except Exception:
            return SendResult(outcome=NotDelivered, code="request", safe_detail="企业微信 Webhook 请求无法构造")
        client, own = self._client()
        try:
            resp = await client.post(url, content=raw, headers={"Content-Type": "application/json"})
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return SendResult(
                outcome=NotDelivered, code="dial_failed", retryable=True, safe_detail="无法连接企业微信"
            )
        except httpx.HTTPError:
            return SendResult(
                outcome=Unknown, code="transport", safe_detail="企业微信 Webhook 未返回结果，送达结果未知"
            )
        finally:
            if own:
                await client.aclose()
        return classify_wecom_webhook(resp.status_code, (resp.content or b"")[: 1 << 16])

    Push = push


def _query_escape(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def new_wecom_webhook_channel() -> wecom_webhook_channel:
    return wecom_webhook_channel()


newWeComWebhookChannel = new_wecom_webhook_channel
WeComWebhookChannel = wecom_webhook_channel

__all__ = [
    "ClassifyWeComWebhook",
    "ErrWeComWebhookURL",
    "WeComWebhookBody",
    "WeComWebhookChannel",
    "WeComWebhookKey",
    "WeComWebhookURLError",
    "classify_wecom_webhook",
    "errWeComWebhookURL",
    "newWeComWebhookChannel",
    "new_wecom_webhook_channel",
    "wecomWebhookKeyPattern",
    "wecomWebhookMarkdownLimit",
    "wecomWebhookTextLimit",
    "wecom_webhook_body",
    "wecom_webhook_channel",
    "wecom_webhook_key",
]