"""WeCom webhook and bot retention helper tests."""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from hhcortex.botinteraction.channel import (
    Credential,
    Delivered,
    ErrChannelNotReady,
    NotDelivered,
    OutboundMessage,
    Rejected,
    Unknown,
)
from hhcortex.botinteraction.channel_wecom_webhook import (
    WeComWebhookURLError,
    classify_wecom_webhook,
    wecom_webhook_body,
    wecom_webhook_channel,
    wecom_webhook_key,
)
from hhcortex.botinteraction.retention import (
    retention_policy_from_env,
    retention_tick,
    run_retention,
)
from hhcortex.domain.models import BotMentions
from hhcortex.repo.bot_interactions import BotRetentionPolicy, BotRetentionResult

TEST_WEBHOOK_KEY = "example-webhook-key-0000"


def test_wecom_webhook_key_only_accepts_the_official_endpoint():
    for raw in (
        TEST_WEBHOOK_KEY,
        " https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + TEST_WEBHOOK_KEY + " ",
    ):
        assert wecom_webhook_key(raw) == TEST_WEBHOOK_KEY
    for raw in (
        "",
        "short",
        "http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + TEST_WEBHOOK_KEY,
        "https://attacker.example/cgi-bin/webhook/send?key=" + TEST_WEBHOOK_KEY,
        "https://qyapi.weixin.qq.com/cgi-bin/other?key=" + TEST_WEBHOOK_KEY,
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=bad/key&x=1",
    ):
        with pytest.raises(WeComWebhookURLError):
            wecom_webhook_key(raw)


def test_wecom_webhook_body_reminds_members():
    markdown = wecom_webhook_body(OutboundMessage(text="失败", markdown="### 失败\n**节点**"))
    assert markdown["msgtype"] == "markdown"
    assert markdown["markdown"]["content"] == "### 失败\n**节点**"

    users = wecom_webhook_body(
        OutboundMessage(
            text="失败",
            markdown="### 失败",
            mentions=BotMentions(user_ids=["zhangsan", "lisi"]),
        )
    )
    assert users["markdown"]["content"] == "### 失败\n<@zhangsan><@lisi>"

    text = wecom_webhook_body(
        OutboundMessage(
            text="失败",
            markdown="### 失败",
            mentions=BotMentions(user_ids=["zhangsan"], mobiles=["13800001111"], all=True),
        )
    )
    body = text["text"]
    assert text["msgtype"] == "text"
    assert body["content"] == "失败"
    assert ",".join(body["mentioned_list"]) == "zhangsan,@all"
    assert ",".join(body["mentioned_mobile_list"]) == "13800001111"

    long = "长" * 3000
    cut = wecom_webhook_body(
        OutboundMessage(text=long, markdown=long, mentions=BotMentions(user_ids=["zhangsan"]))
    )["markdown"]["content"]
    assert len(cut.encode("utf-8")) <= 4096
    assert cut.endswith("…\n<@zhangsan>")
    cut_text = wecom_webhook_body(OutboundMessage(text=long, mentions=BotMentions(all=True)))["text"]["content"]
    assert len(cut_text.encode("utf-8")) <= 2048
    assert cut_text.endswith("…")


def test_classify_wecom_webhook_cases():
    cases = [
        (200, '{"errcode":0,"errmsg":"ok"}', Delivered, ""),
        (200, '{"errcode":45009,"errmsg":"api freq out of limit"}', NotDelivered, "45009"),
        (200, '{"errcode":93000,"errmsg":"invalid webhook url"}', Rejected, "credential_invalid"),
        (200, '{"errcode":40008}', Rejected, "40008"),
        (200, "not json", Unknown, "unparsed"),
        (502, "", Unknown, "502"),
        (429, "", NotDelivered, "429"),
    ]
    for status, answer, outcome, code in cases:
        res = classify_wecom_webhook(status, answer)
        assert (res.outcome, res.code) == (outcome, code)
        assert TEST_WEBHOOK_KEY not in res.safe_detail


async def test_wecom_webhook_push_classifies_the_answer():
    state = {"status": 200, "answer": '{"errcode":0}'}
    got: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/cgi-bin/webhook/send"
        assert request.url.params.get("key") == TEST_WEBHOOK_KEY
        got.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(state["status"], content=state["answer"].encode("utf-8"))

    channel = wecom_webhook_channel(http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    msg = OutboundMessage(
        text="完成",
        markdown="### 完成",
        mentions=BotMentions(user_ids=["zhangsan"]),
    )
    try:
        for status, answer, outcome, code in [
            (200, '{"errcode":0,"errmsg":"ok"}', Delivered, ""),
            (200, '{"errcode":45009,"errmsg":"api freq out of limit"}', NotDelivered, "45009"),
            (200, '{"errcode":93000,"errmsg":"invalid webhook url"}', Rejected, "credential_invalid"),
            (200, '{"errcode":40008}', Rejected, "40008"),
            (200, "not json", Unknown, "unparsed"),
            (502, "", Unknown, "502"),
            (429, "", NotDelivered, "429"),
        ]:
            state["status"], state["answer"] = status, answer
            res = await channel.push(None, None, Credential(secret=TEST_WEBHOOK_KEY), msg)
            assert (res.outcome, res.code) == (outcome, code)
            assert TEST_WEBHOOK_KEY not in res.safe_detail

        assert got[0]["msgtype"] == "markdown"
        assert "<@zhangsan>" in got[0]["markdown"]["content"]
        res = await channel.push(None, None, Credential(secret="https://attacker.example/x"), msg)
        assert (res.outcome, res.code) == (Rejected, "credential_invalid")
        with pytest.raises(ErrChannelNotReady):
            await channel.connect(None, None, Credential(), None)
        assert (await channel.verify(None, None, Credential(secret=TEST_WEBHOOK_KEY))).tenant_key == ""
    finally:
        await channel.http.aclose()


def test_retention_policy_from_env(monkeypatch):
    for name in (
        "AGENTFLOW_BOT_BODY_RETENTION_DAYS",
        "AGENTFLOW_BOT_RECORD_RETENTION_DAYS",
    ):
        monkeypatch.delenv(name, raising=False)
    policy = retention_policy_from_env()
    assert policy.body == dt.timedelta(days=90)
    assert policy.record == dt.timedelta(days=180)
    assert (policy.batch, policy.batches) == (1000, 10)

    monkeypatch.setenv("AGENTFLOW_BOT_BODY_RETENTION_DAYS", "30")
    monkeypatch.setenv("AGENTFLOW_BOT_RECORD_RETENTION_DAYS", "10")
    policy = retention_policy_from_env()
    assert policy.record == dt.timedelta(days=30)

    monkeypatch.setenv("AGENTFLOW_BOT_BODY_RETENTION_DAYS", "0")
    monkeypatch.setenv("AGENTFLOW_BOT_RECORD_RETENTION_DAYS", "36501")
    policy = retention_policy_from_env()
    assert policy.body == dt.timedelta(0)
    assert policy.record == dt.timedelta(days=180)

    monkeypatch.setenv("AGENTFLOW_BOT_BODY_RETENTION_DAYS", " 7x ")
    monkeypatch.setenv("AGENTFLOW_BOT_RECORD_RETENTION_DAYS", "٣")
    policy = retention_policy_from_env()
    assert policy.body == dt.timedelta(days=90)
    assert policy.record == dt.timedelta(days=180)


class _Purge:
    def __init__(self, result: BotRetentionResult | None = None, error: Exception | None = None) -> None:
        self.result = result or BotRetentionResult()
        self.error = error
        self.calls: list[tuple] = []

    async def __call__(self, now, policy):
        self.calls.append((now, policy))
        if self.error is not None:
            raise self.error
        return self.result


async def test_run_retention_purges_database_then_native_logs():
    now = dt.datetime(2026, 1, 1)
    policy = BotRetentionPolicy(body=dt.timedelta(days=1), record=dt.timedelta(days=2), batch=5, batches=2)
    result = BotRetentionResult(interaction_bodies=2, interactions=1)
    cleanup_results = BotRetentionResult(native_mappings=3)
    cleanups: list = []

    class Assistant:
        def __init__(self) -> None:
            self.purge = _Purge(cleanup_results)
            self.recorded: list[tuple] = []

        async def purge_bot_chat_records(self, now, p):
            self.purge.calls.append((now, p))
            return self.purge.result

        async def due_bot_native_cleanups(self, before, batch):
            cleanups.append(("due", before, batch))
            return ["a", "b"]

        async def record_bot_native_cleanup(self, out, now):
            self.recorded.append((out, now))

    class Store:
        def __init__(self) -> None:
            self.bot_interactions = type("BI", (), {"purge_bot_interactions": _Purge(result)})()
            self.notifications = type("N", (), {"purge_bot_notifications": _Purge(BotRetentionResult(deliveries=1))})()
            self.assistant = Assistant()

    class Svc:
        def __init__(self) -> None:
            self.store = Store()
            self.native_logs = lambda ctx, due: due
            self.retention = policy

    svc = Svc()
    res, handled, err = await run_retention(svc, None, now, policy)
    assert err is None
    assert handled == 2
    assert res.total() == 2 + 1 + 1 + 3
    assert cleanups == [("due", now - dt.timedelta(days=1), 5)]
    assert svc.store.assistant.recorded == [("a", now), ("b", now)]

    # Body horizon disabled means no native lookup.
    cleanups.clear()
    disabled = BotRetentionPolicy(body=dt.timedelta(0), record=dt.timedelta(days=2))
    await run_retention(svc, None, now, disabled)
    assert cleanups == []

    # A failing purge returns its error with no partial-success masking.
    boom = RuntimeError("db down")
    svc.store.notifications = type("N", (), {"purge_bot_notifications": _Purge(error=boom)})()
    res, handled, err = await run_retention(svc, None, now, policy)
    assert err is boom and handled == 0


async def test_retention_tick_no_policy_is_noop():
    svc = type("Svc", (), {"retention": None})()
    await retention_tick(svc, None, dt.datetime(2026, 1, 1))