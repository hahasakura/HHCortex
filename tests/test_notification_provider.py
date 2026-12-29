"""Notification provider and WeCom authorization tests."""

from __future__ import annotations

import hashlib
import json
import stat
import sys
from pathlib import Path

import httpx
import pytest

from hhcortex.notification import provider as notif_provider


def _make_cli_wrapper(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "cli.py"
    script.write_text(body, encoding="utf-8")
    if sys.platform == "win32":
        wrapper = tmp_path / "cli.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "cli"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


async def test_cli_provider_signed_bootstrap_and_isolated_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    seen: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload = json.loads(request.content)
        digest = hashlib.sha256(
            ("secret" + payload["bot_id"] + str(payload["time"]) + payload["nonce"]).encode()
        ).hexdigest()
        seen["valid"] = (
            payload["bot_id"] == "bot"
            and payload["signature"] == digest
            and payload["bind_source"] == 1
        )
        return httpx.Response(200, json={"errcode": 0, "token": "test-token"})

    script_body = """\
import json, os, sys
assert os.environ.get("WECOM_CLI_ACCESS_TOKEN") == "test-token", os.environ
assert "WECOM_CLI_BASE_URL" not in os.environ, os.environ
assert os.path.isdir(os.environ["WECOM_CLI_CONFIG_DIR"]), os.environ
payload = json.dumps({
    "sessions": [{
        "chat_id": "opaque",
        "chat_name": "研发群",
        "chat_type": "group",
        "last_msg_time": "2026-10-09 10:00:00",
    }],
    "extra_identity_context": "untrusted ignored",
}, ensure_ascii=False)
sys.stdout.buffer.write(payload.encode("utf-8"))
"""
    wrapper = _make_cli_wrapper(tmp_path, script_body)
    monkeypatch.setenv("WECOM_CLI_BASE_URL", "https://untrusted.example")
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        provider = notif_provider.CLIProvider(http=http, binary=str(wrapper))
        chats = await provider.sessions(None, "bot", "secret")
    finally:
        await http.aclose()
    assert seen.get("valid") is True
    assert len(chats) == 1
    assert chats[0].type == "group"
    assert chats[0].name == "研发群"
    assert calls == 1


async def test_provider_error_does_not_expose_server_response() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"errcode": 850003, "errmsg": "secret-value", "token": "hidden-token"}
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        provider = notif_provider.CLIProvider(http=http)
        with pytest.raises(notif_provider.NotificationError) as caught:
            await provider.sessions(None, "bot", "secret")
    finally:
        await http.aclose()
    text = str(caught.value)
    assert "secret-value" not in text
    assert "hidden-token" not in text


def test_wecom_cli_env_whitelists_host_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:8080")
    monkeypatch.setenv("AGENTFLOW_SECRET_SHOULD_NOT_LEAK", "secret")
    env = notif_provider.wecom_cli_env("tok", "/tmp/cfg")
    assert env["PATH"] == "/usr/bin"
    assert env["HTTPS_PROXY"] == "http://proxy:8080"
    assert env["WECOM_CLI_ACCESS_TOKEN"] == "tok"
    assert env["WECOM_CLI_CONFIG_DIR"] == "/tmp/cfg"
    assert "AGENTFLOW_SECRET_SHOULD_NOT_LEAK" not in env
    keys = list(env.keys())
    assert keys[-2:] == ["WECOM_CLI_ACCESS_TOKEN", "WECOM_CLI_CONFIG_DIR"]


@pytest.mark.parametrize(
    ("raw", "code", "want_err"),
    [
        ('{"errcode":0,"success":true}', 0, False),
        ('{"errcode":850003}', 850003, False),
        ('{"errcode":1,"error":{"code":853004}}', 853004, False),
        ('{"errcode":7,"error":{"code":0}}', 0, False),
        ("not json", 0, True),
        ("", 0, True),
    ],
    ids=[
        "success",
        "topLevelErrcode",
        "nestedErrorWins",
        "nestedZeroOverridesTopLevel",
        "malformed",
        "empty",
    ],
)
def test_wecom_result_code(raw: str, code: int, want_err: bool) -> None:
    if want_err:
        with pytest.raises(notif_provider.NotificationError) as caught:
            notif_provider.wecom_result_code(raw.encode("utf-8"))
        assert str(caught.value) == "企业微信 CLI 响应格式异常"
        return
    assert notif_provider.wecom_result_code(raw.encode("utf-8")) == code


def test_wecom_authorization_failures_are_actionable() -> None:
    wants = {
        850002: "授权管理",
        850003: "重新授权",
        851009: "审批",
        853004: "重新验证",
    }
    for code, want in wants.items():
        err = notif_provider.failure(code)
        assert want in err.message, code
        assert err.awaiting_authorization(), code
        assert "权限恢复后" in err.message, code
        assert "发送记录」点击「重试" in err.message, code
    blocked = notif_provider.failure(853006)
    assert not blocked.awaiting_authorization()
    assert "未开通" in blocked.message
    other = notif_provider.failure(1)
    assert not other.awaiting_authorization()
    assert other.message != ""
    assert str(other) == f"企业微信错误 1：{other.message}"


async def test_provider_content_length_is_rejected_before_cli(tmp_path: Path) -> None:
    wrapper = _make_cli_wrapper(tmp_path, "import sys\nsys.exit(9)\n")
    provider = notif_provider.CLIProvider(binary=str(wrapper))
    with pytest.raises(notif_provider.NotificationContentLengthError) as caught:
        await provider.send(None, "bot", "secret", "chat", "")
    assert str(caught.value) == "通知正文必须为 1 至 20480 字节"
    with pytest.raises(notif_provider.NotificationContentLengthError):
        await provider.send(None, "bot", "secret", "chat", "x" * 20481)