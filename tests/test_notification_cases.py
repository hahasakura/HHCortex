"""Notification case and channel-wiring tests."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest
from test_notification_support import (
    FakeProvider,
    delete_bot,
    delete_run,
    eventually,
    make_cli_wrapper,
    service_fixture,
    update_rows,
    update_where,
    utcnow,
)

from hhcortex import repo
from hhcortex.botinteraction.channel import Credential, OutboundMessage
from hhcortex.domain import models
from hhcortex.notification import provider as notif_provider
from hhcortex.notification import report as notif_report
from hhcortex.notification import service as notif_service


async def test_cli_provider_token_and_command(tmp_path: Path) -> None:
    auth = {"code": 0}

    async def auth_handler(request: httpx.Request) -> httpx.Response:
        if auth["code"] != 0:
            return httpx.Response(200, json={"errcode": auth["code"]})
        return httpx.Response(200, json={"errcode": 0, "token": "tok"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(auth_handler))
    try:
        binary = make_cli_wrapper(
            tmp_path,
            """\
import json, sys
text = " ".join(sys.argv)
if "sessions" in text:
    print(json.dumps({"errcode": 0, "sessions": [
        {"chat_id": "c", "chat_name": "C", "chat_type": "group"},
        {"chat_id": "", "chat_type": "single"},
        {"chat_id": "x", "chat_type": "bad"},
    ]}))
elif "send" in text:
    print(json.dumps({"errcode": 0, "success": True}))
else:
    print(json.dumps({"errcode": 0}))
""",
        )
        provider = notif_provider.CLIProvider(
            http=http, binary=str(binary), auth_url="http://auth.example"
        )
        assert await provider._token(None, "bot", "secret") == "tok"
        chats = await provider.sessions(None, "bot", "secret")
        assert len(chats) == 1
        assert chats[0].id == "c"
        assert chats[0].type == "group"
        await provider.send(None, "bot", "secret", "c", "hello")
        for content in ("", "x" * 20481):
            with pytest.raises(notif_provider.NotificationContentLengthError):
                await provider.send(None, "bot", "secret", "c", content)

        counter = tmp_path / "counter"
        retry_binary = make_cli_wrapper(
            tmp_path,
            f"""\
import json, pathlib
counter = pathlib.Path({json.dumps(str(counter))})
n = int(counter.read_text()) if counter.exists() else 0
n += 1
counter.write_text(str(n))
print(json.dumps({{"errcode": 853004}} if n == 1 else {{"errcode": 0, "success": True}}))
""",
            name="retry-cli",
        )
        provider = notif_provider.CLIProvider(
            http=http, binary=str(retry_binary), auth_url="http://auth.example"
        )
        await provider._call(None, "bot", "secret", "send")
        assert counter.read_text() == "2"
        assert auth["code"] == 0

        missing = notif_provider.CLIProvider(
            http=http,
            binary=str(tmp_path / "missing"),
            auth_url="http://auth.example",
        )
        with pytest.raises(notif_provider.NotificationError) as caught:
            await missing._call(None, "bot", "secret", "x")
        assert "未安装 wecom-cli" in str(caught.value)
    finally:
        await http.aclose()


async def test_service_send_branches() -> None:
    async with service_fixture() as (svc, provider, bot, _run):
        with pytest.raises(notif_service.NotificationError):
            await svc._secret(models.NotificationBot(id="missing"))
        await svc.send(None, bot, "chat", "hello")
        assert provider.sent == 1
        bot.enabled = False
        with pytest.raises(notif_service.NotificationError):
            await svc.send(None, bot, "chat", "hello")
        bot.enabled = True
        with pytest.raises(notif_provider.ProviderError):
            await svc.send(None, bot, "missing", "hello")


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "missing bot",
        "project mismatch",
        "missing run",
        "missing schedule",
        "missing assistant",
    ],
)
async def test_process_one_cancellation_branches(case: str) -> None:
    async with service_fixture() as (svc, _provider, bot, run):
        store = svc.store
        if case == "expired":
            await update_rows(
                store,
                "notification_deliveries",
                "status = 'pending'",
                created_at=utcnow() - dt.timedelta(hours=25),
            )
        elif case == "missing bot":
            await delete_bot(store, bot.id)
        elif case == "project mismatch":
            await update_rows(
                store,
                "notification_bots",
                "id = :id",
                id=bot.id,
                project_id="other",
            )
        elif case == "missing run":
            await delete_run(store, run.id)
        elif case == "missing schedule":
            await update_where(
                store,
                "notification_deliveries",
                "status = 'pending'",
                source_type="schedule_job",
                source_id="missing",
            )
        elif case == "missing assistant":
            await update_where(
                store,
                "notification_deliveries",
                "status = 'pending'",
                source_type="assistant_task",
                source_id="missing",
            )
        processed, err = await svc.process_one(None)
        assert err is None
        assert processed


async def test_notification_start_stops_on_context() -> None:
    async with service_fixture() as (svc, _provider, bot, _run):
        svc.interactions = None
        await svc.start(None)
        try:
            async def processed() -> bool:
                items = await svc.store.notifications.notification_deliveries(
                    bot.project_id
                )
                return len(items) > 0 and items[0].status != "pending"

            await eventually(processed, timeout=10.0)
        finally:
            await svc.stop()


async def test_process_one_stops_retrying_after_five_attempts() -> None:
    async with service_fixture() as (svc, provider, bot, _run):
        provider.err = Exception("send failed")
        await update_rows(
            svc.store,
            "notification_deliveries",
            "status = 'pending'",
            attempts=5,
        )
        processed, err = await svc.process_one(None)
        assert err is None
        assert processed
        items = await svc.store.notifications.notification_deliveries(bot.project_id)
        waiting = next(item for item in items if item.event_type == "waiting")
        assert waiting.status == "failed"


async def test_generate_report_malformed_fallback() -> None:
    svc = notif_service.Service()
    item = models.NotificationDelivery(report_request="{", source_name="LOOP")
    await notif_report.generate_report(svc, None, item)
    assert item.report_state == "fallback"
    assert item.content_source == "fallback"
    assert item.report_error != ""
    assert notif_report.report_failure_reason(TimeoutError()) == "整体汇报生成超时"


async def test_cli_provider_failures_and_buffer() -> None:
    for status in (500, 200):
        body = "{" if status == 200 else ""

        async def handler(_request: httpx.Request, status=status, body=body) -> httpx.Response:
            return httpx.Response(status, text=body)

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            provider = notif_provider.CLIProvider(
                http=http, auth_url="http://auth.example"
            )
            with pytest.raises(notif_provider.NotificationError):
                await provider._token(None, "b", "s")
        finally:
            await http.aclose()

    async def empty_token(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errcode": 0})

    http = httpx.AsyncClient(transport=httpx.MockTransport(empty_token))
    try:
        provider = notif_provider.CLIProvider(
            http=http, auth_url="http://auth.example"
        )
        with pytest.raises(notif_provider.NotificationError):
            await provider._token(None, "b", "s")
    finally:
        await http.aclose()

    assert (
        notif_provider.failure(850003).message
        != notif_provider.failure(853004).message
    )
    assert str(notif_provider.failure(1)) != ""
    buf = notif_provider._BoundedBuffer(notif_provider.MAX_RESPONSE_BYTES)
    assert buf.write(bytes((2 << 20) + 1)) is False
    assert buf.overflow is True
    assert notif_provider.CLIProvider().binary == "wecom-cli"


@pytest.mark.parametrize(
    ("name", "output", "exit_code"),
    [
        ("malformed", "not-json", 0),
        ("provider error", '{"errcode":850003}', 0),
        ("command failure", '{"errcode":0}', 1),
        ("nested error", '{"error":{"code":850003}}', 0),
    ],
    ids=lambda value: value if isinstance(value, str) else str(value),
)
async def test_cli_provider_call_output_failures(
    tmp_path: Path, name: str, output: str, exit_code: int
) -> None:
    async def auth_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errcode": 0, "token": "tok"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(auth_handler))
    try:
        binary = make_cli_wrapper(
            tmp_path,
            f"import sys\nsys.stdout.write({output!r})\nsys.exit({exit_code})\n",
            name="cli-" + name.replace(" ", "-"),
        )
        provider = notif_provider.CLIProvider(
            http=http, binary=str(binary), auth_url="http://auth.example"
        )
        with pytest.raises(notif_provider.NotificationError):
            await provider._call(None, "bot", "secret", "x")
    finally:
        await http.aclose()


def test_classify_provider_send() -> None:
    cases = [
        (None, "delivered", ""),
        (notif_provider.failure(850003), "rejected", "850003"),
        (notif_provider.NotificationContentLengthError(), "rejected", "invalid_content"),
        (Exception("企业微信未确认发送成功"), "unknown", "unconfirmed"),
    ]
    for err, outcome, code in cases:
        got = notif_service.classify_provider_send(err)
        assert got.outcome == outcome
        assert got.code == code


async def test_cli_provider_verify_uses_signed_bootstrap_only() -> None:
    state = {"code": 0, "calls": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        body = json.loads(request.content)
        assert body["bot_id"] == "bot"
        assert body["signature"] not in ("", None)
        return httpx.Response(
            200, json={"errcode": state["code"], "token": "tok"}
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        provider = notif_provider.CLIProvider(
            http=http, auth_url="http://auth.example"
        )
        await provider.verify(None, "bot", "secret")
        state["code"] = 853004
        with pytest.raises(notif_provider.ProviderError) as caught:
            await provider.verify(None, "bot", "secret")
        assert caught.value.code == 853004
        assert state["calls"] == 2
    finally:
        await http.aclose()


async def test_new_wires_wecom_channel_push_to_current_provider() -> None:
    store = await repo.open_test()
    svc = None
    try:
        svc = notif_service.Service.new(store)
        provider = FakeProvider()
        svc.provider = provider
        bot = models.NotificationBot(id="cfg", bot_id="wecom-bot")
        ch = svc.interactions.channel(bot)
        got = await ch.push(
            None,
            bot,
            Credential(secret="s"),
            OutboundMessage(chat_id="chat", text="hello"),
        )
        assert got.outcome == "delivered"
        assert provider.sent == 1
        assert provider.content == "hello"
    finally:
        if svc is not None:
            await svc.stop()
        await store.close()