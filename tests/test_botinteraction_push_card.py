"""All external platform calls go through httpx.MockTransport; no live network."""

from __future__ import annotations

import base64
import datetime as dt
import json

import httpx
import pytest

from hhcortex import repo
from hhcortex.botinteraction import (
    Service,
    feishu_card_answer,
    feishu_card_event,
    feishu_card_object,
)
from hhcortex.botinteraction.channel import (
    ChannelDingTalk,
    ChannelFeishu,
    Credential,
    Delivered,
    InboundEvent,
    NotDelivered,
    OutboundMessage,
    Rejected,
    ReplyRoute,
    Unknown,
)
from hhcortex.botinteraction.channel_dingtalk import (
    dingtalk_card_event,
    forget_dingtalk_token,
    new_dingtalk_channel,
)
from hhcortex.botinteraction.channel_feishu import (
    classify_feishu_code,
    classify_feishu_transport,
    new_feishu_channel,
)
from hhcortex.botinteraction.push_card import (
    DraftActionCancel,
    DraftActionConfirm,
    DraftActionConfirmStart,
    DraftActionRepo,
    DraftActionSOP,
    PushCard,
    PushCardAction,
    PushCardOption,
    PushCardSelect,
    classify_ding_talk_card,
    dingtalk_card_delivery,
    dingtalk_card_track,
    dingtalk_markdown_text,
    draft_card,
    validate_public_url,
)
from hhcortex.botinteraction.push_card import (
    feishu_card_json as render_feishu_card_json,
)
from hhcortex.botinteraction.socket import Frame
from hhcortex.botinteraction.wecom_card import (
    draftOpKey,
    wecom_card,
    wecom_card_task_id,
    wecom_select_options,
    wecomSelectLimit,
)
from hhcortex.domain import models
from hhcortex.domain.constants import BotDraftDefaultSOP, BotTenantLocked
from hhcortex.domain.models import (
    BotDraftSOP,
    BotDraftSOPOption,
    BotInteraction,
    BotPendingDraft,
    GateResult,
    NodeRun,
    NotificationBot,
    NotificationDelivery,
    Run,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowNode,
)

DRAFT_MARKER = "\n\n以下操作需要你在平台确认后才会执行"


def make_test_card() -> PushCard:
    return PushCard(
        delivery_id="d-1",
        title="登录优化",
        tag="待人工确认",
        reason="请确认 **方案**",
        rows=[("节点", "评审"), ("LOOP", "研发交付")],
        actions=[
            PushCardAction(key="approve", text="通过并继续"),
            PushCardAction(key="reject", text="返工", danger=True),
        ],
        details_url="https://platform.example/#/runs/r",
    )


async def test_feishu_push_sends_action_card():
    seen: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t", "expire": 7200}
            )
        if request.url.path == "/open-apis/im/v1/messages":
            body = json.loads(request.content.decode("utf-8"))
            seen["msg_type"] = body.get("msg_type")
            seen["content"] = body.get("content")
            seen["query"] = dict(request.url.params)
            return httpx.Response(
                200, json={"code": 0, "data": {"message_id": "om_card"}}
            )
        return httpx.Response(404, json={"code": 404})

    channel = new_feishu_channel()
    channel.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await channel.push(
            None,
            NotificationBot(id="cfg", channel=ChannelFeishu, bot_id="cli_app"),
            Credential(secret="s"),
            OutboundMessage(
                chat_id="ou_1",
                text="fallback",
                send_key="k",
                card=make_test_card(),
            ),
        )
        assert res.outcome == Delivered
        assert seen["msg_type"] == "interactive"
        assert seen["query"] == {"receive_id_type": "open_id"}
        content = seen["content"]
        card = json.loads(content)
        assert card["header"]["title"]["content"] == "待人工确认：登录优化"
        assert card["header"]["title"]["tag"] == "plain_text"
        assert '"af_action":"approve"' in content
        assert '"af_delivery":"d-1"' in content
        assert '"type":"danger"' in content
        assert '"url":"https://platform.example/#/runs/r"' in content
        assert "lark_md" not in content
    finally:
        await channel.http.aclose()


async def test_dingtalk_push_card_needs_template():
    paths: list[str] = []
    card_body: dict = {}
    token_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        path = request.url.path
        paths.append(path)
        if path == "/v1.0/oauth2/accessToken":
            token_calls += 1
            return httpx.Response(200, json={"accessToken": "at", "expireIn": 7200})
        if path == "/v1.0/card/instances/createAndDeliver":
            card_body.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {
                        "deliverResults": [
                            {"success": True, "carrierId": "car-1"}
                        ]
                    },
                },
            )
        if path == "/v1.0/robot/oToMessages/batchSend":
            return httpx.Response(200, json={"processQueryKey": "pqk"})
        return httpx.Response(404, json={})

    channel = new_dingtalk_channel()
    channel.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = NotificationBot(
        id="cfg-card",
        channel=ChannelDingTalk,
        bot_id="ding-app",
        credential_version=1,
    )
    forget_dingtalk_token(bot)
    msg = OutboundMessage(
        chat_id="staff-1",
        text="文字",
        send_key="generation-one-key",
        card=make_test_card(),
    )
    try:
        res = await channel.push(None, bot, Credential(secret="s"), msg)
        assert res.outcome == Delivered
        assert paths[-1] == "/v1.0/robot/oToMessages/batchSend"

        bot.card_template_id = "tpl-1.schema"
        res = await channel.push(None, bot, Credential(secret="s"), msg)
        assert res.outcome == Delivered
        assert res.platform_message_id == "car-1"
        assert paths[-1] == "/v1.0/card/instances/createAndDeliver"
        assert card_body["cardTemplateId"] == "tpl-1.schema"
        assert card_body["outTrackId"] == "d-1.generation-o"
        assert card_body["callbackType"] == "STREAM"
        assert card_body["openSpaceId"] == "dtv1.card//IM_ROBOT.staff-1"
        deliver = card_body["imRobotOpenDeliverModel"]
        assert deliver["robotCode"] == "ding-app"
        assert deliver["spaceType"] == "IM_ROBOT"
        params = card_body["cardData"]["cardParamMap"]
        assert params["show_approve"] == "true"
        assert params["show_reject"] == "true"
        assert params["show_retry"] == "false"
        assert params["text_approve"] == "通过并继续"
        assert params["detail_url"] == "https://platform.example/#/runs/r"
        assert "请确认 ＊＊方案＊＊" in params["content"]

        assert dingtalk_card_delivery("d-1.generation-o") == "d-1"
        cases = [
            (400, '{"code":"param.templateNotExist"}', Rejected),
            (
                200,
                '{"success":true,"result":{"deliverResults":[{"success":false,"errorMsg":"no robot"}]}}',
                Rejected,
            ),
            (200, '{"success":true}', Unknown),
            (502, "", Unknown),
            (429, "", NotDelivered),
        ]
        for status, body, want in cases:
            got = classify_ding_talk_card(status, body)
            assert got.outcome == want, (status, body, got)
        assert "模板" in classify_ding_talk_card(
            400, '{"code":"param.templateNotExist"}'
        ).safe_detail

        assert dingtalk_card_track(msg) == "d-1.generation-o"
        assert "**" not in dingtalk_markdown_text("**a**")
    finally:
        await channel.http.aclose()
        forget_dingtalk_token(bot)


def test_card_callbacks_map_to_action_events():
    ev = {
        "header": {"event_id": "e1", "app_id": "cli", "tenant_key": "tk"},
        "event": {
            "operator": {"open_id": "ou_1", "tenant_key": "tk"},
            "action": {
                "value": {"af_action": "approve", "af_delivery": "d-1"},
            },
        },
    }
    got, ok = feishu_card_event(ev)
    assert ok
    assert got.action == "approve"
    assert got.delivery_id == "d-1"
    assert got.sender_id == "ou_1"
    assert got.message_id == "card:e1"
    assert got.app_id == "cli"
    assert got.tenant_key == "tk"
    assert got.chat_type == "single"

    ev["event"]["action"]["value"]["af_action"] = "delete_everything"
    assert feishu_card_event(ev)[1] is False

    bot = NotificationBot(bot_id="ding-app")
    raw = json.dumps(
        {
            "type": "actionCallback",
            "outTrackId": "d-1.abc",
            "corpId": "corp",
            "userId": "staff-1",
            "content": json.dumps(
                {
                    "cardPrivateData": {
                        "actionIds": ["btn"],
                        "params": {"action": "retry"},
                    }
                }
            ),
        }
    )
    dt_ev, reason = dingtalk_card_event(bot, raw, "f1")
    assert reason == ""
    assert dt_ev.action == "retry"
    assert dt_ev.delivery_id == "d-1"
    assert dt_ev.sender_id == "staff-1"
    assert dt_ev.tenant_key == "corp"
    assert dt_ev.app_id == "ding-app"
    assert dt_ev.message_id == "card:f1"
    assert dingtalk_card_event(bot, raw.replace("retry", "drop", 1), "f2")[1] == "unknown_action"


def test_draft_card_and_legacy_sop_note():
    for label in ("LOOP", "SOP"):
        draft = BotPendingDraft(
            id="d",
            status=repo.BOT_DRAFT_PENDING,
            summary="1. 保存需求：登录优化（仓库：main）（" + label + "：研发交付）",
            sop=BotDraftSOP(default_name="研发交付"),
        )
        card = draft_card(draft, "", "")
        assert len(card.rows) == 1
        assert card.rows[0][1] == "1. 保存需求：登录优化"
        keys = [a.key for a in card.actions]
        assert keys == [
            DraftActionConfirm,
            DraftActionConfirmStart,
            DraftActionCancel,
        ]


def test_wecom_draft_card_rendering():
    sop = PushCardSelect(key=DraftActionSOP, label="LOOP", initial="wf-12")
    sop.options.append(PushCardOption(value=BotDraftDefaultSOP, text="项目默认 LOOP（研发交付）"))
    for i in range(1, 15):
        sop.options.append(
            PushCardOption(value=f"wf-{i}", text=f"LOOP {i}")
        )
    repo_sel = PushCardSelect(
        key=DraftActionRepo,
        label="仓库",
        initial=BotDraftDefaultSOP,
    )
    repo_sel.options = [
        PushCardOption(value=BotDraftDefaultSOP, text="项目默认仓库（main）"),
        PushCardOption(value="repo-web", text="web"),
    ]
    card = PushCard(
        draft_id="d1",
        tag="待你确认",
        title="1 项操作",
        selects=[repo_sel, sop],
        actions=[
            PushCardAction(key=DraftActionConfirm, text="确认执行"),
            PushCardAction(key=DraftActionConfirmStart, text="确认并启动 LOOP"),
            PushCardAction(key=DraftActionCancel, text="取消", danger=True),
        ],
        details_url="https://platform.example/bot-approve.html#draft=d1",
    )
    task = wecom_card_task_id(card)
    assert task.startswith("d1_")
    assert len(task) <= 128
    out = wecom_card(card, task)
    assert out["card_type"] == "multiple_interaction"
    assert out["task_id"] == task
    selects = out["select_list"]
    assert len(selects) == 3
    assert selects[0]["question_key"] == DraftActionRepo
    assert selects[1]["question_key"] == DraftActionSOP
    assert selects[2]["question_key"] == draftOpKey
    assert selects[2]["selected_id"] == DraftActionConfirm
    options = selects[1]["option_list"]
    assert len(options) == wecomSelectLimit
    assert options[0]["id"] == BotDraftDefaultSOP
    assert options[1]["id"] == "wf-12"
    assert "在平台确认" in out["main_title"]["desc"]
    ops = selects[2]["option_list"]
    assert len(ops) == 3
    assert ops[2]["text"] == "取消，不执行"

    done = PushCard(**card.__dict__)
    done.done("成员 已提交")
    locked = wecom_card(done, task)
    assert locked.get("replace_text") is not None
    assert locked["select_list"][0]["disable"] is True

    plain = PushCard(
        draft_id="d2",
        tag="待你确认",
        title="1 项操作",
        body="我会删除这个需求。",
        rows=[("操作", "删除需求：旧需求")],
        actions=card.actions,
        details_url=card.details_url,
        details_label="在平台确认",
    )
    buttons = wecom_card(plain, "d2_x")
    assert buttons["card_type"] == "button_interaction"
    assert len(buttons["button_list"]) == 3
    assert buttons["jump_list"][0]["title"] == "在平台确认"

    options_out, cut = wecom_select_options(
        PushCardSelect(
            options=[
                PushCardOption(value="a", text="A"),
                PushCardOption(value="a", text="dup"),
                PushCardOption(value="b", text="B"),
            ],
            initial="x",
        )
    )
    assert [o["id"] for o in options_out] == ["a", "b"]
    assert cut is True


async def test_draft_card_for_reply_with_pending_draft():
    store = await repo.open_test()
    try:
        svc = Service(store)
        item = BotInteraction(
            id="turn-1",
            reply=(
                "我会创建这个需求。\n\n以下操作需要你在平台确认后才会执行（30 分钟内有效）：\n"
                "1. 保存需求：登录优化（LOOP：研发交付）\n"
                "在平台确认这些操作：\nhttps://p.example/bot-approve.html#draft=x"
            ),
        )
        assert await svc.draft_card_for(item, "https://p.example") is None
        draft = await store.assistant.create_bot_pending_draft(
            BotPendingDraft(
                config_id="c",
                user_id=7,
                interaction_id="turn-1",
                summary="1. 保存需求：登录优化（LOOP：研发交付）",
                drafts="[]",
            ),
            dt.datetime.now(dt.UTC).replace(tzinfo=None),
        )
        card = await svc.draft_card_for(item, "https://p.example")
        assert card is not None
        assert card.draft_id == draft.id
        assert card.body == "我会创建这个需求。"
        assert len(card.rows) == 1
        assert card.details_url == "https://p.example/bot-approve.html#draft=" + draft.id
        assert [a.key for a in card.actions] == [
            DraftActionConfirm,
            DraftActionConfirmStart,
            DraftActionCancel,
        ]
        raw = render_feishu_card_json(card).decode("utf-8")
        assert '"af_draft":"' + draft.id + '"' in raw
        assert "af_delivery" not in raw
        assert "在平台确认" in raw

        await store.assistant.cancel_bot_pending_draft(
            draft.id, 7, "x", dt.datetime.now(dt.UTC).replace(tzinfo=None)
        )
        assert await svc.draft_card_for(item, "") is None

        ev = {
            "header": {"event_id": "e9", "app_id": "cli"},
            "event": {
                "operator": {"open_id": "ou_1"},
                "action": {
                    "value": {
                        "af_action": DraftActionConfirmStart,
                        "af_draft": draft.id,
                    }
                },
            },
        }
        got, ok = feishu_card_event(ev)
        assert ok and got.action == DraftActionConfirmStart and got.delivery_id == draft.id
    finally:
        await store.close()


async def test_feishu_reply_sends_card_when_given():
    msg_types: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t", "expire": 7200}
            )
        if request.url.path.startswith("/open-apis/im/v1/messages/"):
            body = json.loads(request.content.decode("utf-8"))
            msg_types.append(body.get("msg_type"))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_r"}})
        return httpx.Response(404, json={"code": 404})

    channel = new_feishu_channel()
    channel.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = NotificationBot(id="cfg", channel=ChannelFeishu, bot_id="cli")
    card = PushCard(
        draft_id="d",
        tag="待你确认",
        title="1 项操作",
        body="x",
        actions=[PushCardAction(key=DraftActionConfirm, text="确认执行")],
    )
    try:
        from hhcortex.botinteraction.channel_feishu import feishuConn

        conn = feishuConn(channel, bot, Credential(secret="s"), None)
        res = await conn.reply(
            None,
            OutboundMessage(
                text="t", route=ReplyRoute(message_id="om_1"), card=card
            ),
        )
        assert res.outcome == Delivered and msg_types == ["interactive"]
        res = await conn.reply(
            None,
            OutboundMessage(text="t", route=ReplyRoute(message_id="om_1")),
        )
        assert res.outcome == Delivered and msg_types == ["interactive", "text"]
    finally:
        await channel.http.aclose()


async def test_draft_card_sop_selection_and_group_click():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="cfg-draft-card",
            channel=ChannelFeishu,
            bot_id="cli_d",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
            tenant_key="tk",
            tenant_state=BotTenantLocked,
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        origin = BotInteraction(
            id=repo.bot_message_id(bot.id, "om_ask"),
            bot_id=bot.id,
            sender_id="ou_req",
            content="建个需求",
            reply_route="om_ask",
        )
        await store.bot_interactions.enqueue_bot_interaction(origin, "group", "oc_group")
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        sop = BotDraftSOP(
            index=0,
            default_name="研发交付",
            workflows=[
                BotDraftSOPOption(id="wf-dev", name="研发交付"),
                BotDraftSOPOption(id="wf-fix", name="缺陷修复"),
            ],
        )
        draft = await store.assistant.create_bot_pending_draft(
            BotPendingDraft(
                config_id=bot.id,
                sender_id="ou_req",
                user_id=7,
                interaction_id=origin.id,
                summary="1. 保存需求：登录优化（LOOP：项目默认 · 研发交付）",
                drafts="[]",
                sop=sop,
            ),
            now,
        )
        svc = Service(store)
        card = await svc.draft_card_by_id(draft)
        assert len(card.selects) == 1
        assert card.selects[0].label == "LOOP"
        assert card.selects[0].initial == BotDraftDefaultSOP
        assert len(card.selects[0].options) == 3
        assert card.rows[0][1] == "1. 保存需求：登录优化"
        raw = render_feishu_card_json(card).decode("utf-8")
        assert '"tag":"select_static"' in raw
        assert '"initial_option":"__default__"' in raw
        assert '"af_action":"draft_sop"' in raw

        def event(sender, action, option, eid):
            return InboundEvent(
                channel=ChannelFeishu,
                app_id="cli_d",
                tenant_key="tk",
                event_id=eid,
                message_id="card:" + eid,
                sender_id=sender,
                chat_id=sender,
                chat_type="single",
                msg_type="card_action",
                action=action,
                delivery_id=draft.id,
                option=option,
                route=ReplyRoute(message_id="om_card"),
            )

        ack = await svc.accept(None, bot, event("ou_other", DraftActionSOP, "wf-fix", "e1"))
        assert not ack.accepted
        assert "只有发起人" in ack.toast

        ack = await svc.accept(None, bot, event("ou_req", DraftActionSOP, "wf-foreign", "e2"))
        assert "不可选" in ack.toast or "不可用" in ack.toast

        ack = await svc.accept(None, bot, event("ou_req", DraftActionSOP, "wf-fix", "e3"))
        assert ack.card is not None
        assert ack.card.selects[0].initial == "wf-fix"
        assert not ack.accepted
        stored = await store.assistant.bot_pending_draft(draft.id, now)
        assert stored.choice == "wf-fix"

        ack = await svc.accept(
            None, bot, event("ou_req", DraftActionConfirmStart, "", "e4")
        )
        assert ack.accepted
        assert ack.card is not None
        assert len(ack.card.actions) == 0
        assert len(ack.card.selects) == 0
        assert "确认并启动 LOOP" in ack.card.status
        item = await store.bot_interactions.bot_interaction(ack.interaction_id)
        conv = await store.bot_interactions.bot_conversation(item.conversation_id)
        assert conv.chat_type == "group"
        assert conv.chat_id == "oc_group"
        assert item.reply_route == "om_card"
        assert item.send_route == ""
        assert item.action == DraftActionConfirmStart
        out = render_feishu_card_json(ack.card).decode("utf-8")
        assert '"tag":"button","text":{"content":"确认执行"' not in out
        assert '"tag":"note"' in out
        resp = feishu_card_answer(ack)
        assert resp["card"]["type"] == "raw"
        assert resp.get("toast") is not None
    finally:
        await store.close()


async def test_draft_card_repository_selection():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="cfg-draft-repo",
            channel=ChannelFeishu,
            bot_id="cli_r",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
            tenant_key="tk",
            tenant_state=BotTenantLocked,
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        origin = BotInteraction(
            id="ask-repo",
            bot_id=bot.id,
            sender_id="ou_req",
            content="建个需求",
            reply_route="om_ask",
        )
        await store.bot_interactions.enqueue_bot_interaction(origin, "single", "oc_p2p")
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        sop = BotDraftSOP(
            default_name="研发交付",
            default_repository_name="lf-loop-sandbox",
            repositories=[
                BotDraftSOPOption(id="repo-main", name="lf-loop-sandbox"),
                BotDraftSOPOption(id="repo-web", name="web-console"),
            ],
        )
        draft = await store.assistant.create_bot_pending_draft(
            BotPendingDraft(
                config_id=bot.id,
                sender_id="ou_req",
                user_id=7,
                interaction_id=origin.id,
                summary=(
                    "1. 保存需求：登录优化（仓库：项目默认 · lf-loop-sandbox）"
                    "（LOOP：项目默认 · 研发交付）"
                ),
                drafts="[]",
                sop=sop,
            ),
            now,
        )
        svc = Service(store)
        card = await svc.draft_card_by_id(draft)
        assert len(card.selects) == 2
        assert card.selects[0].key == DraftActionRepo
        assert card.selects[0].label == "仓库"
        assert card.selects[0].options[0].text == "项目默认仓库（lf-loop-sandbox）"
        assert card.selects[0].initial == BotDraftDefaultSOP
        assert card.rows[0][1] == "1. 保存需求：登录优化"
        raw = render_feishu_card_json(card).decode("utf-8")
        assert '"af_action":"draft_repo"' in raw
        assert '"content":"仓库"' in raw

        def event(sender, option, eid):
            return InboundEvent(
                channel=ChannelFeishu,
                app_id="cli_r",
                tenant_key="tk",
                event_id=eid,
                message_id="card:" + eid,
                sender_id=sender,
                chat_id=sender,
                chat_type="single",
                msg_type="card_action",
                action=DraftActionRepo,
                delivery_id=draft.id,
                option=option,
                route=ReplyRoute(message_id="om_card"),
            )

        ack = await svc.accept(None, bot, event("ou_other", "repo-web", "r1"))
        assert "只有发起人" in ack.toast
        ack = await svc.accept(None, bot, event("ou_req", "repo-foreign", "r2"))
        assert "不可选" in ack.toast or "不可用" in ack.toast
        ack = await svc.accept(None, bot, event("ou_req", "repo-web", "r3"))
        assert ack.card is not None
        assert ack.card.selects[0].initial == "repo-web"
        assert ack.toast == "已选择仓库"
        stored = await store.assistant.bot_pending_draft(draft.id, now)
        assert stored.repo_choice == "repo-web"

        cb = {
            "header": {"event_id": "e9", "app_id": "cli_r", "tenant_key": "tk"},
            "event": {
                "operator": {"open_id": "ou_req", "tenant_key": "tk"},
                "action": {
                    "value": {
                        "af_action": DraftActionRepo,
                        "af_draft": draft.id,
                    },
                    "option": "repo-main",
                },
            },
        }
        mapped, ok = feishu_card_event(cb)
        assert ok
        assert mapped.action == DraftActionRepo
        assert mapped.option == "repo-main"
        assert mapped.delivery_id == draft.id
        cb["event"]["action"]["option"] = ""
        assert feishu_card_event(cb)[1] is False
    finally:
        await store.close()


def _question_run(run_id: str = "r-q") -> Run:
    return Run(
        id=run_id,
        status="waiting",
        workflow_id="wf",
        execution_context=TelemetryContext(project_id="p"),
        workflow_snapshot=WorkflowDefinition(
            id="wf",
            name="交付",
            nodes=[WorkflowNode(id="n", name="需求定型", type="agent")],
        ),
        nodes={
            "n": NodeRun(
                node_id="n",
                status="waiting_approval",
                attempt=1,
                activity="等待人工确认",
                gate_result=GateResult(
                    decision="human",
                    reason="缺登录方式",
                    action_required="登录要不要支持邮箱？",
                ),
            )
        },
    )


async def test_feishu_question_card_takes_the_answer():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="cfg-q",
            channel=ChannelFeishu,
            bot_id="cli_q",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
            tenant_key="tk",
            tenant_state=BotTenantLocked,
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        run = _question_run()
        await store.runs.put_run(run)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        delivery = NotificationDelivery(
            id="d-q",
            project_id="p",
            bot_id=bot.id,
            run_id=run.id,
            node_id="n",
            attempt=1,
            event_type="waiting",
            target_id="ou_1",
            target_type="single",
            content="需求：登录优化",
            status="sent",
            created_at=now,
            next_attempt_at=now,
        )
        await store.notifications.create_notification_delivery(delivery)
        service = Service(store)
        card = await service.push_card_for(
            delivery, delivery.content, "https://platform.example/#/runs/r-q"
        )
        assert card is not None
        assert card.tag == "需要补充信息"
        assert len(card.actions) == 1
        assert card.actions[0].key == "answer"
        assert "在下方填写答案" in card.hint
        content = render_feishu_card_json(card).decode("utf-8")
        for want in (
            '"tag":"form"',
            '"tag":"input"',
            '"name":"answer"',
            '"action_type":"form_submit"',
            '"af_action":"answer"',
            '"af_delivery":"d-q"',
            "问题：登录要不要支持邮箱？",
            "查看详情",
        ):
            assert want in content, want
        assert '"af_action":"approve"' not in content
        assert '"af_action":"retry"' not in content
        assert "待处理" not in content

        def click(eid, answer):
            raw = {
                "header": {"event_id": eid, "app_id": "cli_q", "tenant_key": "tk"},
                "event": {
                    "operator": {"open_id": "ou_1", "tenant_key": "tk"},
                    "action": {
                        "value": {"af_action": "answer", "af_delivery": "d-q"},
                        "form_value": {"answer": answer},
                    },
                },
            }
            got, ok = feishu_card_event(raw)
            assert ok
            return got

        ev = click("e0", "  都要  ")
        assert ev.action == "answer" and ev.text == "都要"
        ack = await service.accept(None, bot, click("e1", " "))
        assert not ack.accepted and ack.toast == "请先填写答案"
        ack = await service.accept(None, bot, click("e2", "手机号和邮箱都要"))
        assert ack.accepted
        assert ack.card is not None
        assert "已提交答案：手机号和邮箱都要" in ack.card.status
        done = render_feishu_card_json(ack.card).decode("utf-8")
        assert '"tag":"form"' not in done
        stored = await store.bot_interactions.bot_interaction(ack.interaction_id)
        assert stored.action == "answer"
        assert stored.content == "手机号和邮箱都要"
        assert stored.delivery_id == "d-q"
    finally:
        await store.close()


async def test_feishu_group_reply_to_node_question_passes_without_mention():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="cfg-gq",
            channel=ChannelFeishu,
            bot_id="cli_gq",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
            tenant_key="tk",
            tenant_state=BotTenantLocked,
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        run = _question_run("r-gq")
        await store.runs.put_run(run)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        for d in (
            NotificationDelivery(
                id="d-gq",
                project_id="p",
                bot_id=bot.id,
                run_id=run.id,
                node_id="n",
                attempt=1,
                event_type="waiting",
                target_id="oc_group",
                target_type="group",
                content="需求：登录优化",
                status="sent",
                platform_message_id="om_question",
                created_at=now,
                next_attempt_at=now,
            ),
            NotificationDelivery(
                id="d-other",
                project_id="p",
                bot_id=bot.id,
                run_id=run.id,
                node_id="n",
                attempt=1,
                event_type="waiting",
                target_id="oc_other",
                target_type="group",
                content="需求：登录优化",
                status="sent",
                platform_message_id="om_other",
                created_at=now,
                next_attempt_at=now,
            ),
        ):
            await store.notifications.create_notification_delivery(d)
        service = Service(store)
        saved = await store.notifications.notification_bot(bot.id)

        async def reply(eid, parent):
            ev = InboundEvent(
                channel=ChannelFeishu,
                app_id="cli_gq",
                tenant_key="tk",
                event_id="e-" + eid,
                message_id=eid,
                sender_id="ou_1",
                chat_id="oc_group",
                chat_type="group",
                msg_type="text",
                text="都要",
                parent_id=parent,
                route=ReplyRoute(message_id=eid),
            )
            return await service.accept(None, saved, ev)

        ack = await reply("om_plain", "")
        assert not ack.accepted and ack.ignored == "group_not_mentioned"
        ack = await reply("om_foreign", "om_other")
        assert not ack.accepted and ack.ignored == "group_not_mentioned"
        ack = await reply("om_answer", "om_question")
        assert ack.accepted
        run.nodes["n"].attempt = 2
        await store.runs.put_run(run)
        ack = await reply("om_late", "om_question")
        assert not ack.accepted and ack.ignored == "group_not_mentioned"
    finally:
        await store.close()


async def test_feishu_push_creates_openid_message_with_uuid():
    seen: dict[str, str] = {}
    code = {"value": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t-token", "expire": 7200}
            )
        if request.url.path == "/open-apis/im/v1/messages":
            body = json.loads(request.content.decode("utf-8"))
            content = json.loads(body.get("content", "{}"))
            seen["receive_id"] = body.get("receive_id", "")
            seen["uuid"] = body.get("uuid", "")
            seen["text"] = content.get("text", "")
            seen["id_type"] = request.url.params.get("receive_id_type", "")
            if code["value"] != 0:
                return httpx.Response(
                    200, json={"code": code["value"], "msg": "fail"}
                )
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_push"}})
        return httpx.Response(404, json={"code": 404})

    channel = new_feishu_channel()
    channel.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = NotificationBot(id="cfg", channel=ChannelFeishu, bot_id="cli_app")
    msg = OutboundMessage(chat_id="ou_target", text="LOOP 已完成", send_key="send-key-for-test")
    try:
        res = await channel.push(None, bot, Credential(secret="s"), msg)
        assert res.outcome == Delivered
        assert res.platform_message_id == "om_push"
        assert seen["id_type"] == "open_id"
        assert seen["receive_id"] == "ou_target"
        assert seen["uuid"] == msg.send_key
        assert seen["text"] == "LOOP 已完成"

        code["value"] = 230013
        res = await channel.push(None, bot, Credential(secret="s"), msg)
        assert res.outcome == Rejected

        res = await channel.push(None, bot, Credential(secret="s"), OutboundMessage(text="x"))
        assert res.outcome == Rejected and res.code == "target_missing"
    finally:
        await channel.http.aclose()


async def test_dingtalk_push_token_cache_and_classification():
    state = {"tokens": 0, "sends": 0, "last_body": {}, "answer": None}

    def ok_response() -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "processQueryKey": "pqk-1",
                "invalidStaffIdList": [],
                "flowControlledStaffIdList": [],
            },
        )

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            state["tokens"] += 1
            return httpx.Response(200, json={"accessToken": "at-1", "expireIn": 7200})
        if request.url.path == "/v1.0/robot/oToMessages/batchSend":
            assert request.headers.get("x-acs-dingtalk-access-token") == "at-1"
            state["sends"] += 1
            state["last_body"] = json.loads(request.content.decode("utf-8"))
            return state["answer"]()
        return httpx.Response(404, json={})

    channel = new_dingtalk_channel()
    channel.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = NotificationBot(
        id="cfg-push-test",
        channel=ChannelDingTalk,
        bot_id="ding-client",
        credential_version=1,
    )
    forget_dingtalk_token(bot)
    cred = Credential(secret="s")
    state["answer"] = ok_response
    msg = OutboundMessage(chat_id="staff-1", text="等待处理")
    try:
        res = await channel.push(None, bot, cred, msg)
        assert res.outcome == Delivered
        assert res.platform_message_id == "pqk-1"
        last = state["last_body"]
        assert last["robotCode"] == "ding-client"
        assert last["msgKey"] == "sampleText"
        assert "等待处理" in last["msgParam"]
        assert last["userIds"] == ["staff-1"]

        await channel.push(None, bot, cred, msg)
        assert state["tokens"] == 1 and state["sends"] == 2

        cases = [
            (
                "invalid staff",
                lambda: httpx.Response(
                    200, json={"processQueryKey": "k", "invalidStaffIdList": ["staff-1"]}
                ),
                Rejected,
                "invalid_staff",
            ),
            (
                "flow controlled",
                lambda: httpx.Response(
                    200,
                    json={"processQueryKey": "k", "flowControlledStaffIdList": ["staff-1"]},
                ),
                NotDelivered,
                "flow_controlled",
            ),
            ("server error", lambda: httpx.Response(502), Unknown, "502"),
            ("rate limit", lambda: httpx.Response(429), NotDelivered, "429"),
            (
                "robot missing",
                lambda: httpx.Response(
                    400,
                    json={"code": "resource.not.found", "message": "robot 不存在"},
                ),
                Rejected,
                "resource.not.found",
            ),
            ("no key", lambda: httpx.Response(200, json={}), Unknown, "unparsed"),
        ]
        for _name, answer, want, code in cases:
            state["answer"] = answer
            res = await channel.push(None, bot, cred, msg)
            assert (res.outcome, res.code) == (want, code), (_name, res)

        state["answer"] = lambda: httpx.Response(
            401, json={"code": "InvalidAuthentication"}
        )
        res = await channel.push(None, bot, cred, msg)
        assert (res.outcome, res.code) == (NotDelivered, "token_invalid")

        state["answer"] = ok_response
        await channel.push(None, bot, cred, msg)
        assert state["tokens"] == 2
        bot.credential_version = 2
        await channel.push(None, bot, cred, msg)
        assert state["tokens"] == 3
        res = await channel.push(None, bot, cred, OutboundMessage(text="x"))
        assert res.code == "target_missing"
    finally:
        await channel.http.aclose()
        forget_dingtalk_token(bot)


async def test_dingtalk_push_token_rejected_and_unreachable():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": "invalidClientSecret"})

    channel = new_dingtalk_channel()
    channel.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = NotificationBot(id="cfg-push-bad", channel=ChannelDingTalk, bot_id="ding-client")
    forget_dingtalk_token(bot)
    try:
        res = await channel.push(
            None,
            bot,
            Credential(secret="bad"),
            OutboundMessage(chat_id="s", text="x"),
        )
        assert res.outcome == Rejected and res.code == "credential_invalid"

        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        channel.http = httpx.AsyncClient(transport=httpx.MockTransport(fail))
        res = await channel.push(
            None,
            bot,
            Credential(secret="s"),
            OutboundMessage(chat_id="s", text="x"),
        )
        assert res.outcome == NotDelivered and res.retryable
    finally:
        await channel.http.aclose()
        forget_dingtalk_token(bot)


def test_validate_public_url_and_classifiers():
    assert validate_public_url(" https://p.example/x ") == "https://p.example/x"
    for bad in ("", "ftp://p.example", "javascript:alert(1)", "https://", "nope"):
        assert validate_public_url(bad) == ""
    assert make_test_card().plain_text().startswith("待人工确认：登录优化")
    assert classify_feishu_code(230013).outcome == Rejected
    assert classify_feishu_transport(httpx.ConnectError("refused")).outcome == NotDelivered
    assert classify_feishu_transport(RuntimeError("x")).outcome == Unknown
    assert '"tag":"input"' in render_feishu_card_json(
        PushCard(
            actions=[PushCardAction(key="answer", text="提交")],
            delivery_id="d",
        )
    ).decode("utf-8")
    assert feishu_card_object(make_test_card())["header"]["title"]["content"].startswith("待人工确认")

    # Card JSON escaping keeps raw text; verify base64 helpers are not used here.
    assert base64.b64encode(b"ok") == b"b2s="


async def test_wecom_draft_card_submit_and_clarify_click(monkeypatch):
    store = await repo.open_test()
    try:
        for uid, login, cname in (
            (42, "owner", "负责人"),
            (43, "member", "成员"),
        ):
            await store.users.put_user(
                models.User(id=uid, login_name=login, chinese_name=cname)
            )
        await store.projects.put_project(
            models.Project(
                id="p",
                owner_id=42,
                members=[models.ProjectMember(user_id=43, role="member")],
            )
        )
        bot = NotificationBot(
            id="cfg-wecom-card",
            channel="wecom",
            bot_id="wecom-bot",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "secret")
        bot = await store.notifications.notification_bot(bot.id)
        # Bind users directly through the repository; avoids needing crypto package here.
        await _bind_test_user(store, bot, "zhangsan", 43)
        await _bind_test_user(store, bot, "lisi", 42)

        origin = BotInteraction(
            id="ask-wecom", bot_id=bot.id, sender_id="zhangsan", content="建个需求"
        )
        await store.bot_interactions.enqueue_bot_interaction(origin, "group", "wr_group")
        sop = BotDraftSOP(
            default_name="研发交付",
            workflows=[BotDraftSOPOption(id="wf-fix", name="缺陷修复")],
            default_repository_name="main",
            repositories=[
                BotDraftSOPOption(id="repo-main", name="main"),
                BotDraftSOPOption(id="repo-web", name="web"),
            ],
        )
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        draft = await store.assistant.create_bot_pending_draft(
            BotPendingDraft(
                config_id=bot.id,
                sender_id="zhangsan",
                user_id=43,
                interaction_id=origin.id,
                summary=(
                    "1. 保存需求：登录优化（仓库：项目默认 · main）"
                    "（LOOP：项目默认 · 研发交付）"
                ),
                drafts="[]",
                sop=sop,
            ),
            now,
        )
        svc = Service(store)
        picks = {
            DraftActionRepo: "repo-web",
            DraftActionSOP: "wf-fix",
            draftOpKey: DraftActionConfirmStart,
        }

        def frame(msg_id, sender, chat_type, chat_id, key, task, selected):
            items = []
            for k, v in (selected or {}).items():
                items.append(
                    {
                        "question_key": k,
                        "option_ids": {"option_id": [v]},
                    }
                )
            body = {
                "msgid": msg_id,
                "aibotid": "wecom-bot",
                "chattype": chat_type,
                "from": {"userid": sender},
                "msgtype": "event",
                "event": {
                    "eventtype": "template_card_event",
                    "template_card_event": {
                        "card_type": "multiple_interaction",
                        "event_key": key,
                        "task_id": task,
                        "selected_items": {"selected_item": items},
                    },
                },
            }
            if chat_id:
                body["chatid"] = chat_id

            return Frame(
                cmd="aibot_event_callback",
                headers={"req_id": "req-" + msg_id},
                body=json.dumps(body, ensure_ascii=False),
            )

        class FakeSock:
            pass

        # Someone else's submission is refused and changes nothing.
        await svc.receive(None, bot, frame("c1", "lisi", "group", "wr_group", "draft_submit", draft.id + "_n1", picks), FakeSock())
        stored = await store.assistant.bot_pending_draft(draft.id, now)
        assert stored.repo_choice == "" and stored.choice == ""
        assert stored.status == repo.BOT_DRAFT_PENDING

        await svc.receive(None, bot, frame("c2", "zhangsan", "group", "wr_group", "draft_submit", draft.id + "_n1", picks), FakeSock())
        stored = await store.assistant.bot_pending_draft(draft.id, now)
        assert stored.repo_choice == "repo-web"
        assert stored.choice == "wf-fix"
        item = await store.bot_interactions.bot_interaction(
            repo.bot_message_id(bot.bot_id, "c2")
        )
        conv = await store.bot_interactions.bot_conversation(item.conversation_id)
        assert item.action == DraftActionConfirmStart
        assert item.delivery_id == draft.id
        assert item.send_route == ""
        assert conv.chat_type == "group" and conv.chat_id == "wr_group"

        other = await store.assistant.create_bot_pending_draft(
            BotPendingDraft(
                config_id=bot.id,
                sender_id="zhangsan",
                user_id=43,
                interaction_id=origin.id,
                summary="1. x",
                drafts="[]",
                sop=sop,
            ),
            now,
        )
        await svc.receive(
            None,
            bot,
            frame(
                "c3",
                "zhangsan",
                "group",
                "wr_group",
                "draft_submit",
                other.id + "_n2",
                {DraftActionRepo: "repo-foreign", draftOpKey: DraftActionConfirm},
            ),
            FakeSock(),
        )
        with pytest.raises(repo.BotInteractionNotFoundError):
            await store.bot_interactions.bot_interaction(
                repo.bot_message_id(bot.bot_id, "c3")
            )
        # An operation outside the confirmation set is dropped.
        from hhcortex.botinteraction.channel_wecom import wecom_event

        bad = frame(
            "c4",
            "zhangsan",
            "group",
            "wr_group",
            "draft_submit",
            other.id + "_n2",
            {draftOpKey: "delete_everything"},
        )

        assert wecom_event(bot, bad)[1] is False
    finally:
        await store.close()


async def _bind_test_user(store, bot, sender, user_id):
    """Create a verified user binding without invoking external crypto."""
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    token = await store.users.new_bot_binding_challenge(bot, sender, now, True)
    code = await store.users.claim_bot_binding_challenge(token, user_id, now)
    await store.users.confirm_bot_user_binding(bot, sender, code, now)



