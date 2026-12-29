"""Explanations for CodeBuddy API key authentication failures."""

from __future__ import annotations

import re
from typing import Any

from hhcortex.domain.user import codebuddy_uses_enterprise_endpoint

_CREDENTIAL_STATUS = re.compile(
    r"(?i)\b(?:HTTP(?:/[0-9.]+)?\s+|status(?:\s+code)?[\s:=]+)(40[13])\b"
)


def code_buddy_credential_rejection_message(credential: Any, status: int) -> str:
    environment = str(getattr(credential, "internet_environment", "") or "").strip()
    if codebuddy_uses_enterprise_endpoint(environment):
        return (
            f"CodeBuddy 企业服务拒绝了 API Key（HTTP {status}）。"
            "请核对企业版本、服务地址、密钥和模型权限，再测试连接。"
        )
    if str(getattr(credential, "base_url", "") or "").strip() != "":
        return (
            f"自定义网关拒绝了 CodeBuddy API Key（HTTP {status}）。"
            "请核对网关的 Base URL、密钥和模型权限，再测试连接。"
        )
    site = "国际站"
    if environment == "internal":
        site = "国内站"
    elif environment == "ioa":
        site = "iOA"
    if bool(getattr(credential, "sponsored", False)):
        return f"{site}拒绝平台共享 CodeBuddy API Key（HTTP {status}）。请联系管理员检查签发站点与模型权限。"
    detail = "鉴权失败"
    if status == 403:
        detail = "拒绝访问，请同时确认 Key 的模型权限"
    return (
        f"CodeBuddy API Key 在{site}{detail}（HTTP {status}）。"
        "Key 只在签发站点有效。请在个人配置核对站点和密钥，再测试连接。"
    )


CodeBuddyCredentialRejectionMessage = code_buddy_credential_rejection_message


def explain_code_buddy_credential_rejection(
    credential: Any, output: str, err: BaseException | None
) -> BaseException | None:
    status = ""
    if err is not None:
        text = str(err).lower()
        if "codebuddy" in text or "api key" in text or "model service" in text:
            match = _CREDENTIAL_STATUS.search(text)
            if match is not None:
                status = match.group(1)
    if status == "":
        text = (output or "").strip()
        code = text.split(" ", 1)[0] if text else ""
        if len(text.encode("utf-8")) < 120 and "\r" not in text and "\n" not in text and code in ("401", "403"):
            status = code
    if status == "":
        return err
    return RuntimeError(code_buddy_credential_rejection_message(credential, int(status)))


ExplainCodeBuddyCredentialRejection = explain_code_buddy_credential_rejection

__all__ = [
    "code_buddy_credential_rejection_message",
    "explain_code_buddy_credential_rejection",
]