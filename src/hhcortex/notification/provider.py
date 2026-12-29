"""Notification push providers.

The WeCom CLI provider's signed
bootstrap, isolated CLI environment and response classification.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from ..domain import models

AUTH_URL = "https://qyapi.weixin.qq.com/cgi-bin/aibot/cli/get_cli_config"
CLI_TIMEOUT_SECONDS = 50.0
BOOTSTRAP_TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 2 << 20
MAX_BOOTSTRAP_BODY = 1 << 20
MAX_CONTENT_BYTES = 20480
NOTIFICATION_CONTENT_LENGTH_MESSAGE = "通知正文必须为 1 至 20480 字节"

_WECOM_CLI_ENV_WHITELIST = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


class NotificationError(Exception):
    """Notification provider failure with a user-facing message."""


class ProviderError(NotificationError):
    """WeCom API failure mapped to who has to fix it."""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(self.__str__())

    def __str__(self) -> str:
        return f"企业微信错误 {self.code}：{self.message}"

    def awaiting_authorization(self) -> bool:
        return self.code in (850002, 850003, 851009, 853004)


class NotificationContentLengthError(NotificationError):
    def __init__(self) -> None:
        super().__init__(NOTIFICATION_CONTENT_LENGTH_MESSAGE)


def failure(code: int) -> ProviderError:
    """Map a WeCom error code to what the administrator has to do about it."""
    message = "请求失败，请检查机器人授权或稍后重试"
    if code == 850002:
        message = (
            "机器人还没有被授权「消息」使用权限。请机器人创建者在企业微信"
            "「工作台 → 智能机器人 → 对应机器人 → 授权管理」里授权，部分企业需要管理员审批"
        )
    elif code == 850003:
        message = "消息使用权限已过期，请机器人创建者重新授权"
    elif code == 851009:
        message = "能力授权已提交，正在等待企业管理员审批"
    elif code == 853004:
        message = "机器人凭据或访问令牌失效，请重新验证"
    elif code == 853006:
        message = "当前企业主体未开通该能力，无法通过授权解决，请改用其他渠道或联系企业微信支持"
    err = ProviderError(code, message)
    if err.awaiting_authorization():
        err.message += "。权限恢复后，已有待授权通知请到「机器人 → 记录 → 发送记录」点击「重试」"
        err.args = (str(err),)
    return err


class Provider(Protocol):
    async def sessions(self, ctx: Any, bot_id: str, secret: str) -> list[models.BotChat]: ...

    async def send(self, ctx: Any, bot_id: str, secret: str, target: str, content: str) -> None: ...


@dataclass
class _BoundedBuffer:
    limit: int
    data: bytearray
    overflow: bool = False

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.data = bytearray()
        self.overflow = False

    def write(self, chunk: bytes) -> bool:
        if len(self.data) + len(chunk) > self.limit:
            self.overflow = True
            return False
        self.data.extend(chunk)
        return True

    def bytes(self) -> bytes:
        return bytes(self.data)


def _go_json(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return text.encode("utf-8")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def wecom_cli_env(token: str, dir_path: str) -> dict[str, str]:
    """Build the isolated wecom-cli environment.

    Only a whitelist of host variables is inherited, plus the per-call access
    token and config dir.
    """
    env: dict[str, str] = {}
    for name in _WECOM_CLI_ENV_WHITELIST:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    env["WECOM_CLI_ACCESS_TOKEN"] = token
    env["WECOM_CLI_CONFIG_DIR"] = dir_path
    return env


def wecom_result_code(raw: bytes | str) -> int:
    """Extract the WeCom error code from wecom-cli output.

    A nested error.code takes precedence over the top-level errcode.
    """
    text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else raw
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise NotificationError("企业微信 CLI 响应格式异常") from exc
    if not isinstance(parsed, dict):
        raise NotificationError("企业微信 CLI 响应格式异常")
    top_code = parsed.get("errcode", 0)
    if not _is_int(top_code):
        raise NotificationError("企业微信 CLI 响应格式异常")
    nested = parsed.get("error")
    if nested is not None:
        if not isinstance(nested, dict):
            raise NotificationError("企业微信 CLI 响应格式异常")
        code = nested.get("code", 0)
        if not _is_int(code):
            raise NotificationError("企业微信 CLI 响应格式异常")
        return code
    return top_code


def _decode_limited(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise NotificationError("企业微信鉴权响应格式异常") from exc


class CLIProvider:
    """Service discovery and message encoding inside the official WeCom CLI."""

    def __init__(
        self,
        http: httpx.AsyncClient | None = None,
        binary: str = "wecom-cli",
        auth_url: str = AUTH_URL,
    ) -> None:
        self.http = http
        self.binary = binary
        self.auth_url = auth_url

    def _client(self) -> httpx.AsyncClient:
        if self.http is not None:
            return self.http
        return httpx.AsyncClient(timeout=BOOTSTRAP_TIMEOUT_SECONDS, follow_redirects=False)

    async def _token(self, ctx: Any, bot_id: str, secret: str) -> str:
        del ctx
        nonce = "cli_" + secrets.token_hex(12)
        timestamp = int(time.time())
        digest = hashlib.sha256(f"{secret}{bot_id}{timestamp}{nonce}".encode()).hexdigest()
        body = _go_json(
            {
                "bot_id": bot_id,
                "time": timestamp,
                "nonce": nonce,
                "signature": digest,
                "bind_source": 1,
            }
        )
        client = self._client()
        owns_client = self.http is None
        try:
            try:
                response = await client.post(
                    self.auth_url,
                    content=body,
                    headers={"Content-Type": "application/json"},
                    timeout=BOOTSTRAP_TIMEOUT_SECONDS,
                    follow_redirects=False,
                )
            except (httpx.HTTPError, OSError, TimeoutError) as exc:
                raise NotificationError("企业微信鉴权网络请求失败") from exc
            if response.status_code != 200:
                raise NotificationError("企业微信鉴权服务暂不可用")
            parsed = _decode_limited(response.content[:MAX_BOOTSTRAP_BODY])
        finally:
            if owns_client:
                await client.aclose()
        if not isinstance(parsed, dict):
            raise NotificationError("企业微信鉴权响应格式异常")
        code = parsed.get("errcode", 0)
        if not _is_int(code):
            raise NotificationError("企业微信鉴权响应格式异常")
        token = parsed.get("token", "")
        if not isinstance(token, str):
            raise NotificationError("企业微信鉴权响应格式异常")
        if code != 0:
            raise failure(code)
        if token == "":
            raise NotificationError("企业微信鉴权未返回令牌")
        return token

    async def _call(self, ctx: Any, bot_id: str, secret: str, *args: str) -> bytes:
        del ctx
        try:
            dir_path = tempfile.mkdtemp(prefix="agentflow-wecom-")
        except OSError as exc:
            raise NotificationError("通知临时目录不可用") from exc
        try:
            for attempt in range(2):
                try:
                    async with asyncio.timeout(CLI_TIMEOUT_SECONDS):
                        token = await self._token(None, bot_id, secret)
                        env = wecom_cli_env(token, dir_path)
                        out = _BoundedBuffer(MAX_RESPONSE_BYTES)
                        try:
                            process = await asyncio.create_subprocess_exec(
                                self.binary,
                                *args,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.DEVNULL,
                                env=env,
                            )
                        except FileNotFoundError as exc:
                            raise NotificationError(
                                "通知服务未安装 wecom-cli。请升级平台镜像或联系管理员安装。"
                            ) from exc
                        except OSError:
                            process = None
                        if process is None:
                            return_code = 1
                        else:
                            assert process.stdout is not None
                            while True:
                                chunk = await process.stdout.read(65536)
                                if not chunk:
                                    break
                                out.write(chunk)
                            return_code = await process.wait()
                except TimeoutError as exc:
                    raise NotificationError("企业微信通知请求超时") from exc
                code = wecom_result_code(out.bytes())
                if code == 853004 and attempt == 0:
                    continue
                if code != 0:
                    raise failure(code)
                if return_code != 0:
                    raise NotificationError("企业微信 CLI 调用失败")
                return out.bytes()
        finally:
            shutil.rmtree(dir_path, ignore_errors=True)
        raise failure(853004)

    async def sessions(self, ctx: Any, bot_id: str, secret: str) -> list[models.BotChat]:
        raw = await self._call(ctx, bot_id, secret, "message", "aibot", "sessions", "list")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise NotificationError("企业微信会话列表格式异常") from exc
        if not isinstance(parsed, dict):
            raise NotificationError("企业微信会话列表格式异常")
        entries = parsed.get("sessions", [])
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            raise NotificationError("企业微信会话列表格式异常")
        chats: list[models.BotChat] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise NotificationError("企业微信会话列表格式异常")
            chat_id = entry.get("chat_id", "")
            chat_name = entry.get("chat_name", "")
            chat_type = entry.get("chat_type", "")
            last = entry.get("last_msg_time", "")
            if not all(isinstance(v, str) for v in (chat_id, chat_name, chat_type, last)):
                raise NotificationError("企业微信会话列表格式异常")
            if chat_id != "" and chat_type in ("single", "group"):
                chats.append(
                    models.BotChat(
                        id=chat_id,
                        name=chat_name,
                        type=chat_type,
                        last_message_time=last,
                    )
                )
        return chats

    async def verify(self, ctx: Any, bot_id: str, secret: str) -> None:
        """Check a Bot ID and secret through the signed bootstrap API only."""
        await self._token(ctx, bot_id, secret)

    async def send(self, ctx: Any, bot_id: str, secret: str, target: str, content: str) -> None:
        encoded = content.encode("utf-8")
        if len(encoded) == 0 or len(encoded) > MAX_CONTENT_BYTES:
            raise NotificationContentLengthError()
        body = _go_json(
            {"chat_id": target, "msg_type": "markdown", "markdown": {"content": content}}
        )
        raw = await self._call(
            ctx, bot_id, secret, "message", "aibot", "send", "--json", body.decode("utf-8")
        )
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise NotificationError("企业微信未确认发送成功") from exc
        if not isinstance(parsed, dict):
            raise NotificationError("企业微信未确认发送成功")
        success = parsed.get("success", False)
        if not isinstance(success, bool) or not success:
            raise NotificationError("企业微信未确认发送成功")


def wecomCLIEnv(token: str, dir_path: str) -> dict[str, str]:
    return wecom_cli_env(token, dir_path)


def wecomResultCode(raw: bytes | str) -> int:
    return wecom_result_code(raw)


__all__ = [
    "AUTH_URL",
    "CLIProvider",
    "NotificationContentLengthError",
    "NotificationError",
    "Provider",
    "ProviderError",
    "failure",
    "wecom_cli_env",
    "wecom_result_code",
]